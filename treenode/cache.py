# -*- coding: utf-8 -*-
"""
TreeCache: High-performance asynchronous in-memory cache with memory size limits

Description:
- FIFO-based cache eviction controlled by total memory footprint (in bytes)
- Background thread performs serialization and memory tracking
- Supports prefix-based invalidation and full cache reset
- Fast and flexible, built for caching arbitrary Python objects
- Cross-process invalidation through a generation token kept in a shared
  Django cache (TREENODE_SHARED_CACHE, e.g. Redis)

Usage:
- Call `set(key, value)` to queue data for caching
- Background worker will serialize and insert it
- Call `get(key)` to retrieve and deserialize cached values
- Use `invalidate(prefix)` to remove all keys with the given prefix
- Use `clear()` to fully reset the cache
- Don't forget to call `start_worker()` on initialization, and `stop_worker()`
  on shutdown

Consistency rules:
- Every local invalidation of a label bumps its epoch. A value computed
  before an invalidation is dropped, both when it is queued and when the
  background worker moves it into the cache (under the same lock).
- Local entries expire after TREENODE_LOCAL_TTL seconds (safety net when a
  writer could not publish its generation token and died).
- Inside an atomic block nothing is written to the cache, and a label
  invalidated in the current transaction is not read from it.
- A writer publishes a new random generation token after commit. Readers
  compare the shared token with the one they last saw at most every
  TREENODE_GENERATION_CHECK_INTERVAL seconds and drop the label's entries
  on a mismatch or when the token key has disappeared.
- While the shared cache is unreachable, cached methods bypass the cache.

Version: 3.2.12
Author: Timur Kady
Email: timurkady@yandex.com
"""

import sys
import msgpack
import functools
import hashlib
import logging
import threading
import time
import uuid
from collections import deque, defaultdict
from typing import Any, Callable

from django.conf import settings
from django.db import connection, transaction

from .settings import CACHE_LIMIT

logger = logging.getLogger(__name__)

_state = threading.local()


def _setting(name, default):
    return getattr(settings, name, default)


def _dirty_labels():
    """Labels invalidated inside the current thread's open transaction."""
    dirty = getattr(_state, "dirty", None)
    if dirty is None:
        dirty = _state.dirty = set()
    return dirty


class SharedGenerations:
    """Generation tokens per model label in a shared Django cache."""

    ERROR_LOG_INTERVAL = 60.0

    def __init__(self, local):
        """Bind to the local TreeCache whose entries the tokens guard."""
        self.local = local
        self.lock = threading.Lock()
        self.tokens = {}            # label -> token last seen
        self.checked = {}           # label -> monotonic time of last check
        self.pending = set()        # labels whose token could not be published
        self.unsynced = False       # True after a shared cache failure
        self.retry_after = 0.0
        self.last_error_log = 0.0

    @staticmethod
    def backend():
        """Return the shared Django cache, or None when disabled."""
        alias = _setting("TREENODE_SHARED_CACHE", "default")
        if not alias:
            return None
        from django.core.cache import caches
        return caches[alias]

    @staticmethod
    def key(label):
        """Return the shared cache key of a label's generation token."""
        return f"treenode:gen:{label}"

    @staticmethod
    def new_token():
        """Return a token that differs from every token seen before."""
        return uuid.uuid4().hex

    def interval(self):
        """Seconds between two checks of the same label."""
        return float(_setting("TREENODE_GENERATION_CHECK_INTERVAL", 1.0))

    def _fail(self, exc, now):
        """Switch to bypass mode after a shared cache error (lock held)."""
        self.unsynced = True
        self.retry_after = now + self.interval()
        self.tokens.clear()
        self.checked.clear()
        self.local.clear()
        if now - self.last_error_log >= self.ERROR_LOG_INTERVAL:
            self.last_error_log = now
            logger.error("TreeNode shared cache unavailable, tree cache bypassed: %r", exc)

    def ensure_fresh(self, label):
        """Synchronize the label with the shared token.

        Returns True when the local cache may be used for the label and False
        when the caller must bypass it (shared cache unreachable).
        """
        backend = self.backend()
        if backend is None:
            return True
        now = time.monotonic()
        with self.lock:
            healthy = not self.unsynced and not self.pending
            if healthy and label in self.tokens and now - self.checked.get(label, 0.0) < self.interval():
                return True
            if not healthy and now < self.retry_after:
                return False
            try:
                for pending in list(self.pending):
                    backend.set(self.key(pending), self.new_token(), timeout=None)
                    self.pending.discard(pending)
                token = backend.get(self.key(label))
                if token is None:
                    backend.add(self.key(label), self.new_token(), timeout=None)
                    token = backend.get(self.key(label))
                    if token is None:
                        raise RuntimeError("generation token was not stored")
            except Exception as exc:  # noqa: BLE001 - any backend failure means bypass
                self._fail(exc, now)
                return False
            if self.unsynced:
                # Bumps may have been missed during the outage: start clean.
                self.local.clear()
                self.tokens.clear()
                self.checked.clear()
                self.unsynced = False
            if self.tokens.get(label) != token:
                self.local.invalidate_local(label)
                self.tokens[label] = token
            self.checked[label] = now
            return True

    def publish(self, label):
        """Publish a new token for the label after the current commit."""
        backend = self.backend()
        if backend is None:
            return

        def _publish():
            # Entries cached by other threads of this process before the
            # commit describe the old tree: drop them again.
            self.local.invalidate_local(label)
            now = time.monotonic()
            try:
                backend.set(self.key(label), self.new_token(), timeout=None)
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.pending.add(label)
                    self._fail(exc, now)
                return
            with self.lock:
                self.tokens.pop(label, None)
                self.checked.pop(label, None)

        if connection.in_atomic_block:
            transaction.on_commit(_publish)
        else:
            _publish()

    def reset(self):
        """Forget every token (tests)."""
        with self.lock:
            self.tokens.clear()
            self.checked.clear()
            self.pending.clear()
            self.unsynced = False
            self.retry_after = 0.0


