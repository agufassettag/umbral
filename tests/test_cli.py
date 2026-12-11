import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]


class ReleaseWorkflowTest(unittest.TestCase):
    def test_separate_processes_observe_only_published_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "review.duckdb"

            def cli(*args, code=0):
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "umbral", *args, "--db", str(db)],
                    cwd=PROJECT, env={**os.environ, "PYTHONUTF8": "1"},
                    capture_output=True, encoding="utf-8", timeout=30, check=False,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                return json.loads(result.stdout) if result.stdout else None

            initial = cli("init")
            self.assertEqual(initial, cli("init"))
            metrics = cli("metrics")
            broken = cli("plan", "--scenario", "broken", code=3)
            self.assertTrue(cli("report", broken["plan_id"])["blocked"])
            cli("promote", broken["plan_id"], code=3)
            self.assertEqual(cli("metrics"), metrics)
            fixed = cli("plan", "--scenario", "fixed")
            release = cli("promote", fixed["plan_id"])
            before = {row["platform"]: row["activated"] for row in metrics}
            after = {row["platform"]: row["activated"] for row in cli("metrics")}
            self.assertEqual(after, {**before, "web": before["web"] - 1, "ios": before["ios"] - 1})
            cli("rollback", "--expected-revision", str(release["revision"]), "--request-id", "test-revert")
            self.assertEqual(cli("metrics"), metrics)
            self.assertEqual([item["revision"] for item in cli("status")["history"]], [1, 2, 3])
