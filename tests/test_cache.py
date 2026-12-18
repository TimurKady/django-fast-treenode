"""Tree cache consistency: cross-process generations, races, TTL, outages, transactions."""
import threading
import time
from unittest import mock

from django.core.cache import caches
from django.core.cache.backends.base import BaseCache
from django.db import transaction
from django.test import TransactionTestCase, override_settings

from treenode.cache import SharedGenerations, TreeCache, treenode_cache
from .models import TestModel

LABEL = TestModel._meta.label
KEY = f"{LABEL}|probe:1:empty"


class BrokenCache(BaseCache):
    """A shared cache that is down."""

    def __init__(self, *args, **kwargs):
        super().__init__({})

    def get(self, *args, **kwargs):
        raise ConnectionError("shared cache down")

    add = set = delete = get


class Clock:
    """Controllable time.monotonic."""

    def __init__(self):
        self.now = time.monotonic()

    def __call__(self):
        return self.now


def queued_or_cached(cache, prefix=LABEL):
    prefix = f"{prefix}|"
    return [k for k in list(cache.cache) + list(cache.queue_index) if k.startswith(prefix)]


def drain(cache, timeout=2.0):
    """Wait for the global cache's background worker to empty its queue."""
    deadline = time.monotonic() + timeout
    while cache.queue and time.monotonic() < deadline:
        time.sleep(0.005)


@override_settings(TREENODE_GENERATION_CHECK_INTERVAL=0)
class SharedGenerationTests(TransactionTestCase):
    """Two TreeCache instances stand for two processes sharing one Django cache."""

    def setUp(self):
        caches["default"].clear()
        self.a = TreeCache(start=False)
        self.b = TreeCache(start=False)

    def cache_in_b(self, value="old"):
        self.assertTrue(self.b.shared.ensure_fresh(LABEL))
        self.b.set(KEY, value)
        self.b.process_one()
        self.assertEqual(self.b.get(KEY), value)

    def test_invalidation_in_one_process_reaches_the_other(self):
        self.cache_in_b()
        self.a.invalidate(LABEL)
        self.assertTrue(self.b.shared.ensure_fresh(LABEL))
        self.assertIsNone(self.b.get(KEY))

    def test_lost_generation_key_flushes_local_entries(self):
        self.cache_in_b()
        caches["default"].delete(SharedGenerations.key(LABEL))  # eviction / TTL / flush
        self.assertTrue(self.b.shared.ensure_fresh(LABEL))
        self.assertIsNone(self.b.get(KEY))

    def test_concurrent_invalidations_always_change_the_token(self):
        self.cache_in_b()
        threads = [threading.Thread(target=self.a.invalidate, args=(LABEL,)) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(self.b.shared.ensure_fresh(LABEL))
        self.assertIsNone(self.b.get(KEY))

    def test_shared_cache_outage_bypasses_and_restarts_clean(self):
        self.cache_in_b()
        with override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
                                       "broken": {"BACKEND": "tests.test_cache.BrokenCache"}},
                               TREENODE_SHARED_CACHE="broken"):
            self.assertFalse(self.b.shared.ensure_fresh(LABEL))
            self.assertEqual(queued_or_cached(self.b), [])
            self.assertTrue(self.b.info()["shared_unsynced"])
        self.assertTrue(self.b.shared.ensure_fresh(LABEL))
        self.assertIsNone(self.b.get(KEY))
        self.assertFalse(self.b.info()["shared_unsynced"])

    def test_failed_publication_is_bounded_by_the_local_ttl(self):
        self.cache_in_b()
        clock = Clock()
        self.a.shared.backend = lambda: BrokenCache()
        self.a.invalidate(LABEL)  # the writer cannot publish and then dies
        self.assertEqual(self.a.shared.pending, {LABEL})
        with mock.patch("treenode.cache.time.monotonic", clock):
            self.assertTrue(self.b.shared.ensure_fresh(LABEL))
            self.assertEqual(self.b.get(KEY), "old")
            clock.now += 61
            self.assertIsNone(self.b.get(KEY))

    def test_writer_with_pending_publication_bypasses_until_published(self):
        self.a.shared.backend = lambda: BrokenCache()
        self.a.invalidate(LABEL)
        self.assertFalse(self.a.shared.ensure_fresh(LABEL))
        token = caches["default"].get(SharedGenerations.key(LABEL))
        del self.a.shared.backend
        self.a.shared.retry_after = 0
        self.assertTrue(self.a.shared.ensure_fresh(LABEL))
        self.assertNotEqual(caches["default"].get(SharedGenerations.key(LABEL)), token)

    @override_settings(TREENODE_SHARED_CACHE=None)
    def test_disabled_shared_cache_keeps_local_behaviour(self):
        self.cache_in_b()
        self.a.invalidate(LABEL)
        self.assertIsNone(caches["default"].get(SharedGenerations.key(LABEL)))
        self.assertEqual(self.b.get(KEY), "old")