class TreeCache:
    """Tree Cache Class."""

    def __init__(self, start=True):
        """Initialize TreeCache with background worker and memory limit."""
        self.max_size = CACHE_LIMIT

        self.cache = {}                # key -> serialized value
        self.stamps = {}               # key -> monotonic insertion time
        self.order = deque()           # FIFO order tracking
        self.queue_index = {}          # key -> (value, epoch) while queued
        self.sizes = {}                # key -> size in bytes
        self.total_size = 0            # total size in bytes
        self.prefix_index = defaultdict(set)  # prefix -> keys
        self.key_prefix = {}           # key -> prefix

        self.epochs = defaultdict(int)  # prefix -> local invalidation count
        self.clears = 0                 # full clears

        self.queue = deque()           # write queue (key, value, epoch)
        self.queue_lock = threading.Lock()

        self.shared = SharedGenerations(self)

        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        if start:
            self.start_worker()

    def start_worker(self):
        """Start the background worker thread."""
        if not self.worker.is_alive():
            self.worker.start()

    def stop_worker(self):
        """Stop the background worker thread."""
        self.stop_event.set()
        self.worker.join()

    @staticmethod
    def _prefix(key):
        return key.split("|", 1)[0] + "|"

    def epoch(self, label: str):
        """Return the current epoch of a label (compare, do not interpret)."""
        with self.queue_lock:
            return (self.clears, self.epochs[f"{label}|"])

    def _epoch_unlocked(self, prefix):
        return (self.clears, self.epochs[prefix])

    def local_ttl(self):
        """Seconds a local entry stays valid."""
        return float(_setting("TREENODE_LOCAL_TTL", 60.0))

    def _estimate_size(self, value):
        """
        Determine the size of the object in bytes.

        If the value is already in bytes or bytearray, simply returns its
        length. Otherwise, uses sys.getsizeof for an approximate estimate.
        """
        try:
            return int(len(msgpack.packb(value)) * 2.5)
        except Exception:
            return sys.getsizeof(value)

    def _worker_loop(self):
        """
        Loop Worker.

        Background worker that processes the cache queue,
        serializes values, and enforces memory constraints.
        """
        while not self.stop_event.is_set():
            if not self.process_one():
                time.sleep(0.0025)

    def process_one(self):
        """Move one queued item into the cache; return False if the queue was empty."""
        with self.queue_lock:
            if not self.queue:
                return False
            key, value, epoch = self.queue.popleft()
        obj_size = self._estimate_size(value)
        with self.queue_lock:
            prefix = self._prefix(key)
            queued = self.queue_index.get(key)
            if queued is not None and queued[1] == epoch:
                self.queue_index.pop(key, None)
            # Re-check under the lock that invalidate() holds: an entry
            # computed before an invalidation never reaches the cache.
            if epoch != self._epoch_unlocked(prefix):
                return True
            if key in self.cache:
                self.total_size -= self.sizes.get(key, 0)
                try:
                    self.order.remove(key)
                except ValueError:
                    pass
            self.cache[key] = value
            self.stamps[key] = time.monotonic()
            self.order.append(key)
            self.sizes[key] = obj_size
            self.total_size += obj_size
            self.key_prefix[key] = prefix
            self.prefix_index[prefix].add(key)
            if self.total_size > self.max_size:
                self._evict_cache()
        return True

    def set(self, key: str, value: Any, epoch=None):
        """Queue a key-value pair for caching. Actual insertion is async.

        With ``epoch`` (from :meth:`epoch` before the value was computed) the
        value is dropped if the label was invalidated in between.
        """
        with self.queue_lock:
            current = self._epoch_unlocked(self._prefix(key))
            if epoch is None:
                epoch = current
            elif epoch != current:
                return
            self.queue.append((key, value, epoch))
            self.queue_index[key] = (value, epoch)

    def get(self, key: str) -> Any:
        """
        Get data from the cache.

        Retrieve a value from the cache and deserialize it.
        Returns None if key is not present, expired or stale.
        """
        # Step 1. Try get value from the cache
        from_cache = self.cache.get(key)
        if from_cache is not None:
            stamp = self.stamps.get(key)
            if stamp is not None and time.monotonic() - stamp < self.local_ttl():
                return from_cache
            return None

        # Step 2. Search in pending queue
        queued = self.queue_index.get(key)
        if queued is None:
            return None
        value, epoch = queued
        if epoch != (self.clears, self.epochs.get(self._prefix(key), 0)):
            return None
        return value

    def _evict_cache(self):
        """Remove oldest entries from the cache and auxiliary index."""
        while self.total_size > self.max_size and self.order:
            oldest = self.order.popleft()
            self.total_size -= self.sizes.pop(oldest, 0)
            self.cache.pop(oldest, None)
            self.stamps.pop(oldest, None)
            prefix = self.key_prefix.pop(oldest, None)
            if prefix:
                self.prefix_index[prefix].discard(oldest)
            if hasattr(self, "queue_index"):
                self.queue_index.pop(oldest, None)

    def invalidate_local(self, prefix: str):
        """Invalidate the label in this process only."""
        prefix = f"{prefix}|"
        with self.queue_lock:
            self.epochs[prefix] += 1
            keys_to_remove = self.prefix_index.pop(prefix, set())
            for key in keys_to_remove:
                self.total_size -= self.sizes.pop(key, 0)
                self.cache.pop(key, None)
                self.stamps.pop(key, None)
                self.key_prefix.pop(key, None)
                try:
                    self.order.remove(key)
                except ValueError:
                    pass
            self.queue = deque(
                item for item in self.queue if not item[0].startswith(prefix))
            # Clean queue_index for all keys matching the prefix
            stale_keys = [k for k in self.queue_index if k.startswith(prefix)]
            for k in stale_keys:
                del self.queue_index[k]

    def invalidate(self, prefix: str):
        """
        Invalidate all keys with the given prefix (a model label).

        Also purges pending items in the queue and queue_index with
        the same prefix, and tells the other processes after commit.
        """
        self.invalidate_local(prefix)
        if connection.in_atomic_block:
            _dirty_labels().add(prefix)
            transaction.on_commit(lambda: _dirty_labels().discard(prefix))
        self.shared.publish(prefix)

    def clear(self):
        """Fully reset the cache, indexes, and the background queue."""
        with self.queue_lock:
            self.clears += 1
            self.cache.clear()
            self.stamps.clear()
            self.order.clear()
            self.sizes.clear()
            self.total_size = 0
            self.prefix_index.clear()
            self.key_prefix.clear()
            self.queue.clear()
            self.queue_index.clear()

    def info(self) -> dict:
        """Return runtime statistics for monitoring and diagnostics."""
        with self.queue_lock:
            queued = len(self.queue)

        return {
            "total_keys": len(self.cache),
            "queued_items": queued,
            "total_size": int(10*self.total_size/(1024*1024))/10,
            "max_size": int(10*self.max_size/(1024*1024))/10,
            "fill_percent": round(self.total_size / self.max_size * 100, 2) if self.max_size else 0.0,  # noqa: D501
            "prefixes": len(self.prefix_index),
            "running": not self.stop_event.is_set(),
            "thread_alive": self.worker.is_alive(),
            "shared_unsynced": self.shared.unsynced,
        }

    def generate_cache_key(self, label: str, func_name: str, unique_id: int,
                           args: tuple, kwargs: dict) -> str:
        """
        Generate a unique cache key for a function call.

        - Fast-path: for simple positional arguments, avoid serialization.
        - Full-path: use pickle+blake2b hash for complex inputs.
        """
        if not args and not kwargs:
            return f"{label}|{func_name}:{unique_id}:empty"

        try:
            key_data = (args, kwargs)
            packed = msgpack.packb(key_data)
            key = hashlib.blake2b(packed, digest_size=8).hexdigest()
            return f"{label}|{func_name}:{unique_id}:{key}"
        except Exception:
            fallback = repr((args, kwargs)).encode()
            key = hashlib.sha1(fallback).hexdigest()
            return f"{label}|{func_name}:{unique_id}:{key}"


# Global singleton cache instance
treenode_cache = TreeCache()


def cached_method(func: Callable) -> Callable:
    """
    Decorate method.

    Method decorator that caches results on a per-instance basis using
    TreeCache. The cache key includes the method, arguments, and instance ID.
    """
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        cache = treenode_cache
        label = self._meta.label
        in_atomic = connection.in_atomic_block
        dirty = _dirty_labels()
        if dirty and not in_atomic:
            dirty.clear()   # the transaction that marked them has ended
        if not cache.shared.ensure_fresh(label):
            return func(self, *args, **kwargs)
        if in_atomic and label in dirty:
            return func(self, *args, **kwargs)
        unique_id = getattr(self, "pk", None) or id(self)
        key = cache.generate_cache_key(
            label, func.__name__, unique_id, args, kwargs)
        result = cache.get(key)
        if result is None:
            epoch = cache.epoch(label)
            result = func(self, *args, **kwargs)
            if not in_atomic:
                cache.set(key, result, epoch=epoch)
        return result
    return wrapper


# The End
