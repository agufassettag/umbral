import tempfile
import unittest
from pathlib import Path

import duckdb

from umbral.catalog import BlockedPlan, Catalog, CatalogError, StalePlan


class CatalogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "catalog.duckdb"
        self.connection = duckdb.connect(str(self.path))
        self.addCleanup(lambda: self.connection.close())
        self.catalog = Catalog(self.connection)
        self.connection.execute("CREATE TABLE um_orders_v1 AS SELECT 10 AS amount")
        self.connection.execute("CREATE TABLE um_orders_v2 AS SELECT 15 AS amount")

    def stage(self, name, physical="um_orders_v1", *, blocked=False):
        base = self.catalog.head()
        return self.catalog.stage(
            name, base["revision"], base["snapshot_id"], {"orders": physical},
            {"checks": [{"name": "non_null", "passed": not blocked}]}, blocked=blocked,
        )

    def test_empty_catalog_and_draft_are_distinct_from_publication(self):
        initial = self.catalog.head()
        self.assertEqual(initial["revision"], 0)
        self.assertIsNone(initial["snapshot_id"])
        self.assertEqual(initial["manifest"], {})
        self.assertEqual(self.catalog.history(), [])
        self.assertIsNone(self.catalog.plan("unknown"))
        draft = self.stage("plan-1")
        self.assertEqual(draft["snapshot_id"], "plan-1")
        self.assertEqual(draft["base_revision"], 0)
        self.assertIsNone(draft["base_snapshot"])
        self.assertEqual(self.catalog.plan("plan-1"), draft)
        self.assertEqual(self.catalog.head(), initial)
        deployment = self.catalog.promote("plan-1")
        self.assertEqual(deployment["action"], "promote")
        self.assertEqual(deployment["plan_id"], "plan-1")
        self.assertEqual(deployment["revision"], 1)
        self.assertIsNone(deployment["previous_snapshot"])
        self.assertEqual(self.catalog.head()["manifest"], {"orders": "um_orders_v1"})

    def test_reused_draft_identity_accepts_only_identical_evidence(self):
        draft = self.stage("plan-1")
        self.assertEqual(self.stage("plan-1"), draft)
        with self.assertRaises(CatalogError):
            self.stage("plan-1", "um_orders_v2")
        with self.assertRaises(CatalogError):
            self.catalog.stage("plan-1", 0, None, {"orders": "um_orders_v1"}, {"checks": []})
        self.assertEqual(self.catalog.plan("plan-1"), draft)
        self.assertEqual(self.catalog.history(), [])

    def test_a_blocking_check_cannot_move_the_publication(self):
        self.stage("plan-1")
        self.catalog.promote("plan-1")
        failed = self.stage("plan-2", "um_orders_v2", blocked=True)
        with self.assertRaises(BlockedPlan):
            self.catalog.promote("plan-2")
        self.assertTrue(failed["blocked"])
        self.assertFalse(self.catalog.plan("plan-2")["report"]["checks"][0]["passed"])
        self.assertEqual(self.catalog.head()["snapshot_id"], "plan-1")
        self.assertEqual(len(self.catalog.history()), 1)

    def test_manifest_requires_existing_permanent_tables_with_expected_names(self):
        self.connection.execute("CREATE TABLE unversioned AS SELECT 5 AS amount")
        self.connection.execute("CREATE TEMP TABLE um_scratch AS SELECT 6 AS amount")
        for physical in ("unversioned", "um_missing", "um_scratch"):
            with self.subTest(physical=physical):
                with self.assertRaises(CatalogError):
                    self.stage("invalid", physical)
                self.assertIsNone(self.catalog.plan("invalid"))
        self.assertEqual(self.catalog.history(), [])

    def test_materialization_and_draft_rollback_in_one_transaction(self):
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            with self.catalog.transaction():
                self.connection.execute("CREATE TABLE um_interrupted AS SELECT 99 AS amount")
                self.stage("interrupted", "um_interrupted")
                raise RuntimeError("cancelled")
        tables = self.connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_name='um_interrupted'"
        ).fetchall()
        self.assertEqual(tables, [])
        self.assertIsNone(self.catalog.plan("interrupted"))
        self.assertEqual(self.catalog.head()["revision"], 0)

    def test_revision_prevents_a_stale_promotion_after_rollback_to_same_snapshot(self):
        self.stage("plan-1")
        self.catalog.promote("plan-1")
        self.stage("plan-2", "um_orders_v2")
        self.stage("old-plan", "um_orders_v2")
        self.catalog.promote("plan-2")
        reversal = self.catalog.rollback(2, "undo-2")
        self.assertEqual(reversal["action"], "rollback")
        self.assertEqual(reversal["previous_snapshot"], "plan-2")
        self.assertEqual(reversal["snapshot_id"], "plan-1")
        self.assertEqual(self.catalog.head()["manifest"], {"orders": "um_orders_v1"})
        with self.assertRaises(StalePlan):
            self.catalog.promote("old-plan")
        self.assertEqual([item["revision"] for item in self.catalog.history()], [1, 2, 3])

    def test_reopening_and_replaying_commands_returns_original_deployments(self):
        self.stage("plan-1")
        first = self.catalog.promote("plan-1")
        self.stage("plan-2", "um_orders_v2")
        second = self.catalog.promote("plan-2")
        undo = self.catalog.rollback(2, "undo-2")
        self.stage("plan-3")
        latest = self.catalog.promote("plan-3")

        self.connection.close()
        self.connection = duckdb.connect(str(self.path))
        self.catalog = Catalog(self.connection)
        self.assertEqual(self.catalog.promote("plan-1"), first)
        self.assertEqual(self.catalog.promote("plan-2"), second)
        self.assertEqual(self.catalog.rollback(2, "undo-2"), undo)
        self.assertEqual(self.catalog.promote("plan-3"), latest)
        with self.assertRaises(CatalogError):
            self.catalog.rollback(latest["revision"], "undo-2")
        self.assertEqual(self.catalog.head()["revision"], latest["revision"])
        history = self.catalog.history()
        self.assertEqual([item["snapshot_id"] for item in history], ["plan-1", "plan-2", "plan-1", "plan-3"])
        self.assertEqual(self.catalog.plan("plan-2")["manifest"], {"orders": "um_orders_v2"})

    def test_stale_or_unavailable_rollback_does_not_append_history(self):
        self.stage("plan-1")
        self.catalog.promote("plan-1")
        self.stage("plan-2", "um_orders_v2")
        with self.assertRaises(CatalogError):
            self.catalog.rollback(1, "no-previous")
        self.catalog.promote("plan-2")
        with self.assertRaises(StalePlan):
            self.catalog.rollback(1, "late-undo")
        self.assertEqual(self.catalog.head()["snapshot_id"], "plan-2")
        self.assertEqual(len(self.catalog.history()), 2)

    def test_published_view_survives_renaming_the_database_file(self):
        self.stage("plan-1")
        self.catalog.promote("plan-1")
        self.connection.close()
        new_path = self.path.with_name("shared-copy.duckdb")
        self.path.rename(new_path)
        self.connection = duckdb.connect(str(new_path))
        self.assertEqual(self.connection.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])

    def test_sql_reader_observes_promoted_models_removals_and_rollback(self):
        self.catalog.stage("plan-1", 0, None, {
            "orders": "um_orders_v1", "old_orders": "um_orders_v1",
        }, {})
        self.catalog.promote("plan-1")
        with duckdb.connect(str(self.path)) as reader:
            self.stage("plan-2", "um_orders_v2")
            reader.execute("BEGIN TRANSACTION")
            self.assertEqual(reader.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])
            self.assertEqual(reader.execute("SELECT amount FROM published.old_orders").fetchall(), [(10,)])
            self.catalog.promote("plan-2")
            self.assertEqual(reader.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])
            self.assertEqual(reader.execute("SELECT amount FROM published.old_orders").fetchall(), [(10,)])
            reader.execute("COMMIT")
            self.assertEqual(reader.execute("SELECT amount FROM published.orders").fetchall(), [(15,)])
            remaining = reader.execute(
                "SELECT table_name FROM information_schema.views WHERE table_schema = 'published'"
            ).fetchall()
            self.assertEqual(remaining, [("orders",)])
            self.catalog.rollback(2, "undo-2")
            self.assertEqual(reader.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])
            self.assertEqual(reader.execute("SELECT amount FROM published.old_orders").fetchall(), [(10,)])

    def test_read_only_connection_can_inspect_deployment_evidence_and_sql_view(self):
        draft = self.stage("plan-1")
        deployment = self.catalog.promote("plan-1")
        self.connection.close()
        self.connection = duckdb.connect(str(self.path), read_only=True)
        reader = Catalog(self.connection, initialize=False)
        self.assertEqual(reader.head(), {
            "revision": 1, "snapshot_id": "plan-1", "manifest": {"orders": "um_orders_v1"},
        })
        self.assertEqual(reader.plan("plan-1"), draft)
        self.assertEqual(reader.history(), [deployment])
        self.assertEqual(self.connection.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])

    def test_failed_view_publication_restores_head_history_and_preexisting_relations(self):
        self.stage("plan-1")
        self.catalog.promote("plan-1")
        self.connection.execute("CREATE TABLE published.z_reserved AS SELECT 404 AS amount")
        self.catalog.stage("plan-2", 1, "plan-1", {
            "orders": "um_orders_v2", "z_reserved": "um_orders_v2",
        }, {})
        before = self.catalog.head(), self.catalog.history()
        with self.assertRaises((duckdb.Error, CatalogError)):
            self.catalog.promote("plan-2")
        self.assertEqual((self.catalog.head(), self.catalog.history()), before)
        self.assertEqual(self.connection.execute("SELECT amount FROM published.orders").fetchall(), [(10,)])
        self.assertEqual(self.connection.execute("SELECT amount FROM published.z_reserved").fetchall(), [(404,)])


if __name__ == "__main__":
    unittest.main()
