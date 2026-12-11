import json
import tempfile
import unittest
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path

from umbral.__main__ import make_incident
from umbral.presentation import render_case


class InspectCase(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.assets = []
        self.script_json = ""
        self.in_json = False
        self.script_count = 0
        self.edges = 0

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "id" in values:
            self.ids.append(values["id"])
        if tag == "script":
            self.script_count += 1
            self.in_json = values.get("id") == "incident-data"
        if tag == "path" and "marker-end" in values:
            self.edges += 1
        if "src" in values:
            self.assets.append(values["src"])
        if "href" in values:
            self.assets.append(values["href"])

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_json = False

    def handle_data(self, data):
        if self.in_json:
            self.script_json += data


class TestCasePresentation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.incident = make_incident()

    def render(self, incident):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "subfolder" / "caso.html"
            render_case(incident, output)
            content = output.read_text(encoding="utf-8")
        parser = InspectCase()
        parser.feed(content)
        parser.close()
        return content, parser

    def test_real_case_is_offline_reproducible_and_contains_the_exact_evidence(self):
        content, parser = self.render(self.incident)
        self.assertEqual(json.loads(parser.script_json), self.incident)
        self.assertEqual(len(parser.ids), len(set(parser.ids)))
        self.assertEqual(parser.script_count, 2)
        self.assertEqual(self.render(self.incident)[0], content)
        self.assertTrue(all(link.startswith(("#", "data:")) for link in parser.assets))
        for section in ("view-broken", "view-fixed", "arquitectura", "historial"):
            self.assertIn(section, parser.ids)
        self.assertIn("Publicación bloqueada", content)
        self.assertIn("Apta para publicar", content)
        self.assertIn("Reversión al snapshot anterior", content)
        self.assertIn("Comparar SQL base y candidato", content)
        self.assertIn('class="minus"', content)
        self.assertIn('class="plus"', content)
        expected_edges = sum(
            len(model["parents"])
            for plan in self.incident["scenarios"].values()
            for model in plan["report"]["engine"]["models"].values()
        )
        self.assertGreater(expected_edges, 0)
        self.assertEqual(parser.edges, expected_edges)

    def test_external_text_remains_inert_in_markup_and_embedded_json(self):
        incident = deepcopy(self.incident)
        marker = '</script><script id="injected">document.write("marca & < >")</script>@@FIXED@@'
        incident["scenarios"]["broken"]["report"]["checks"][0]["detail"] = marker
        content, parser = self.render(incident)
        self.assertNotIn("injected", parser.ids)
        self.assertEqual(parser.script_count, 2)
        self.assertEqual(json.loads(parser.script_json), incident)
        self.assertIn("&lt;/script&gt;", content)

    def test_case_requires_both_saved_runs(self):
        with self.assertRaisesRegex(ValueError, "broken y fixed"):
            self.render({"scenarios": {"broken": {}}})


if __name__ == "__main__":
    unittest.main()
