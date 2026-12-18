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

With --style readable a note reads as a page: a table of key facts, the
description as the lead, a summary when --summaries holds one for the note,
sentences that name the most linked pages, and the complete link lists as one
paragraph each. No link is left out, and nothing is fetched or generated.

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
from urllib.parse import quote, unquote, urlsplit

FIELDS = ("id", "title", "kind", "site", "desc", "date", "tags")
MARKER = ".graph-to-notes-output"
SECTIONS = {"body": "Links", "tree": "Part of", "nav": "Navigation"}
KIND_LABELS = {"doc": "Docs page", "page": "Page", "tag": "Tag", "topic": "Topic", "service": "Service",
               "github": "Repository on GitHub", "substack": "Substack post", "reddit": "Reddit post",
               "dashboard": "Dashboard"}
TOP = 6  # links a readable sentence names before it says "and N more"
MAX_SUMMARY = 20_000  # characters; a longer summary file is left out
UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r"\s*:\s*", " - ", s)
    s = UNSAFE.sub("-", s).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return (s[:limit].rstrip() or "untitled")


def safe_host(host: str) -> str:
    """The host as a folder name. An ordinary host, also one with a port, stays as
    it is; only what could leave the output folder or break a link is replaced."""
    host = re.sub(r"[\\/|\[\]\x00-\x1f]", "-", host)
    return host if host.strip(". ") else "untitled"


def url_parts(url: str) -> list[str]:
    u = urlsplit(url)
    host = safe_host(u.netloc.lower().removeprefix("www.") or "local")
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


def oxford(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def cell(s: str) -> str:
    """Text for a table cell: one line, no column break, and no markup of its own."""
    s = re.sub(r"\s+", " ", s).replace("\\", "/").replace("|", "-").strip()
    return re.sub(r"([\[\]`<>*_])", r"\\\1", s)


def href(url: str) -> str:
    """A URL that cannot end its Markdown link or break a table row."""
    return re.sub(r"[\s|()<>\\]", lambda m: quote(m.group(), safe=""), url)


def read_summary(summaries: Path | None, note_path: str) -> str:
    """The summary somebody wrote for this note, or ''. It lies in the summaries
    folder under the note's own relative path."""
    if summaries is None:
        return ""
    root = summaries.resolve()
    f = (root / (note_path + ".md")).resolve()
    if root not in f.parents or not f.is_file() or f.stat().st_size > 4 * MAX_SUMMARY:
        return ""
    text = f.read_text(encoding="utf-8-sig", errors="replace").strip()
    return text if len(text) <= MAX_SUMMARY else ""


def render_readable(node: dict, out_links: dict, in_links: list, paths: dict, titles: dict,
                    indeg: dict, summary: str) -> str:
    nid = node["id"]

    def link(target: str) -> str:
        return f"[[{paths[target]}|{titles[target].replace('|', '-').replace(']]', '] ]')}]]"

    def ranked(targets) -> list[str]:  # most linked first, then by title
        return sorted(set(targets) - {nid}, key=lambda t: (-indeg.get(t, 0), titles[t].lower(), t))

    def by_title(targets: list[str]) -> list[str]:
        return sorted(targets, key=lambda t: (titles[t].lower(), t))

    fm = ["---"]
    for key, label in (("kind", "type"), ("site", "site"), ("date", "updated")):
        if node.get(key):
            fm.append(f"{label}: {yaml_str(str(node[key]))}")
    tags = [str(t) for t in node.get("tags") or []]
    if tags:
        fm.append("tags: [" + ", ".join(yaml_str(t) for t in tags) + "]")
    fm.append("---")
    title = node.get("title") or nid
    kind = str(node.get("kind") or "")
    shown = nid.split("://", 1)[-1]
    lines = [*fm, f"# {title}", "", "| Key facts | |", "|---|---|"]
    if kind:
        lines.append(f"| Kind | {cell(KIND_LABELS.get(kind, kind))} |")
    lines.append(f"| Lives at | [{cell(shown)}]({href(nid)}) |")
    if node.get("date"):
        lines.append(f"| Date | {cell(str(node['date']))} |")
    if tags:
        lines.append(f"| Tags | {cell(', '.join(tags))} |")
    lines.append("")
    if node.get("desc"):
        lines += [node["desc"].strip(), ""]
    if summary:
        lines += ["## What the page says", "", summary, ""]
    parents, body, back = ranked(out_links.get("tree", [])), ranked(out_links.get("body", [])), ranked(in_links)
    sit = []
    if parents:
        sit.append(f"This page is part of {oxford([link(t) for t in parents])}.")
    if body:
        names, more = [link(t) for t in body[:TOP]], len(body) - TOP
        sit.append(f"It links to {', '.join(names)}, and {more} more." if more > 0 else f"It links to {oxford(names)}.")
    if not sit:
        sit.append("The graph records no outgoing links for this page.")
    lines += ["## Where it sits", "", " ".join(sit), ""]
    if back:
        names, more = [link(t) for t in back[:TOP]], len(back) - TOP
        head = f"**Linked from** {len(back)} page{'s' if len(back) != 1 else ''}: "
        lines += [head + (f"{', '.join(names)}, and {more} more." if more > 0 else f"{oxford(names)}."), ""]
    if len(body) > TOP or len(back) > TOP:
        lines += ["## All links", ""]
        if len(body) > TOP:
            lines += ["Links to: " + oxford([link(t) for t in by_title(body)]) + ".", ""]
        if len(back) > TOP:
            lines += ["Linked from: " + oxford([link(t) for t in by_title(back)]) + ".", ""]
    return "\n".join(lines).rstrip() + "\n"


def convert(graph: dict, kinds: set[str], style: str = "list", summaries: Path | None = None) -> dict[str, str]:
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
    clashes = len(nodes) - len({paths[n["id"]].lower() for n in nodes})
    if clashes:  # two ids that differ only in what a file name cannot hold
        print(f"warning: {clashes} node(s) share a note path with another node and are left out", file=sys.stderr)
    if style != "readable":
        return {paths[n["id"]] + ".md": render(n, out[n["id"]], back[n["id"]], paths, titles, kinds) for n in nodes}
    readable = kinds - {"nav"}  # site navigation is no reading matter
    indeg = {i: len(set(srcs) - {i}) for i, srcs in back.items()}
    return {paths[n["id"]] + ".md": render_readable(
        n, {k: v for k, v in out[n["id"]].items() if k in readable}, back[n["id"]], paths, titles, indeg,
        read_summary(summaries, paths[n["id"]])) for n in nodes}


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
    ap.add_argument("--style", choices=("list", "readable"), default="list",
                    help="list: link lists per section (default); readable: key facts, sentences, one-line link lists")
    ap.add_argument("--summaries", type=Path,
                    help="with --style readable: folder of summaries, <note path>.md each, shown as 'What the page says'")
    args = ap.parse_args(argv)
    graph = json.loads(args.graph.read_text(encoding="utf-8"))
    kinds = {k.strip() for k in args.links.split(",") if k.strip()}
    if args.summaries and args.style != "readable":
        ap.error("--summaries needs --style readable")
    if args.summaries and not args.summaries.is_dir():
        ap.error(f"--summaries {args.summaries}: no such folder")
    files = convert(graph, kinds, args.style, args.summaries)
    if len(files) < args.min_nodes:
        print(f"graph has {len(files)} nodes, fewer than --min-nodes {args.min_nodes}: nothing written", file=sys.stderr)
        return 1
    write_tree(files, args.dest)
    print(f"{len(files)} notes from graph generated {graph.get('generated', '?')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
