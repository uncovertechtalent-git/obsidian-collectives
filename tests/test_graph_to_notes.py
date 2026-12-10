import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import graph_to_notes as G  # noqa: E402
import projector as P  # noqa: E402

GRAPH = {
    "generated": "2026-01-01T00:00Z",
    "nodes": [
        {"id": "https://example.org/", "title": "Home", "kind": "page", "site": "ex"},
        {"id": "https://example.org/docs/", "title": "Docs", "kind": "doc", "date": "2026-01-02"},
        {"id": "https://example.org/docs/a/", "title": "ADR-1: Alpha", "kind": "doc", "desc": "First.", "tags": ["adr"],
         "secret_field": "dropped"},
        {"id": "https://example.org/docs/b/", "title": "README.md", "kind": "doc"},
        {"id": "https://example.org/docs/c/", "title": "README.md", "kind": "doc"},
        {"id": "https://github.com/acme/tool/", "title": "acme/tool", "kind": "github"},
    ],
    "links": [
        {"source": "https://example.org/docs/a/", "target": "https://example.org/docs/b/", "kind": "body"},
        {"source": "https://example.org/docs/a/", "target": "https://example.org/docs/", "kind": "tree"},
        {"source": "https://example.org/docs/a/", "target": "https://example.org/", "kind": "nav"},
        {"source": "https://example.org/docs/a/", "target": "https://github.com/acme/tool/", "kind": "body"},
        {"source": "https://example.org/docs/a/", "target": "https://nowhere.example/", "kind": "body"},
    ],
}


class TestConvert(unittest.TestCase):
    def test_paths(self):
        files = G.convert(GRAPH, {"body", "tree"})
        self.assertIn("example.org/index.md", files)
        self.assertIn("example.org/docs/index.md", files)
        self.assertIn("example.org/docs/ADR-1 - Alpha.md", files)
        self.assertIn("example.org/docs/README.md.md", files)
        self.assertIn("example.org/docs/README.md (c).md", files)  # title clash in one folder
        self.assertIn("github.com/acme/acme-tool.md", files)  # "/" in a title becomes "-"

    def test_content_and_fields(self):
        text = G.convert(GRAPH, {"body", "tree"})["example.org/docs/ADR-1 - Alpha.md"]
        self.assertIn("# ADR-1: Alpha", text)
        self.assertIn("First.", text)
        self.assertIn("[Open on example.org](https://example.org/docs/a/)", text)
        self.assertIn("## Part of\n\n- [[example.org/docs/index|Docs]]", text)
        self.assertIn("[[example.org/docs/README.md|README.md]]", text)
        self.assertNotIn("Navigation", text)  # nav not kept by default
        self.assertNotIn("nowhere", text)  # links to unknown nodes dropped
        self.assertNotIn("dropped", text)  # fields outside FIELDS never written
        target = G.convert(GRAPH, {"body", "tree"})["example.org/docs/README.md.md"]
        self.assertIn("## Linked from\n\n- [[example.org/docs/ADR-1 - Alpha|ADR-1: Alpha]]", target)

    def test_round_trip_through_projector(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "g.json").write_text(json.dumps(GRAPH))
            self.assertEqual(G.main([str(d / "g.json"), str(d / "notes")]), 0)
            (d / "c.toml").write_text('source = "notes"\ntarget = "out"\nindex_names = ["index.md"]\n')
            cfg = P.Config.load(d / "c.toml")
            proj = P.project(cfg)
            self.assertEqual(proj.stats.unresolved, 0)
            self.assertIn("example.org/docs/Readme.md", proj.files)
            alpha = proj.files["example.org/docs/ADR-1 - Alpha.md"].decode()
            self.assertIn("[Docs](Readme.md)", alpha)
            self.assertIn("[README.md](README.md.md)", alpha)

    def test_refuses_foreign_folder_and_small_graph(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "g.json").write_text(json.dumps(GRAPH))
            (d / "notes").mkdir()
            (d / "notes" / "mine.txt").write_text("x")
            with self.assertRaises(SystemExit):
                G.main([str(d / "g.json"), str(d / "notes")])
            self.assertEqual(G.main([str(d / "g.json"), str(d / "other"), "--min-nodes", "100"]), 1)
            self.assertFalse((d / "other").exists())

    def test_output_stable_across_hash_seeds(self):
        import os
        import subprocess
        graph = dict(GRAPH, links=GRAPH["links"] + [
            {"source": "https://example.org/docs/b/", "target": t, "kind": "body"}
            for t in ("https://example.org/docs/c/", "https://example.org/docs/a/")])
        graph["nodes"] = graph["nodes"] + [{"id": "https://example.org/docs/d/", "title": "README.md"}]
        graph["links"] = graph["links"] + [{"source": "https://example.org/docs/b/", "target": "https://example.org/docs/d/"}]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "g.json").write_text(json.dumps(graph))
            outs = []
            for seed in ("1", "2", "3"):
                env = dict(os.environ, PYTHONHASHSEED=seed)
                subprocess.run([sys.executable, str(Path(G.__file__)), str(d / "g.json"), str(d / seed)], env=env, check=True, capture_output=True)
                outs.append((d / seed / "example.org/docs/README.md.md").read_text())
            self.assertEqual(len(set(outs)), 1)

    def test_rerun_replaces(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "g.json").write_text(json.dumps(GRAPH))
            G.main([str(d / "g.json"), str(d / "notes")])
            small = dict(GRAPH, nodes=GRAPH["nodes"][:2])
            (d / "g.json").write_text(json.dumps(small))
            G.main([str(d / "g.json"), str(d / "notes")])
            self.assertFalse((d / "notes/github.com").exists())


if __name__ == "__main__":
    unittest.main()
