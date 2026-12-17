# tests/test_treenode.py
from django.test import TestCase
from django.db import transaction
from .models import TestModel

PATH_DIGITS = 3


def hex_path(parts):
    """Преобразуем массив индексов в нулепад-hex-строку."""
    return ".".join(f"{n:0{PATH_DIGITS}X}" for n in parts)


class TreeNodeModelTests(TestCase):
    """Проверяем основные операции TreeNodeModel."""

    @classmethod
    def setUpTestData(cls):
        """
        Создаём тестовое дерево один раз на весь класс.
        Django сделает его снимок, и в каждом тесте база
        будет возвращаться в это состояние автоматически.
        """
        cls.root = TestModel.objects.create(name="root", priority=0)
        cls.a = TestModel.objects.create(name="A", parent=cls.root, priority=1)
        cls.b = TestModel.objects.create(name="B", parent=cls.root, priority=2)
        cls.c = TestModel.objects.create(name="C", parent=cls.a, priority=1)
        cls.d = TestModel.objects.create(name="D", parent=cls.a, priority=2)

        _ = cls.a.get_order()
        _ = cls.c.get_order()

    # --- 1. Creating nodes -------------------------------------------------

    def test_count_after_creation(self):
        self.assertEqual(TestModel.objects.count(), 5)

    # --- 2. _path and _depth --------------------------------------------------

    def test_path_and_depth_saved(self):
        with self.subTest("Depth values"):
            self.assertEqual(self.a.get_depth(), 1)
            self.assertEqual(self.c.get_depth(), 2)

        with self.subTest("Path format"):
            self.assertIn(".", self.a.get_order())
            self.assertIn(".", self.c.get_order())

    # --- 3. Ancestors and Descendants ------------------------------------------------

    def test_ancestors_and_descendants(self):
        TestModel.tasks.add("update", None)
        TestModel.tasks.run()

        ancestors = set(
            self.c.get_ancestors_queryset().values_list("pk", flat=True)
        )
        expected_anc = {self.root.pk, self.a.pk, self.c.pk}
        self.assertEqual(ancestors, expected_anc)

        descendants = set(
            self.root.get_descendants_queryset(include_self=True)
            .values_list("pk", flat=True)
        )
        expected_desc = {
            self.root.pk, self.a.pk, self.b.pk, self.c.pk, self.d.pk
        }

        test = descendants == expected_desc

        self.assertEqual(test, True)

    # --- 4. Moving a node ------------------------------------------------

    def test_move_node(self):
        # перемещаем c под b и проверяем
        with transaction.atomic():
            self.c.move_to(self.b)

        self.c.refresh_from_db()
        self.assertEqual(self.c.parent_id, self.b.pk)
        self.assertEqual(self.c.get_depth(), self.b.get_depth() + 1)
        self.assertTrue(
            self.c.get_order().startswith(f"{self.b.get_order()}.")
        )
        self.assertEqual(self.c.get_order().count("."), self.c.get_depth())

    # --- 5. Removing a node ---------------------------------------------------

    def test_delete_subtree(self):
        self.a.delete(cascade=False)
        self.root.check_tree_integrity()
        qs = TestModel.objects.filter(pk__in=[self.a.pk, self.c.pk]).all()
        self.assertFalse(TestModel.objects.filter(pk=self.a.pk).exists())
        self.assertTrue(TestModel.objects.filter(pk=self.c.pk).exists())

    # --- 6. Search ----------------------------------------------------------

    def test_find_by_path(self):
        path = "/".join(self.d.get_breadcrumbs(attr="name"))
        node = TestModel.find_by_path(path, attr="name", delimiter="/")
        self.assertEqual(node, self.d)

    def test_find_in_subtree(self):
        node = TestModel.find_in_subtree(self.a, "D", attr="name")
        self.assertEqual(node, self.d)


class TreePathConsistencyTests(TestCase):
    """_path, _depth and priority follow parent_id after root-level changes and moves."""

    def assertTreeConsistent(self):
        TestModel.tasks.run()
        nodes = list(TestModel.objects.values_list("pk", "parent_id", "priority", "_path", "_depth"))
        children = {}
        for pk, parent_id, priority, _path, _depth in nodes:
            children.setdefault(parent_id, []).append((priority, pk))
        expected, stack = {}, [(None, "")]
        while stack:
            parent_id, base = stack.pop()
            for index, (_, pk) in enumerate(sorted(children.get(parent_id, []))):
                segment = f"{index:0{PATH_DIGITS}X}"
                expected[pk] = (index, f"{base}.{segment}" if base else segment)
                stack.append((pk, expected[pk][1]))
        actual = {pk: (priority, _path) for pk, _, priority, _path, _ in nodes}
        self.assertEqual(actual, expected)
        self.assertTrue(all(_depth == _path.count(".") for *_, _path, _depth in nodes))

    def make(self, name, parent=None, **kwargs):
        # Flush after each write, as TreeNodeFlushMiddleware does after each request.
        node = TestModel.objects.create(name=name, parent=parent, **kwargs)
        TestModel.tasks.run()
        return node

    def test_second_root_gets_its_own_path(self):
        r1 = self.make("r1")
        self.make("r1-a", r1)
        r2 = self.make("r2")
        r2_a = self.make("r2-a", r2)
        self.assertTreeConsistent()
        r1.refresh_from_db()
        self.assertEqual(
            set(r1.get_descendants_queryset(include_self=True).values_list("name", flat=True)),
            {"r1", "r1-a"},
        )
        r2_a.refresh_from_db()
        self.assertEqual(r2_a.get_root(), r2)

    def test_new_child_renumbers_sibling_paths(self):
        root = self.make("root")
        self.make("x", root)
        self.make("y", root)
        self.make("z", root, priority=1)
        self.assertTreeConsistent()
        names = list(TestModel.objects.filter(parent=root).order_by("_path").values_list("name", flat=True))
        self.assertEqual(names, ["y", "z", "x"])

    def test_move_subtree_to_another_root(self):
        r1 = self.make("r1", priority=0)
        r2 = self.make("r2", priority=1)
        a = self.make("a", r1)
        self.make("a-1", a)
        self.assertTreeConsistent()
        a.refresh_from_db()
        a.move_to(r2)
        self.assertTreeConsistent()

    def test_move_node_to_root_level(self):
        r1 = self.make("r1")
        a = self.make("a", r1)
        self.make("a-1", a)
        self.assertTreeConsistent()
        a.refresh_from_db()
        a.parent = None
        a.save()
        self.assertTreeConsistent()
        self.assertEqual(TestModel.objects.filter(parent=None).count(), 2)
