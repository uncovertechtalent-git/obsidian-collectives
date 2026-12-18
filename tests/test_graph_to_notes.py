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

    def test_readable_style(self):
        files = G.convert(GRAPH, {"body", "tree", "nav"}, "readable")
        text = files["example.org/docs/ADR-1 - Alpha.md"]
        self.assertIn("# ADR-1: Alpha", text)
        self.assertIn("| Kind | Docs page |", text)
        self.assertIn("| Lives at | [example.org/docs/a/](https://example.org/docs/a/) |", text)
        self.assertIn("| Tags | adr |", text)
        self.assertIn("First.", text)
        self.assertIn("This page is part of [[example.org/docs/index|Docs]].", text)
        self.assertIn("It links to [[github.com/acme/acme-tool|acme/tool]] and [[example.org/docs/README.md|README.md]].", text)  # same rank: by title
        self.assertNotIn("[[example.org/index|Home]]", text)  # nav is never shown in this style
        self.assertNotIn("## All links", text)  # only with more than TOP links one way
        self.assertNotIn("What the page says", text)
        self.assertNotIn("dropped", text)
        target = files["example.org/docs/README.md.md"]
        self.assertIn("**Linked from** 1 page: [[example.org/docs/ADR-1 - Alpha|ADR-1: Alpha]].", target)
        self.assertIn("The graph records no outgoing links for this page.", target)
        self.assertEqual(G.convert(GRAPH, {"body", "tree"}), G.convert(GRAPH, {"body", "tree"}, "list"))  # default unchanged

    def test_readable_many_links_keeps_every_link(self):
        nodes = [{"id": "https://example.org/hub/", "title": "Hub"}]
        nodes += [{"id": f"https://example.org/p{i}/", "title": f"P{i} | x"} for i in range(9)]
        links = [{"source": "https://example.org/hub/", "target": f"https://example.org/p{i}/", "kind": "body"} for i in range(9)]
        links += [{"source": f"https://example.org/p{i}/", "target": "https://example.org/p0/", "kind": "body"} for i in range(1, 9)]
        text = G.convert({"nodes": nodes, "links": links}, {"body", "tree"}, "readable")["example.org/Hub.md"]
        self.assertIn("It links to [[example.org/P0 - x|P0 - x]], ", text)  # most linked first; "|" in a title cannot break the link
        self.assertIn(", and 3 more.", text)
        tail = text.split("## All links")[1]
        for i in range(9):
            self.assertIn(f"[[example.org/P{i} - x|P{i} - x]]", tail)
        p0 = G.convert({"nodes": nodes, "links": links}, {"body", "tree"}, "readable")["example.org/P0 - x.md"]
        self.assertIn("**Linked from** 9 pages: ", p0)
        self.assertIn("Linked from: ", p0.split("## All links")[1])

    def test_readable_summaries_and_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "g.json").write_text(json.dumps(GRAPH))
            s = d / "sum" / "example.org" / "docs"
            s.mkdir(parents=True)
            (s / "ADR-1 - Alpha.md").write_text("Alpha decides the first thing.\n")
            (s / "README.md.md").write_text("x" * (G.MAX_SUMMARY + 1))  # too long: left out
            (d / "outside.md").write_text("never read")
            self.assertEqual(G.main([str(d / "g.json"), str(d / "notes"), "--style", "readable", "--summaries", str(d / "sum")]), 0)
            alpha = (d / "notes/example.org/docs/ADR-1 - Alpha.md").read_text()
            self.assertIn("## What the page says\n\nAlpha decides the first thing.\n", alpha)
            self.assertNotIn("What the page says", (d / "notes/example.org/docs/README.md.md").read_text())
            self.assertEqual(G.read_summary(d / "sum", "../outside"), "")  # a path that leaves the folder is refused
            (d / "c.toml").write_text('source = "notes"\ntarget = "out"\nindex_names = ["index.md"]\n')
            proj = P.project(P.Config.load(d / "c.toml"))
            self.assertEqual(proj.stats.unresolved, 0)
            page = proj.files["example.org/docs/ADR-1 - Alpha.md"].decode()
            self.assertIn("This page is part of [Docs](Readme.md).", page)
            with self.assertRaises(SystemExit):
                G.main([str(d / "g.json"), str(d / "n2"), "--summaries", str(d / "sum")])  # needs --style readable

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
