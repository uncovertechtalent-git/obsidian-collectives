#!/usr/bin/env python3
"""Turn a link graph (JSON nodes and links) into a folder of Obsidian-style notes.

Input, as written by a site crawler:

    {"generated": "...",
     "nodes": [{"id": "<url>", "title": "...", "kind": "...", "site": "...",
                "desc": "...", "date": "...", "tags": [...]}, ...],
     "links": [{"source": "<url>", "target": "<url>", "kind": "body|nav|tree"}, ...]}

Only id and title are required. Each node becomes one note under
<host>/<url path>: a node whose URL has other nodes below it becomes that
folder's index.md, any other node a note named after its title. The note holds
the description, a link to the live URL, the links it makes, the page it sits
under and the pages that link to it, as [[wikilinks]] that projector.py turns
into Collectives links. Only the fields listed in FIELDS are carried over.

The output folder is rebuilt on every run. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

FIELDS = ("id", "title", "kind", "site", "desc", "date", "tags")
MARKER = ".graph-to-notes-output"
SECTIONS = {"body": "Links", "tree": "Part of", "nav": "Navigation"}
UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r"\s*:\s*", " - ", s)
    s = UNSAFE.sub("-", s).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return (s[:limit].rstrip() or "untitled")


def url_parts(url: str) -> list[str]:
    u = urlsplit(url)
    host = u.netloc.lower().removeprefix("www.") or "local"
    segs = [safe_name(unquote(p), 80) for p in u.path.split("/") if p]
    return [host, *segs]


def plan_paths(nodes: list[dict]) -> dict[str, str]:
    """Node id -> note path (without .md)."""
    parts = {n["id"]: url_parts(n["id"]) for n in nodes}
    prefixes = set()
    for p in parts.values():
        for i in range(1, len(p)):
            prefixes.add(tuple(p[:i]))
    paths, taken = {}, set()
    for n in sorted(nodes, key=lambda n: n["id"]):
        p = parts[n["id"]]
        if tuple(p) in prefixes or len(p) == 1:
            path = posixpath.join(*p, "index")
        else:
            base = posixpath.join(*p[:-1], safe_name(n.get("title") or p[-1]))
            path = base
            if path.lower() in taken:
                path = f"{base} ({p[-1]})"
            k = 2
            while path.lower() in taken:
                path = f"{base} ({p[-1]} {k})"
                k += 1
        taken.add(path.lower())
        paths[n["id"]] = path
    return paths


def yaml_str(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)


def render(node: dict, out_links: dict, in_links: list, paths: dict, titles: dict, kinds: set[str]) -> str:
    fm = ["---"]
    for key, label in (("kind", "type"), ("site", "site"), ("date", "updated")):
        if node.get(key):
            fm.append(f"{label}: {yaml_str(str(node[key]))}")
    tags = [str(t) for t in node.get("tags") or []]
    if tags:
        fm.append("tags: [" + ", ".join(yaml_str(t) for t in tags) + "]")
    fm.append("---")
    title = node.get("title") or node["id"]
    lines = [*fm, f"# {title}", ""]
    if node.get("desc"):
        lines += [node["desc"].strip(), ""]
    host = urlsplit(node["id"]).netloc or node["id"]
    lines += [f"[Open on {host}]({node['id']})", ""]

    def link(target: str) -> str:
        return f"[[{paths[target]}|{titles[target].replace('|', '-').replace(']]', '] ]')}]]"

    for kind in ("tree", "body", "nav"):
        if kind not in kinds:
            continue
        targets = sorted(set(out_links.get(kind, [])) - {node["id"]}, key=lambda t: (titles[t].lower(), t))
        if targets:
            lines += [f"## {SECTIONS[kind]}", ""] + [f"- {link(t)}" for t in targets] + [""]
    sources = sorted(set(in_links) - {node["id"]}, key=lambda t: (titles[t].lower(), t))
    if sources:
        lines += ["## Linked from", ""] + [f"- {link(s)}" for s in sources] + [""]
    return "\n".join(lines).rstrip() + "\n"


def convert(graph: dict, kinds: set[str]) -> dict[str, str]:
    nodes = [{k: n[k] for k in FIELDS if k in n} for n in graph.get("nodes", []) if n.get("id")]
    ids = {n["id"] for n in nodes}
    paths = plan_paths(nodes)
    titles = {n["id"]: (n.get("title") or n["id"]) for n in nodes}
    out: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    back: dict[str, list] = defaultdict(list)
    for l in graph.get("links", []):
        s, t, k = l.get("source"), l.get("target"), l.get("kind", "body")
        if s in ids and t in ids and k in kinds:
            out[s][k].append(t)
            if k != "nav":
                back[t].append(s)
    return {paths[n["id"]] + ".md": render(n, out[n["id"]], back[n["id"]], paths, titles, kinds) for n in nodes}


def write_tree(files: dict[str, str], dest: Path) -> None:
    """Replace dest with exactly these files. Refuses a non-empty folder that
    this tool did not make."""
    if dest.exists() and any(dest.iterdir()) and not (dest / MARKER).exists():
        raise SystemExit(f"{dest} is not empty and has no {MARKER}: refusing to replace it")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".graph-to-notes-", dir=dest.parent))
    for rel, text in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (tmp / MARKER).write_text("Written by graph_to_notes.py; replaced on every run.\n")
    if dest.exists():
        old = dest.with_name(dest.name + ".old")
        if old.exists():
            shutil.rmtree(old)
        os.replace(dest, old)
        os.replace(tmp, dest)
        shutil.rmtree(old)
    else:
        os.replace(tmp, dest)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("graph", type=Path, help="graph JSON file")
    ap.add_argument("dest", type=Path, help="output folder, replaced on every run")
    ap.add_argument("--links", default="body,tree", help="link kinds to keep (default body,tree; nav is site navigation)")
    ap.add_argument("--min-nodes", type=int, default=1, help="refuse a graph with fewer nodes")
    args = ap.parse_args(argv)
    graph = json.loads(args.graph.read_text(encoding="utf-8"))
    kinds = {k.strip() for k in args.links.split(",") if k.strip()}
    files = convert(graph, kinds)
    if len(files) < args.min_nodes:
        print(f"graph has {len(files)} nodes, fewer than --min-nodes {args.min_nodes}: nothing written", file=sys.stderr)
        return 1
    write_tree(files, args.dest)
    print(f"{len(files)} notes from graph generated {graph.get('generated', '?')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
