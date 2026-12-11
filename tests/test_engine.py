import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from umbral.engine import Engine, EngineError, Model, load_models, order_models, references, sql_diff


class GraphTests(unittest.TestCase):
    def test_diff_preserves_changes_to_final_newline(self):
        patch_text = sql_diff("metric", "SELECT 1", "SELECT 1\n")
        self.assertIn("-SELECT 1\n\\ No newline at end of file\n+SELECT 1", patch_text)

    def test_reference_scanner_ignores_comments_quotes_and_dollar_literals(self):
        sql = """-- {{ ref('skip') }}
            /* outer /* {{ ref('skip') }} */ test */
            SELECT 'don''t replace {{ ref(''skip'') }}', $$ {{ ref('skip') }} $$,
                   $body$ {{ ref('skip') }} $body$, "column_{{ref('skip')}}"
            FROM {{ ref('events') }} LEFT JOIN {{ref("accounts")}} USING (id)"""
        model = Model(sql, references(sql))
        self.assertEqual(model.parents, ["accounts", "events"])
        compiled = model.render({"accounts": "um_a", "events": "um_e"})
        self.assertIn('FROM "um_e" LEFT JOIN "um_a"', compiled)
        self.assertIn("/* {{ ref('skip') }} */", compiled)
        self.assertIn("$$ {{ ref('skip') }} $$", compiled)

    def test_unknown_references_cycle_collision_and_bad_template(self):
        def model(sql):
            return Model(sql, references(sql))
        select_b = model("SELECT * FROM {{ ref('b') }}")
        with self.assertRaisesRegex(EngineError, "desconocida.*a.*b"):
            order_models({"a": select_b}, {})
        with self.assertRaisesRegex(EngineError, "Ciclo"):
            order_models({"a": select_b, "b": model("SELECT * FROM {{ ref('a') }}")}, {})
        with self.assertRaisesRegex(EngineError, "mismo nombre"):
            order_models({"a": select_b}, {"a": "src.csv"})
        for bad in ("SELECT {{ ref(x) }}", "SELECT {{ abc }}", "/* unclosed", "SELECT 'unclosed"):
            with self.subTest(sql=bad), self.assertRaises(EngineError):
                references(bad)

    def test_overlay_can_only_replace_existing_sql(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "models").mkdir()
            (root / "overlay").mkdir()
            (root / "models" / "metric.sql").write_text("SELECT 1")
            (root / "overlay" / "new_metric.sql").write_text("SELECT 42")
            with self.assertRaisesRegex(EngineError, "inexistente.*new_metric"):
                load_models(root / "models", root / "overlay")


class MaterializationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.models = self.root / "models"
        self.models.mkdir()
        self.sources = {}
        for name in ("accounts", "events"):
            path = self.root / (name + ".csv")
            path.write_text("id\n1\n2\n")
            self.sources[name] = path
        self.sql("signals", "SELECT id FROM {{ ref('events') }}")
        self.sql("metric", "SELECT count(*)::INTEGER AS n FROM {{ ref('signals') }}")
        self.sql("volume", "SELECT count(*)::INTEGER AS n FROM {{ ref('accounts') }}")
        self.conn = duckdb.connect()
        self.addCleanup(self.conn.close)
        self.engine = Engine(self.conn)
        # Los contratos de negocio del dominio real se prueban en test_audit.
        mock = patch("umbral.engine.compare", return_value={"blocked": False})
        self.audit = mock.start()
        self.addCleanup(mock.stop)

    def sql(self, model, sql):
        (self.models / (model + ".sql")).write_text(sql, encoding="utf-8")

    def plan(self, **options):
        return self.engine.plan(self.models, self.sources, **options)

    def physical_tables(self):
        return {r[0] for r in self.conn.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'main' AND table_type='BASE TABLE'
        """).fetchall()}

    def test_replay_reuses_plan_and_partial_sql_rebuild_does_not_publish(self):
        base = self.plan()
        self.assertEqual(self.plan(), base)
        self.assertEqual(self.audit.call_count, 1)
        self.assertEqual(self.engine.catalog.head()["revision"], 0)
        self.engine.catalog.promote(base["plan_id"])
        self.sql("signals", "SELECT id FROM {{ ref('events') }} WHERE id = 2")
        candidate = self.plan()
        evidence = candidate["report"]["engine"]
        self.assertEqual(evidence["built"], ["signals", "metric"])
        self.assertEqual(evidence["reused"], ["volume"])
        self.assertEqual(evidence["models"]["signals"]["change"], "direct")
        diff = evidence["models"]["signals"]["sql_diff"]
        self.assertIn("--- activo/signals.sql\n+++ candidato/signals.sql", diff)
        self.assertIn("-SELECT id FROM {{ ref('events') }}", diff)
        self.assertIn("+SELECT id FROM {{ ref('events') }} WHERE id = 2", diff)
        self.assertEqual(evidence["models"]["metric"]["change"], "downstream")
        self.assertEqual(evidence["models"]["metric"]["sql_diff"], "")
        self.assertEqual(evidence["models"]["volume"]["change"], "unchanged")
        self.assertEqual(base["manifest"]["volume"], candidate["manifest"]["volume"])
        self.assertEqual(self.conn.execute('SELECT n FROM "' + candidate["manifest"]["metric"] + '"').fetchone(), (1,))
        self.assertEqual(self.engine.catalog.head()["snapshot_id"], base["snapshot_id"])
        # Un escenario distinto puede reusar artefactos de un candidato todavía inactivo.
        same_sql = self.plan(scenario="segunda-revision")
        self.assertNotEqual(same_sql["plan_id"], candidate["plan_id"])
        self.assertEqual(same_sql["manifest"], candidate["manifest"])
        self.assertEqual(same_sql["report"]["engine"]["built"], [])

    def test_source_bytes_change_only_invalidates_descendants(self):
        before = self.plan()
        self.engine.catalog.promote(before["plan_id"])
        self.sources["accounts"].write_text("id\n1\n2\n3\n")
        after = self.plan()
        meta = after["report"]["engine"]
        self.assertEqual(meta["built"], ["volume"])
        self.assertEqual(meta["models"]["volume"]["change"], "downstream")
        self.assertEqual(meta["sources"]["accounts"]["change"], "direct")
        self.assertEqual(meta["sources"]["events"]["change"], "unchanged")
        self.assertNotEqual(before["manifest"]["accounts"], after["manifest"]["accounts"])
        self.assertEqual(before["manifest"]["metric"], after["manifest"]["metric"])

    def test_crlf_and_relative_source_location_do_not_change_identity(self):
        self.sql("signals", "SELECT id\nFROM {{ ref('events') }}\n")
        first = self.plan()
        (self.models / "signals.sql").write_bytes(b"SELECT id\r\nFROM {{ ref('events') }}\r\n")
        other = self.root / "other.csv"
        other.write_bytes(self.sources["events"].read_bytes())
        self.sources["events"] = other
        self.assertEqual(self.plan()["plan_id"], first["plan_id"])

    def test_whole_transaction_rolls_back_when_late_query_or_audit_fails(self):
        base = self.plan()
        self.engine.catalog.promote(base["plan_id"])
        before_tables = self.physical_tables()
        self.sources["events"].write_text("id\n2\n4\n")
        self.sql("metric", "SELECT nonexistent FROM {{ ref('signals') }}")
        with self.assertRaisesRegex(EngineError, "Modelo metric"):
            self.plan()
        self.assertEqual(self.physical_tables(), before_tables)
        self.sql("metric", "SELECT id FROM {{ ref('signals') }}")
        self.audit.side_effect = ValueError("Contrato de auditoría inválido")
        with self.assertRaisesRegex(ValueError, "auditoría"):
            self.plan()
        self.assertEqual(self.physical_tables(), before_tables)
        self.assertEqual(self.engine.catalog.head()["snapshot_id"], base["snapshot_id"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM umbral_catalog.plans").fetchone(), (1,))

    def test_query_contract_preserves_atomicity(self):
        self.conn.execute("CREATE TABLE external_seed AS SELECT 1 AS id")
        for sql in (
            "SELECT 1; SELECT 2",
            "CREATE TABLE accidental AS SELECT 1",
            "SELECT * FROM external_seed",
            "SELECT random()",
            "SELECT now()",
            "SELECT current_timestamp",
            "SELECT * FROM range(10)",
        ):
            self.sql("signals", sql)
            with self.subTest(sql=sql), self.assertRaisesRegex(EngineError, "Modelo signals"):
                self.plan()
            self.assertEqual(self.physical_tables(), {"external_seed"})
            self.assertEqual(self.engine.catalog.head()["revision"], 0)

    def test_invalid_sql_never_writes_tables_or_deployment(self):
        self.sql("signals", "select 1,,")
        with self.assertRaisesRegex(EngineError, "Modelo signals"):
            self.plan()
        self.assertEqual(self.physical_tables(), set())
        self.assertEqual(self.engine.catalog.history(), [])
