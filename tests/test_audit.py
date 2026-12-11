import json
import tempfile
import unittest
from pathlib import Path

import duckdb

from umbral.audit import COLUMNS, SAMPLE_LIMIT, compare, segment
from umbral.catalog import BlockedPlan
from umbral.engine import Engine


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect(":memory:")
        self.addCleanup(self.db.close)

    def snapshot(self, prefix, groups):
        """Cada grupo declara plataforma, número de elegibles y número de activadas."""
        self.db.execute(f"CREATE TABLE {prefix}_groups(platform VARCHAR, eligible INTEGER, activated INTEGER)")
        self.db.executemany(f"INSERT INTO {prefix}_groups VALUES (?, ?, ?)", groups)
        queries = {
            "account_activation": f"""
                SELECT platform || '-' || n.i AS account_id, platform,
                       TIMESTAMP '2026-01-01' AS signup_at, n.i <= eligible AS is_eligible,
                       n.i <= activated AS is_activated
                FROM {prefix}_groups, LATERAL range(1, greatest(eligible, 1) + 1) AS n(i)
            """,
            "accounts": f"SELECT account_id, platform, signup_at FROM {prefix}_account_activation",
            "events": f"""SELECT account_id || '-msg' AS delivery_id, account_id || '-evt' AS event_id,
                             account_id, signup_at AS event_at, 'published' AS event_name, 'human' AS actor_type
                          FROM {prefix}_account_activation WHERE is_activated""",
            "activation_signals": f"SELECT event_id, account_id, event_at FROM {prefix}_events",
            "activation_by_segment": f"""
                SELECT platform, eligible, activated, activated / nullif(eligible, 0) AS activation_rate
                FROM {prefix}_groups
            """,
            "activation_global": f"""
                SELECT 'activation' AS metric, sum(eligible)::BIGINT AS eligible, sum(activated)::BIGINT AS activated,
                       sum(activated) / nullif(sum(eligible), 0) AS activation_rate FROM {prefix}_groups
            """,
            "signup_volume": f"SELECT platform, count(*) AS signups FROM {prefix}_accounts GROUP BY platform",
        }
        for model, query in queries.items():
            self.db.execute(f"CREATE TABLE {prefix}_{model} AS {query}")
        return {model: f"{prefix}_{model}" for model in COLUMNS}

    def test_global_stability_does_not_hide_android_regression(self):
        base = self.snapshot("b", [("web", 400, 200), ("ios", 100, 50), ("android", 20, 12)])
        broken = self.snapshot("a", [("web", 400, 199), ("ios", 100, 49), ("android", 20, 6)])
        fixed = self.snapshot("f", [("web", 400, 199), ("ios", 100, 49), ("android", 20, 12)])
        report = compare(self.db, base, broken)
        groups = {s["group"]: s for s in report["segments"]}
        self.assertTrue(report["blocked"])
        self.assertEqual(groups["global"]["level"], "pass")
        self.assertEqual(groups["android"]["delta_pp"], -30)
        self.assertEqual(groups["android"]["level"], "block")
        self.assertEqual(compare(self.db, base, fixed)["verdict"], "passed")
        self.assertEqual(json.dumps(report, allow_nan=False), json.dumps(compare(self.db, base, broken), allow_nan=False))

    def test_diff_is_null_safe_bidirectional_and_capped_per_model(self):
        old = self.snapshot("b", [("web", 30, 20)])
        new = self.snapshot("a", [("web", 30, 20)])
        self.db.execute("ALTER TABLE b_events ADD COLUMN note VARCHAR")
        self.db.execute("ALTER TABLE a_events ADD COLUMN note VARCHAR")
        self.db.execute("UPDATE b_events SET note='anterior' WHERE delivery_id IN ('web-10-msg', 'web-12-msg')")
        self.db.execute("UPDATE a_events SET note='nueva' WHERE delivery_id IN ('web-11-msg', 'web-12-msg')")
        self.db.execute("DELETE FROM a_events WHERE delivery_id='web-1-msg'")
        self.db.execute("INSERT INTO a_events SELECT 'alta-' || delivery_id, * EXCLUDE(delivery_id) "
                        "FROM b_events WHERE delivery_id='web-1-msg'")
        report = compare(self.db, old, new)
        events = next(d for d in report["models"] if d["model"] == "events")
        self.assertEqual((1, 1, 3), (events["added"], events["removed"], events["modified"]))
        rows = {s["key"]["delivery_id"]: s for s in events["sampled"]}
        self.assertIsNone(rows["alta-web-1-msg"]["before"])
        self.assertIsNone(rows["web-1-msg"]["after"])
        self.assertIsNone(rows["web-10-msg"]["after"]["note"])
        self.assertIsNone(rows["web-11-msg"]["before"]["note"])
        self.db.execute("UPDATE a_events SET note='muchos'")
        events = next(d for d in compare(self.db, old, new)["models"] if d["model"] == "events")
        self.assertEqual(events["modified"], 19)
        self.assertEqual(len(events["sampled"]), SAMPLE_LIMIT)
        keys = [s["key"]["delivery_id"] for s in events["sampled"]]
        self.assertEqual(keys, sorted(keys))

    def test_repeated_or_null_keys_block_and_disable_ambiguous_diff(self):
        snapshot = self.snapshot("a", [("web", 30, 20)])
        self.db.execute("INSERT INTO a_events SELECT * FROM a_events LIMIT 1")
        self.db.execute("UPDATE a_accounts SET account_id=NULL WHERE account_id='web-1'")
        report = compare(self.db, {}, snapshot)
        invalid = {(r["scope"], r["id"]) for r in report["checks"] if r["level"] == "block"}
        self.assertTrue(report["blocked"])
        self.assertIn(("accounts", "primary_key"), invalid)
        self.assertIn(("events", "primary_key"), invalid)
        for row in report["models"]:
            if row["model"] in ("accounts", "events"):
                self.assertFalse(row["comparable"])
                self.assertIsNone(row["added"])

    def test_missing_models_or_required_columns_fail_with_evidence(self):
        old = self.snapshot("b", [("web", 30, 20)])
        new = self.snapshot("a", [("web", 30, 20)])
        new.pop("activation_by_segment")
        self.db.execute("ALTER TABLE a_signup_volume DROP COLUMN signups")
        report = compare(self.db, old, new)
        invalid = {(r["scope"], r["id"]) for r in report["checks"] if r["level"] == "block"}
        self.assertIn(("activation_by_segment", "missing_table"), invalid)
        self.assertIn(("signup_volume", "columns"), invalid)
        row = next(d for d in report["models"] if d["model"] == "activation_by_segment")
        self.assertEqual(row["removed"], 1)

    def test_optional_columns_may_change_type_without_aborting_a_transaction(self):
        old = self.snapshot("b", [("web", 30, 20)])
        new = self.snapshot("a", [("web", 30, 20)])
        self.db.execute("ALTER TABLE b_events ADD COLUMN annotation INTEGER DEFAULT 1")
        self.db.execute("ALTER TABLE a_events ADD COLUMN annotation VARCHAR DEFAULT 'resuelto'")
        self.db.execute("BEGIN")
        result = compare(self.db, old, new)
        self.db.execute("COMMIT")
        self.assertEqual(result["verdict"], "passed")
        events = next(d for d in result["models"] if d["model"] == "events")
        self.assertEqual(events["modified"], 20)
        self.assertEqual(events["sampled"][0]["before"]["annotation"], 1)
        self.assertEqual(events["sampled"][0]["after"]["annotation"], "resuelto")

    def test_invalid_metric_types_are_persisted_as_a_blocked_engine_plan(self):
        root = Path(__file__).resolve().parents[1]
        sources = {name: root / "data" / f"{name}.csv" for name in ("accounts", "events")}
        with tempfile.TemporaryDirectory() as directory:
            overlay = Path(directory) / "overlay"
            overlay.mkdir()
            (overlay / "activation_global.sql").write_text("""
                SELECT 'activation' AS metric, 'abc' AS eligible, count(*) AS activated, 0.5 AS activation_rate
                FROM {{ ref('account_activation') }}
            """, encoding="utf-8")
            (overlay / "activation_by_segment.sql").write_text("""
                SELECT platform, count(*) AS eligible, 'abc' AS activated, 0.5 AS activation_rate
                FROM {{ ref('account_activation') }} GROUP BY platform
            """, encoding="utf-8")
            database = str(Path(directory) / "catalog.duckdb")
            with duckdb.connect(database) as conn:
                engine = Engine(conn)
                baseline = engine.plan(root / "models", sources)
                engine.catalog.promote(baseline["plan_id"])
                plan = engine.plan(root / "models", sources, overlay=overlay)
            with duckdb.connect(database) as conn:
                catalog = Engine(conn).catalog
                stored = catalog.plan(plan["plan_id"])
                self.assertEqual(stored["report"]["verdict"], "blocked")
                failures = {c["scope"]: c["detail"] for c in stored["report"]["checks"]
                            if c["id"] == "column_types" and c["level"] == "block"}
                self.assertIn("eligible: VARCHAR", failures["activation_global"])
                self.assertIn("activated: VARCHAR", failures["activation_by_segment"])
                self.assertEqual({row["reason"] for row in stored["report"]["segments"]}, {"invalid_relation"})
                with self.assertRaises(BlockedPlan):
                    catalog.promote(plan["plan_id"])
                self.assertEqual(catalog.head()["snapshot_id"], baseline["plan_id"])

    def test_disappearing_new_small_and_underpowered_groups_are_visible(self):
        old = self.snapshot("b", [("lost", 20, 10), ("shrinks", 20, 10), ("small", 10, 5), ("empty", 0, 0)])
        new = self.snapshot("a", [("new", 20, 10), ("shrinks", 19, 10), ("small", 10, 0), ("empty", 0, 0)])
        report = compare(self.db, old, new)
        rows = {r["group"]: (r["level"], r["reason"]) for r in report["segments"]}
        self.assertEqual(rows["lost"], ("block", "removed"))
        self.assertEqual(rows["new"], ("warning", "added"))
        self.assertEqual(rows["shrinks"], ("block", "coverage_lost"))
        self.assertEqual(rows["small"], ("warning", "insufficient_coverage"))
        self.assertEqual(rows["empty"], ("warning", "insufficient_coverage"))
        self.assertNotIn("block", {r["level"] for r in report["checks"]})

    def test_small_lost_group_warns_and_bootstrap_avoids_false_drift(self):
        old = self.snapshot("b", [("small", 4, 2), ("web", 100, 50)])
        new = self.snapshot("a", [("web", 100, 50)])
        self.assertEqual(compare(self.db, {}, old)["verdict"], "passed")
        report = compare(self.db, old, new)
        self.assertFalse(report["blocked"])
        self.assertEqual(report["verdict"], "warning")

    def test_invalid_rates_denominators_nulls_and_cross_model_contracts(self):
        new = self.snapshot("a", [("web", 24, 12), ("empty", 0, 0)])
        self.db.execute("UPDATE a_activation_by_segment SET activation_rate='NaN'::DOUBLE WHERE platform='web'")
        self.db.execute("UPDATE a_activation_by_segment SET activation_rate=0 WHERE platform='empty'")
        self.db.execute("UPDATE a_activation_global SET eligible=11")
        self.db.execute("UPDATE a_events SET actor_type=NULL, account_id='sin-cuenta' WHERE delivery_id='web-1-msg'")
        self.db.execute("UPDATE a_events SET event_name='   ' WHERE delivery_id='web-2-msg'")
        self.db.execute("UPDATE a_account_activation SET is_eligible=FALSE WHERE account_id='web-2'")
        self.db.execute("UPDATE a_signup_volume SET signups=0")
        report = compare(self.db, {}, new)
        self.assertTrue(report["blocked"])
        json.dumps(report, allow_nan=False)
        failures = {(r["scope"], r["id"]): r["value"] for r in report["checks"] if r["level"] == "block"}
        self.assertEqual(failures["activation_by_segment", "rate_contract"], 2)
        self.assertEqual(failures["events", "required_values"], 2)
        for expected in [("activation_global", "rate_contract"), ("activation_signals", "event_origin"),
                         ("events", "account_fk"), ("account_activation", "eligibility"),
                         ("activation_global", "rollup"), ("signup_volume", "signup_totals")]:
            self.assertIn(expected, failures)

    def test_exact_threshold_is_inclusive_even_for_recurring_fractions(self):
        for scope, eligible_after, activated_after, limit in [("segment", 460, 63, 5), ("global", 1150, 123, 2)]:
            with self.subTest(scope=scope):
                old = (23, 2, 2 / 23)
                new = (eligible_after, activated_after, activated_after / eligible_after)
                result = segment(scope, "grupo", old, new, False)
                self.assertEqual((result["delta_pp"], result["level"]), (limit, "pass"))
                larger = (eligible_after, activated_after + 1, (activated_after + 1) / eligible_after)
                self.assertEqual(segment(scope, "grupo", old, larger, False)["level"], "block")


if __name__ == "__main__":
    unittest.main()