class LocalConsistencyTests(TransactionTestCase):
    """Epochs, the asynchronous queue and the local TTL."""

    def setUp(self):
        self.c = TreeCache(start=False)

    def test_value_computed_before_an_invalidation_is_not_queued(self):
        barrier = threading.Barrier(2)

        def compute():
            epoch = self.c.epoch(LABEL)
            barrier.wait()   # computation in progress
            barrier.wait()   # invalidation done meanwhile
            self.c.set(KEY, "stale", epoch=epoch)

        worker = threading.Thread(target=compute)
        worker.start()
        barrier.wait()
        self.c.invalidate_local(LABEL)
        barrier.wait()
        worker.join()
        self.assertEqual(queued_or_cached(self.c), [])

    def test_queue_rechecks_the_epoch_when_inserting(self):
        self.c.set(KEY, "stale")
        with self.c.queue_lock:  # an invalidation between dequeue and insert
            self.c.epochs[f"{LABEL}|"] += 1
        self.assertIsNone(self.c.get(KEY))
        self.c.process_one()
        self.assertNotIn(KEY, self.c.cache)

    def test_clear_drops_values_computed_before_it(self):
        epoch = self.c.epoch(LABEL)
        self.c.clear()
        self.c.set(KEY, "stale", epoch=epoch)
        self.assertEqual(queued_or_cached(self.c), [])

    def test_local_entries_expire(self):
        clock = Clock()
        with mock.patch("treenode.cache.time.monotonic", clock):
            self.c.set(KEY, "v")
            self.c.process_one()
            clock.now += 59
            self.assertEqual(self.c.get(KEY), "v")
            clock.now += 2
            self.assertIsNone(self.c.get(KEY))


@override_settings(TREENODE_GENERATION_CHECK_INTERVAL=0)
class TransactionTests(TransactionTestCase):
    """Uncommitted tree state never reaches the long-lived cache."""

    def setUp(self):
        caches["default"].clear()
        treenode_cache.clear()
        treenode_cache.shared.reset()
        self.root = TestModel.objects.create(name="root")
        self.a = TestModel.objects.create(name="a", parent=self.root, priority=0)
        self.b = TestModel.objects.create(name="b", parent=self.root, priority=1)
        self.c = TestModel.objects.create(name="c", parent=self.a)
        TestModel.tasks.run()

    def ancestors(self):
        return [n.name for n in TestModel.objects.get(pk=self.c.pk).get_ancestors()]

    def test_rollback_keeps_committed_tree_and_writes_nothing(self):
        self.assertEqual(self.ancestors(), ["root", "a", "c"])
        drain(treenode_cache)
        token = caches["default"].get(SharedGenerations.key(LABEL))

        class Rollback(Exception):
            pass

        with self.assertRaises(Rollback):
            with transaction.atomic():
                TestModel.objects.get(pk=self.c.pk).move_to(self.b)
                self.assertEqual(self.ancestors(), ["root", "b", "c"])
                drain(treenode_cache)
                self.assertEqual(queued_or_cached(treenode_cache), [])
                raise Rollback
        self.assertEqual(caches["default"].get(SharedGenerations.key(LABEL)), token)
        self.assertEqual(self.ancestors(), ["root", "a", "c"])

    def test_commit_publishes_a_new_token(self):
        self.assertEqual(self.ancestors(), ["root", "a", "c"])
        token = caches["default"].get(SharedGenerations.key(LABEL))
        with transaction.atomic():
            TestModel.objects.get(pk=self.c.pk).move_to(self.b)
            self.assertEqual(caches["default"].get(SharedGenerations.key(LABEL)), token)
        self.assertNotEqual(caches["default"].get(SharedGenerations.key(LABEL)), token)
        self.assertEqual(self.ancestors(), ["root", "b", "c"])

    def test_thread_does_not_read_entries_cached_by_others_after_its_own_write(self):
        self.assertEqual(self.ancestors(), ["root", "a", "c"])
        with transaction.atomic():
            TestModel.objects.get(pk=self.c.pk).move_to(self.b)
            # another thread caches the committed (old) state meanwhile
            node = TestModel.objects.get(pk=self.c.pk)
            key = treenode_cache.generate_cache_key(LABEL, "get_ancestors", node.pk, (), {})
            treenode_cache.set(key, ["stale"])
            drain(treenode_cache)
            self.assertEqual([n.name for n in node.get_ancestors()], ["root", "b", "c"])
