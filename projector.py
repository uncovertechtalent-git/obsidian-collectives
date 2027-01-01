#!/usr/bin/env python3
"""Project an Obsidian vault into a Nextcloud Collectives folder, one way.

The vault is the source for the pages this tool writes: every run brings those
pages in step with the vault, so edits made to them in the collective are
overwritten (with plain_pages they are kept and reported) and a page whose
source note is gone is deleted. The tool keeps a
list of the files it wrote (the manifest) and touches no other file, so pages
that people write in the same collective stay as they are.

Python 3.11+, standard library only. See README.md for the mapping rules.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

MARKER = ".obsidian-collectives-target"
MANIFEST = ".obsidian-collectives-manifest.json"
PEOPLE_WRITE = "people_write"  # a line in the marker file, or a config key
ASSET_DIR = ".vault-assets"
INDEX = "Readme.md"
NOTE_EXT = ".md"

DEFAULT_BANNER = (
    "> **Read-only projection.** Source: `{path}` in the vault{commit}. "
    "Edits made here are overwritten on the next sync. Change the note in the vault instead."
)

# Built-in secret patterns. Instances may add more in the config.
DEFAULT_SECRET_PATTERNS = [
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}\b",
    r"\bglpat-[A-Za-z0-9_\-]{20,}\b",
    r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{24,}\b",
    r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b",
    r"(?im)^\s*(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*['\"]?[^\s'\"`<>{}]{8,}",
]

LINK_RE = re.compile(r"(!?)\[\[([^\]\n]+?)\]\]")
MDLINK_RE = re.compile(r"(!?)\[([^\]\n]*)\]\(([^)\s]+)(\s+\"[^\"]*\")?\)")
FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})")


# --------------------------------------------------------------------------- config


@dataclass
class Config:
    source: Path
    target: Path
    include: list[str] = field(default_factory=list)  # empty: every file
    include_frontmatter: dict[str, list[str]] = field(default_factory=dict)
    exclude: list[str] = field(default_factory=list)
    exclude_frontmatter: dict[str, list[str]] = field(default_factory=dict)
    exclude_content: list[str] = field(default_factory=list)  # regexes; a note whose text matches stays out
    secret_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_SECRET_PATTERNS))
    index_names: list[str] = field(default_factory=lambda: ["_moc.md", "_MOC.md", "index.md", "Home.md", "README.md"])
    frontmatter: str = "summary"  # summary | strip | keep
    summary_keys: list[str] = field(default_factory=lambda: ["type", "status", "updated", "tags"])
    banner: str = DEFAULT_BANNER
    # The collective's address as the browser shows it, for example
    # "/apps/collectives/Notes-7". When set, page links are written as router
    # paths under it, which is what the Collectives web app follows. Empty:
    # links stay relative file paths (fine for other Markdown readers).
    collective_url: str = ""
    title: str = ""
    owner: str = ""  # "uid:gid" for written files, empty keeps the current user
    post_command: str = ""
    last_ok: str = ""
    max_delete_fraction: float = 0.5
    # People write pages in this collective by hand. The adopt flags then refuse the target.
    # The same word as a line of its own in the target's marker file has the same effect.
    people_write: bool = False
    # Copy every file as it is, byte for byte, to the same path: no banner, no link rewriting,
    # no generated folder pages. An edit made by hand in the collective then wins over the source.
    # Such a target counts as one where people write, so the adopt flags refuse it.
    plain_pages: bool = False
    # Stop before anything is read when the source holds more than this. 0: no limit.
    max_files: int = 0
    max_bytes: int = 0

    @classmethod
    def load(cls, path: Path) -> "Config":
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
        base = path.parent
        known = set(cls.__dataclass_fields__)
        unknown = set(raw) - known
        if unknown:
            raise SystemExit(f"config: unknown keys {sorted(unknown)}")
        for key in ("source", "target"):
            if key not in raw:
                raise SystemExit(f"config: '{key}' is required")
            raw[key] = (base / os.path.expanduser(raw[key])).resolve()
        extra = raw.pop("secret_patterns", [])
        cfg = cls(**raw)
        cfg.secret_patterns = list(DEFAULT_SECRET_PATTERNS) + list(extra)
        if cfg.owner and not re.fullmatch(r"\d+:\d+", cfg.owner):
            raise SystemExit('config: owner must be "uid:gid", for example "33:33"')
        if cfg.frontmatter not in ("summary", "strip", "keep"):
            raise SystemExit("config: frontmatter must be summary, strip or keep")
        return cfg


# --------------------------------------------------------------------------- globbing


def glob_to_regex(pattern: str) -> re.Pattern:
    """Glob on vault-relative paths: '**' spans folders, '*' stays inside one.
    A pattern with a '/' is anchored at the vault root ('personal-kb/' is the
    top folder only); a pattern without one matches a name at any depth. A
    trailing '/' matches everything below that folder."""
    pat = pattern.strip()
    anchored = "/" in pat
    if pat.endswith("/"):
        pat = pat + "**"
    pat = pat.lstrip("/")
    out, i = [], 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(rf"^{prefix}{body}(?:/.*)?$", re.IGNORECASE)


# --------------------------------------------------------------------------- frontmatter


def split_frontmatter(text: str) -> tuple[dict, str]:
    """Return (fields, body). Reads the flat YAML subset vault notes use:
    'key: value', 'key: [a, b]' and block lists of '- item'."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    end = None
    for n in range(1, len(lines)):
        if lines[n].strip() in ("---", "..."):
            end = n
            break
    if end is None:
        return {}, text
    fields: dict = {}
    key = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_\-]+):\s*(.*)$", line)
        if m and not line.startswith((" ", "\t")):
            key, val = m.group(1), m.group(2).strip()
            if val == "" or val in ("|", ">", "|-", ">-"):
                fields[key] = []
            elif val.startswith("[") and val.endswith("]"):
                fields[key] = [_unquote(v) for v in _split_flow(val[1:-1]) if v.strip()]
            else:
                fields[key] = _unquote(val)
            continue
        m = re.match(r"^\s*-\s+(.*)$", line)
        if m and key is not None:
            if not isinstance(fields.get(key), list):
                fields[key] = [] if fields.get(key) in (None, "") else [fields[key]]
            fields[key].append(_unquote(m.group(1).strip()))
    body = "\n".join(lines[end + 1:])
    return fields, body.lstrip("\n")


def _split_flow(s: str) -> list[str]:
    out, cur, q = [], "", None
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur += ch
        elif ch == ",":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return [x.strip() for x in out]


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def as_list(v) -> list[str]:
    if v is None or v == "":
        return []
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


# --------------------------------------------------------------------------- source scan


def list_source(root: Path) -> list[str]:
    """Relative POSIX paths of every file under root. In a git checkout the
    tracked files only, so ignored and untracked files never leave the vault."""
    if (root / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True
        )
        paths = [p for p in res.stdout.decode("utf-8", "surrogateescape").split("\0") if p]
        return sorted(p for p in paths if (root / p).is_symlink() or (root / p).is_file())
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        # A link to a folder is not walked into; it is listed, so that select() can name it.
        for f in filenames + [d for d in dirnames if Path(dirpath, d).is_symlink()]:
            out.append(Path(dirpath, f).relative_to(root).as_posix())
    return sorted(out)


def source_commit(root: Path) -> str:
    if not (root / ".git").exists():
        return ""
    res = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""


@dataclass
class Note:
    src: str
    fields: dict
    body: str
    dest: str = ""


@dataclass
class Selection:
    notes: dict[str, Note]
    assets: set[str]  # source paths of non-note files (candidates for embeds)
    excluded: dict[str, str]  # source path -> reason
    rules_hit: Counter


def fm_match(fields: dict, wanted: dict[str, list[str]]) -> str | None:
    """First 'key: value' in wanted that the note carries. A value matches on
    its first word, so 'private (until the owner marks it)' counts as private."""
    for key, values in wanted.items():
        want = {v.lower() for v in values}
        for v in as_list(fields.get(key)):
            words = v.strip().lower().split()
            if words and (v.strip().lower() in want or words[0] in want):
                return f"{key}: {v.strip().lower() if v.strip().lower() in want else words[0]}"
    return None


def select(cfg: Config, paths: list[str]) -> Selection:
    # Gitignore order: the last matching pattern wins; '!pattern' takes a path back in.
    rules = [(p, p.startswith("!"), glob_to_regex(p.lstrip("!"))) for p in cfg.exclude]
    includes = [glob_to_regex(p) for p in cfg.include]
    hidden = re.compile(r"(^|/)\.[^/]")  # dot files and folders anywhere (.git, .obsidian, .beads, ...)
    secrets = [re.compile(p) for p in cfg.secret_patterns]
    content_rules = [(p, re.compile(p)) for p in cfg.exclude_content]
    notes, assets, excluded = {}, set(), {}
    hits: Counter = Counter()

    def drop(p: str, reason: str) -> None:
        excluded[p] = reason
        hits[reason] += 1

    for p in paths:
        if hidden.search(p):
            drop(p, "hidden path (.*)")
            continue
        full = cfg.source / p
        mode = full.lstat().st_mode
        if stat.S_ISLNK(mode):
            # Never followed: whoever can write to the source could otherwise publish any file
            # this process can read.
            drop(p, "symbolic link")
            continue
        if not stat.S_ISREG(mode):
            drop(p, "not a regular file")  # a pipe would block the run, a device has no end
            continue
        is_note = p.lower().endswith(NOTE_EXT)
        in_scope = not includes or any(rx.match(p) for rx in includes)
        if not in_scope and not (cfg.include_frontmatter and is_note):
            drop(p, "outside include")
            continue
        # Every file is scanned, binaries included (null bytes do not stop the scan).
        text = full.read_bytes().decode("utf-8", "replace")
        fields, body = split_frontmatter(text) if is_note else ({}, "")
        if not in_scope and not fm_match(fields, cfg.include_frontmatter):
            drop(p, "outside include")
            continue
        rule = None
        for pat, negate, rx in rules:
            if rx.match(p):
                rule = None if negate else pat
        if rule:
            drop(p, f"exclude: {rule}")
            continue
        fm_hit = fm_match(fields, cfg.exclude_frontmatter)
        if fm_hit:
            drop(p, f"frontmatter {fm_hit}")
            continue
        if text and any(rx.search(text) for rx in secrets):
            drop(p, "secret pattern in content")
            continue
        crule = next((pat for pat, rx in content_rules if text and rx.search(text)), None)
        if crule:
            drop(p, f"content: {crule}")
            continue
        if is_note:
            notes[p] = Note(src=p, fields=fields, body=body)
        else:
            assets.add(p)
    return Selection(notes, assets, excluded, hits)


# --------------------------------------------------------------------------- layout


def plan_layout(cfg: Config, notes: dict[str, Note]) -> None:
    """Give every note its destination path in the collective.

    A folder becomes a page (folder/Readme.md); its index note (an MOC) becomes
    that page's text. A note that sits next to a folder of the same name
    becomes that folder's page when the folder has no index note of its own."""
    by_dir: dict[str, list[str]] = defaultdict(list)
    for p in notes:
        by_dir[posixpath.dirname(p)].append(p)
    index_lc = [n.lower() for n in cfg.index_names]
    used_index: dict[str, str] = {}
    for d, files in by_dir.items():
        names = {posixpath.basename(f).lower(): f for f in files}
        for cand in index_lc:
            if cand in names:
                used_index[d] = names[cand]
                break
    dirs_with_notes = set()
    for p in notes:
        d = posixpath.dirname(p)
        while d:
            dirs_with_notes.add(d)
            d = posixpath.dirname(d)
    for p, note in notes.items():
        d, base = posixpath.dirname(p), posixpath.basename(p)
        stem = base[: -len(NOTE_EXT)]
        if used_index.get(d) == p:
            note.dest = posixpath.join(d, INDEX) if d else INDEX
        elif base.lower() == INDEX.lower():
            note.dest = posixpath.join(d, "Readme (note).md")
        elif posixpath.join(d, stem) in dirs_with_notes and posixpath.join(d, stem) not in used_index:
            note.dest = posixpath.join(d, stem, INDEX)
            used_index[posixpath.join(d, stem)] = p
        else:
            note.dest = p


# --------------------------------------------------------------------------- link resolution


class Resolver:
    def __init__(self, notes: dict[str, Note], assets: set[str], asset_ok=None):
        self.notes = notes
        self.assets = assets
        self.asset_ok = asset_ok or (lambda a: True)
        self.by_name: dict[str, list[str]] = defaultdict(list)
        self.by_path: dict[str, str] = {}
        for p, n in notes.items():
            stem = p[: -len(NOTE_EXT)]
            self.by_path[stem.lower()] = p
            self.by_name[posixpath.basename(stem).lower()].append(p)
            for alias in as_list(n.fields.get("aliases")) + as_list(n.fields.get("alias")):
                self.by_name[alias.strip().lower()].append(p)
        self.asset_by_name: dict[str, list[str]] = defaultdict(list)
        self.asset_by_path = {a.lower(): a for a in assets}
        for a in assets:
            self.asset_by_name[posixpath.basename(a).lower()].append(a)

    @staticmethod
    def _nearest(cands: list[str], from_path: str) -> str:
        from_parts = from_path.split("/")[:-1]

        def score(c: str) -> tuple[int, int, str]:
            parts = c.split("/")[:-1]
            common = 0
            for a, b in zip(parts, from_parts):
                if a != b:
                    break
                common += 1
            return (-common, len(parts), c)

        return sorted(set(cands), key=score)[0]

    def note(self, target: str, from_path: str) -> str | None:
        t = target.strip().strip("/")
        found = self._note(t, from_path)
        if found is None and t.lower().endswith(NOTE_EXT):
            found = self._note(t[: -len(NOTE_EXT)], from_path)
        return found

    def _note(self, t: str, from_path: str) -> str | None:
        low = t.lower()
        if "/" in low:
            if low in self.by_path:
                return self.by_path[low]
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), t)).lower()
            if rel in self.by_path:
                return self.by_path[rel]
            ends = [p for s, p in self.by_path.items() if s.endswith("/" + low)]
            return self._nearest(ends, from_path) if ends else None
        cands = self.by_name.get(low)
        return self._nearest(cands, from_path) if cands else None

    def asset(self, target: str, from_path: str) -> str | None:
        found = self._asset(target, from_path)
        return found if found is not None and self.asset_ok(found) else None

    def _asset(self, target: str, from_path: str) -> str | None:
        t = target.strip().strip("/")
        low = t.lower()
        if low in self.asset_by_path:
            return self.asset_by_path[low]
        rel = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), t)).lower()
        if rel in self.asset_by_path:
            return self.asset_by_path[rel]
        cands = self.asset_by_name.get(posixpath.basename(low))
        return self._nearest(cands, from_path) if cands else None


def nfc(path: str) -> str:
    """One Unicode form for every name, so a note from a system that stores names decomposed
    (a macOS checkout) and the same page on the server count as one path."""
    return unicodedata.normalize("NFC", path)


def rel_link(from_dest: str, to_dest: str) -> str:
    from_dest, to_dest = nfc(from_dest), nfc(to_dest)
    rel = posixpath.relpath(to_dest, posixpath.dirname(from_dest) or ".")
    return quote(rel, safe="/#.-_~()")


def page_link(cfg: "Config", from_dest: str, to_dest: str) -> str:
    """Link from one page to another. Collectives resolves a link against the
    browser URL, where a page has no .md and a folder page has no Readme.md,
    so file-relative links only work for other readers."""
    if not cfg.collective_url:
        return rel_link(from_dest, to_dest)
    to_dest = nfc(to_dest)
    if posixpath.basename(to_dest) == INDEX:
        path = posixpath.dirname(to_dest)
    else:
        path = to_dest[: -len(NOTE_EXT)]
    base = cfg.collective_url.rstrip("/")
    return base + ("/" + quote(path, safe="/-_.~()") if path else "")


def slug_heading(h: str) -> str:
    s = re.sub(r"[^\w\- ]", "", h.strip().lower())
    return re.sub(r"\s+", "-", s)


# --------------------------------------------------------------------------- rendering


@dataclass
class RenderStats:
    links: int = 0
    unresolved: int = 0
    embeds: int = 0
    assets_used: set = field(default_factory=set)


def render(cfg: Config, note: Note, resolver: Resolver, commit: str, stats: RenderStats) -> str:
    def wikilink(m: re.Match) -> str:
        bang, inner = m.group(1), m.group(2)
        target, _, label = inner.partition("|")
        target, _, heading = target.partition("#")
        heading = heading.lstrip("^")
        label = label.strip()
        if bang:
            asset = resolver.asset(target, note.src) if "." in posixpath.basename(target) and not target.lower().endswith(NOTE_EXT) else None
            if asset:
                stats.embeds += 1
                stats.assets_used.add(asset)
                alt = label if label and not label.isdigit() else posixpath.basename(asset)
                return f"![{alt}]({rel_link(note.dest, posixpath.join(ASSET_DIR, asset))})"
        dest_note = resolver.note(target, note.src) if target.strip() else note.src
        text = label or (f"{target.strip()} > {heading}" if heading and target.strip() else (heading or target.strip()))
        if dest_note is None:
            asset = resolver.asset(target, note.src)
            if asset:
                stats.assets_used.add(asset)
                stats.links += 1
                return f"[{text}]({rel_link(note.dest, posixpath.join(ASSET_DIR, asset))})"
            stats.unresolved += 1
            return f"*{text}*"
        stats.links += 1
        href = page_link(cfg, note.dest, resolver.notes[dest_note].dest)
        if dest_note == note.src:
            href = ""
        if heading:
            href += "#" + slug_heading(heading)
        prefix = "Embedded: " if bang else ""
        return f"{prefix}[{text}]({href})"

    def mdlink(m: re.Match) -> str:
        bang, label, href, title = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        if re.match(r"^[a-z][a-z0-9+.\-]*:", href, re.I) or href.startswith("#"):
            return m.group(0)
        path, _, frag = href.partition("#")
        from urllib.parse import unquote
        path = unquote(path)
        dest_note = resolver.note(path, note.src) if path.lower().endswith(NOTE_EXT) else None
        if dest_note:
            stats.links += 1
            out = page_link(cfg, note.dest, resolver.notes[dest_note].dest) + (f"#{frag}" if frag else "")
            return f"{bang}[{label}]({out}{title})"
        asset = resolver.asset(path, note.src)
        if asset:
            stats.assets_used.add(asset)
            return f"{bang}[{label}]({rel_link(note.dest, posixpath.join(ASSET_DIR, asset))}{title})"
        return m.group(0)

    out_lines, in_fence = [], None
    for line in note.body.split("\n"):
        fm = FENCE_RE.match(line)
        if fm:
            tok = fm.group(2)
            if in_fence is None:
                in_fence = tok
            elif tok[0] == in_fence[0] and len(tok) >= len(in_fence) and not line.strip()[len(tok):].strip():
                in_fence = None  # a closing fence: same character, at least as long, no info string
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        parts = re.split(r"(`[^`]*`)", line)  # leave inline code alone
        for i in range(0, len(parts), 2):
            parts[i] = LINK_RE.sub(wikilink, MDLINK_RE.sub(mdlink, parts[i]))  # wikilink output is final
        out_lines.append("".join(parts))
    body = "\n".join(out_lines).rstrip() + "\n"

    head = [cfg.banner.format(path=nfc(note.src), commit=f" at commit `{commit}`" if commit else "")]
    if cfg.frontmatter == "summary":
        bits = []
        for key in cfg.summary_keys:
            vals = as_list(note.fields.get(key))
            if vals:
                bits.append(f"{key}: {', '.join(vals)}")
        if bits:
            head.append("")
            head.append("*" + " · ".join(b.replace("*", "\\*") for b in bits) + "*")
    elif cfg.frontmatter == "keep" and note.fields:
        head.append("")
        head.append("```yaml")
        head.extend(f"{k}: {v}" for k, v in note.fields.items())
        head.append("```")
    return "\n".join(head) + "\n\n" + body


def folder_page(cfg: "Config", folder: str, children: list[str]) -> str:
    banner = cfg.banner
    title = posixpath.basename(folder) or "Vault"
    lines = [banner.format(path=(folder + "/") if folder else "/", commit=""), "", f"# {title}", ""]
    for c in sorted(children, key=str.lower):
        name = posixpath.basename(c[:-len(INDEX) - 1]) if c.endswith("/" + INDEX) else posixpath.basename(c)[: -len(NOTE_EXT)]
        lines.append(f"- [{name}]({page_link(cfg, posixpath.join(folder, INDEX), c)})")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- projection


@dataclass
class Projection:
    files: dict[str, bytes]
    selection: Selection
    stats: RenderStats
    commit: str
    plain: bool = False


def project(cfg: Config) -> Projection:
    paths = list_source(cfg.source)
    size = sum((cfg.source / p).lstat().st_size for p in paths) if cfg.max_bytes else 0
    if (cfg.max_files and len(paths) > cfg.max_files) or size > cfg.max_bytes:
        raise SystemExit(
            f"refusing a source of {len(paths)} files{f' and {size} bytes' if size else ''}: "
            f"more than max_files {cfg.max_files} or max_bytes {cfg.max_bytes}"
        )
    sel = select(cfg, paths)
    secrets = [re.compile(p) for p in cfg.secret_patterns]
    asset_data: dict[str, bytes | None] = {}

    def asset_ok(a: str) -> bool:
        """Read a file that is copied as it is once, and scan the bytes that get
        copied: it may have changed or gone since select(). An embedded file that
        fails is never linked, so no page points at a missing asset."""
        if a not in asset_data:
            try:
                data = (cfg.source / a).read_bytes()
            except OSError:
                data, reason = None, "unreadable at copy"
            else:
                reason = "secret pattern in content"
                if not any(rx.search(data.decode("utf-8", "replace")) for rx in secrets):
                    reason = None
            if reason:
                data = None
                sel.excluded[a] = reason
                sel.rules_hit[reason] += 1
            asset_data[a] = data
        return asset_data[a] is not None

    commit = source_commit(cfg.source)
    stats = RenderStats()
    if cfg.plain_pages:
        for p in sorted(set(sel.notes) | sel.assets):
            if not asset_ok(p):
                sel.notes.pop(p, None)
                sel.assets.discard(p)
        return Projection({nfc(p): asset_data[p] for p in sorted(set(sel.notes) | sel.assets)}, sel, stats, commit, plain=True)
    plan_layout(cfg, sel.notes)
    resolver = Resolver(sel.notes, sel.assets, asset_ok)
    files: dict[str, bytes] = {}
    for note in sel.notes.values():
        files[note.dest] = render(cfg, note, resolver, commit, stats).encode()
    for a in sorted(stats.assets_used):
        files[posixpath.join(ASSET_DIR, a)] = asset_data[a]
    # Every folder that holds pages needs a Readme.md to show as a page. Its
    # children are the pages in it and the pages of its direct subfolders.
    children: dict[str, set[str]] = defaultdict(set)
    for dest in list(files):
        if dest.startswith(ASSET_DIR + "/"):
            continue
        d = posixpath.dirname(dest)
        if posixpath.basename(dest) == INDEX:
            if not d:
                continue
            d = posixpath.dirname(d)
        children[d].add(dest)
        while d:  # make sure every ancestor lists the folder below it
            parent = posixpath.dirname(d)
            children[parent].add(posixpath.join(d, INDEX))
            d = parent
    for d, kids in children.items():
        idx = posixpath.join(d, INDEX) if d else INDEX
        if idx not in files:
            text = folder_page(cfg, d, sorted(kids))
            if d == "" and cfg.title:
                text = text.replace("# Vault", f"# {cfg.title}", 1)
            files[idx] = text.encode()
    return Projection({nfc(k): v for k, v in sorted(files.items())}, sel, stats, commit)


# --------------------------------------------------------------------------- sync


@dataclass
class SyncResult:
    written: list[str]
    deleted: list[str]
    unchanged: int
    # Source pages not written, because a file that this tool did not write holds the path.
    kept: list[str] = field(default_factory=list)
    # Pages this tool wrote, edited by hand since, whose source is gone: left in place and no longer ours.
    released: list[str] = field(default_factory=list)
    # Files in the target that this tool did not write and does not touch.
    foreign: int = 0
    # With --adopt-source-paths or --adopt-all: files with no manifest entry that the run overwrites or deletes.
    adopted: list[str] = field(default_factory=list)
    refusal: str = ""  # set when the delete guard stops the run
    # With plain_pages: files with no manifest entry that equal the source and count as ours from this run on.
    taken: list[str] = field(default_factory=list)


def existing_files(target: Path, clashes: set[str] | None = None) -> dict[str, Path]:
    """Every file in the target, keyed by its path in NFC, with the path as the disk has it.
    Two files whose names differ only in Unicode form land in clashes; nobody can tell them apart
    by name, so the caller leaves both alone."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(target):
        rel_dir = Path(dirpath).relative_to(target).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        # Collectives' own hidden folders (.attachments.N, versions) are not ours,
        # except the asset folder this tool writes.
        dirnames[:] = [d for d in dirnames if not d.startswith(".") or (rel_dir == "" and d == ASSET_DIR) or rel_dir.startswith(ASSET_DIR)]
        for f in filenames:
            if rel_dir == "" and f in (MARKER, MANIFEST):
                continue
            key = nfc(posixpath.join(rel_dir, f) if rel_dir else f)
            if key in out and clashes is not None:
                clashes.add(key)
            out.setdefault(key, Path(dirpath, f))
    return out


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Manifest:
    """What this tool wrote into the target: the only files and folders it may change."""
    files: dict[str, str] = field(default_factory=dict)  # path: sha256 of what we wrote
    # Paths a run was about to write when the manifest was saved, with the hash of the new
    # content. A file found on such a path is ours only when it has that content.
    pending: dict[str, str] = field(default_factory=dict)
    dirs: list[str] = field(default_factory=list)  # folders we created


def read_manifest(target: Path) -> Manifest | None:
    """The manifest, or None when the target has none yet."""
    path = target / MANIFEST
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        m = Manifest(raw["files"], raw.get("pending", {}), raw.get("dirs", []))
        for d in (m.files, m.pending):
            if not isinstance(d, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in d.items()):
                raise ValueError("files and pending must map paths to hashes")
        if not isinstance(m.dirs, list) or not all(isinstance(x, str) for x in m.dirs):
            raise ValueError("dirs must be a list of paths")
    except (ValueError, KeyError, TypeError) as e:
        raise SystemExit(
            f"{path}: unreadable manifest ({e}). Repair it or restore it from a backup. Without a manifest "
            "a run treats as its own only files that equal the projection or carry the banner."
        )
    return m


def _write_atomic(dest: Path, data: bytes, uid, gid) -> None:
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        if uid is not None:
            os.chown(tmp, uid, gid)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_manifest(target: Path, m: Manifest, uid, gid) -> None:
    body = json.dumps(
        {"version": 1, "files": dict(sorted(m.files.items())), "pending": dict(sorted(m.pending.items())), "dirs": sorted(m.dirs)},
        indent=0, ensure_ascii=False,
    ) + "\n"
    _write_atomic(target / MANIFEST, body.encode("utf-8"), uid, gid)


def inside(target: Path, rel: str) -> Path:
    """The path of rel under target, or stop: nothing is written or deleted outside the target
    folder, and nothing through a symbolic link."""
    parts = Path(rel).parts
    if not parts or posixpath.isabs(rel) or ".." in parts:
        raise SystemExit(f"refusing to touch {rel!r}: it does not lie inside {target}")
    p = target
    for part in parts:
        p = p / part
        if p.is_symlink():
            raise SystemExit(f"refusing to touch {rel!r}: {p} is a symbolic link")
    return p


def people_write(cfg: Config) -> bool:
    """True when the config or the target's marker file says that people write pages there."""
    if cfg.people_write or cfg.plain_pages:
        return True
    try:
        lines = (cfg.target / MARKER).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(line.strip() == PEOPLE_WRITE for line in lines)


def _blocked(target: Path, rel: str, have: dict[str, Path]) -> bool:
    """True when something we do not know holds the path: a folder where the page would go, a
    file where a folder is needed, or a file the listing shows under another spelling (a file
    system that ignores case or normalises Unicode)."""
    dest = inside(target, rel)
    p = target
    for part in Path(rel).parts[:-1]:
        p = p / part
        if p.exists() and not p.is_dir():
            return True
    if dest.is_dir():
        return True
    return rel not in have and os.path.lexists(dest)


def _banner_prefix(cfg: Config) -> bytes:
    fixed = cfg.banner.split("{", 1)[0].strip()
    return fixed.encode("utf-8") if len(fixed) >= 12 else b""


def _claim(cfg: Config, proj: Projection, have: dict[str, Path], manifest: Manifest | None, adopt: str) -> dict[str, str]:
    """Which files in the target are ours: path to the hash we wrote. A file claimed without a
    manifest entry gets the hash of what it holds now."""
    ours: dict[str, str] = {}
    if cfg.plain_pages:
        # A page carries no banner that warns its reader, so an edit made by hand is kept: a file
        # on a source path is ours only while it holds what we wrote, or what the source holds.
        # Taking over a file that equals the source loses nothing.
        known = manifest or Manifest()
        for rel in have:
            if rel in proj.files:
                h = _sha(have[rel].read_bytes())
                if h in (known.files.get(rel), known.pending.get(rel), _sha(proj.files[rel])):
                    ours[rel] = h
            elif rel in known.files:
                ours[rel] = known.files[rel]  # the caller compares it before it deletes
            elif rel in known.pending and _sha(have[rel].read_bytes()) == known.pending[rel]:
                ours[rel] = known.pending[rel]
    elif manifest is not None:
        ours.update({rel: h for rel, h in manifest.files.items() if rel in have})
        for rel, h in manifest.pending.items():
            # A run stopped before it finished. The file is ours when the old entry says so,
            # or when it holds exactly what that run was writing.
            if rel in have and _sha(have[rel].read_bytes()) == h:
                ours[rel] = h
    else:
        # A target from before the manifest. A file on a source path is ours when it equals
        # the projection or carries our banner; everything else belongs to somebody else.
        prefix = _banner_prefix(cfg)
        for rel in have:
            if rel not in proj.files:
                continue
            data = have[rel].read_bytes()
            if data == proj.files[rel] or (prefix and data.lstrip().startswith(prefix)):
                ours[rel] = _sha(data)
    if adopt:
        for rel in have:
            if rel not in ours and (adopt == "all" or rel in proj.files):
                ours[rel] = _sha(have[rel].read_bytes())
    return ours


def _claim_dirs(target: Path, have: dict[str, Path], ours: dict[str, str], manifest: Manifest | None, adopt: str) -> set[str]:
    recorded = {d for d in (manifest.dirs if manifest else []) if (target / d).is_dir()}
    if adopt != "all":
        # Without a record nobody can tell who made a folder, so none is claimed.
        return recorded
    # Asked for by hand: a folder is ours when it holds files and all of them are ours.
    inside_dir: dict[str, list[str]] = defaultdict(list)
    for rel in have:
        d = posixpath.dirname(rel)
        while d:
            inside_dir[d].append(rel)
            d = posixpath.dirname(d)
    return recorded | {d for d, files in inside_dir.items() if all(f in ours for f in files)}


def sync(cfg: Config, proj: Projection, dry_run: bool, adopt: str = "") -> SyncResult:
    target = cfg.target
    if not (target / MARKER).is_file():
        raise SystemExit(
            f"{target}: no {MARKER} file. Create it once by hand (run with --init) to mark this folder as a projection target."
        )
    if adopt and people_write(cfg):
        raise SystemExit(
            f"{target}: people write pages here ({PEOPLE_WRITE} in the config or the marker file). "
            "The adopt flags would overwrite or delete their pages, so they are refused for this target."
        )
    clashes: set[str] = set()
    have = existing_files(target, clashes)
    manifest = read_manifest(target)
    if manifest is not None:
        manifest.files = {nfc(k): v for k, v in manifest.files.items()}
        manifest.pending = {nfc(k): v for k, v in manifest.pending.items()}
    ours = _claim(cfg, proj, have, manifest, adopt)
    for rel in clashes:
        ours.pop(rel, None)  # two files under one name: neither is touched
    our_dirs = _claim_dirs(target, have, ours, manifest, adopt)

    written, kept, unchanged = [], [], 0
    for rel, data in sorted(proj.files.items()):
        cur = have.get(rel)
        if (cur is not None and rel not in ours) or _blocked(target, rel, have):
            kept.append(rel)  # somebody else's file or folder holds this path
            continue
        if cur is not None and cur.stat().st_size == len(data) and _sha(cur.read_bytes()) == _sha(data):
            unchanged += 1
            continue
        written.append(rel)

    deleted, released = [], []
    for rel in sorted(set(ours) - set(proj.files)):
        if _sha(have[rel].read_bytes()) != ours[rel]:
            released.append(rel)  # edited by hand since we wrote it: not ours to delete
            continue
        deleted.append(rel)
    refusal = ""
    if ours and len(deleted) > cfg.max_delete_fraction * len(ours):
        refusal = (
            f"refusing to delete {len(deleted)} of {len(ours)} files this tool wrote "
            f"(max_delete_fraction {cfg.max_delete_fraction}); check the source"
        )
    for d in our_dirs:
        inside(target, d)
    foreign = len(set(have) - set(ours)) + len(released)
    adopted = sorted(rel for rel in written + deleted if adopt and rel in have and (manifest is None or rel not in manifest.files))
    recorded = set(manifest.files) | set(manifest.pending) if manifest else set()
    taken = sorted(rel for rel in ours if cfg.plain_pages and rel not in recorded and rel not in adopted)
    result = SyncResult(written, deleted, unchanged, kept, released, foreign, adopted, refusal, taken)
    if dry_run:
        return result  # with the refusal in it, so the caller can still show what the run would do
    if refusal:
        raise SystemExit(refusal)

    uid = gid = None
    if cfg.owner:
        uid, gid = (int(x) for x in cfg.owner.split(":"))
    # Every path is checked before the first change, so a refusal leaves the target as it was.
    # A file that exists is addressed as the disk spells it, a new one below the folders as they are spelled.
    spelled = {nfc(p.parent.relative_to(target).as_posix()): p.parent for p in have.values()}

    def dest_of(rel: str) -> Path:
        if rel in have:
            return inside(target, have[rel].relative_to(target).as_posix())
        d, tail = posixpath.dirname(rel), [posixpath.basename(rel)]
        while d and d not in spelled:
            d, last = posixpath.split(d)
            tail.insert(0, last)
        base = spelled[d].relative_to(target).as_posix() if d else ""
        return inside(target, posixpath.join(base, *tail) if base not in ("", ".") else posixpath.join(*tail))

    dests = {rel: dest_of(rel) for rel in written + deleted}
    kept_set = set(kept)
    new_hash = {rel: _sha(data) for rel, data in proj.files.items() if rel not in kept_set}
    # The manifest goes first. It keeps the old entries and names what is about to be written
    # with the hash of the new content, so after a run that stops halfway a later run can tell
    # our half-written state from a page a person put on the same path in the meantime.
    state = Manifest({rel: h for rel, h in ours.items() if rel not in released},
                     {rel: new_hash[rel] for rel in written}, sorted(our_dirs))
    _write_manifest(target, state, uid, gid)
    made: list[str] = []
    for rel in written:
        made += _makedirs(dests[rel].parent, target, uid, gid)
    if made:
        our_dirs |= set(made)
        state.dirs = sorted(our_dirs)
        _write_manifest(target, state, uid, gid)
    for rel in written:
        _write_atomic(dests[rel], proj.files[rel], uid, gid)
    for rel in deleted:
        dests[rel].unlink()
    # Only folders this tool made are removed, and only when they are empty.
    for d in sorted(our_dirs, key=lambda x: x.count("/"), reverse=True):
        p = target / d
        if p.is_dir() and not p.is_symlink() and not any(p.iterdir()):
            p.rmdir()
            our_dirs.discard(d)
    done = {rel: new_hash[rel] for rel in proj.files if rel not in kept_set}
    _write_manifest(target, Manifest(done, {}, sorted(our_dirs)), uid, gid)
    return result


def _makedirs(d: Path, root: Path, uid, gid) -> list[str]:
    """Create the missing folders down to d; return the ones created, relative to root."""
    missing = []
    while not d.exists() and d != root:
        missing.append(d)
        d = d.parent
    for m in reversed(missing):
        m.mkdir(mode=0o755)
        if uid is not None:
            os.chown(m, uid, gid)
    return [m.relative_to(root).as_posix() for m in missing]


# --------------------------------------------------------------------------- report


def report(proj: Projection, show_excluded: bool) -> str:
    sel = proj.selection
    out = []
    top = lambda p: p.split("/", 1)[0] if "/" in p else "(root)"
    kept = Counter(top(p) for p in sel.notes)
    dropped = Counter(top(p) for p in sel.excluded)
    unused = Counter(top(a) for a in sel.assets - proj.stats.assets_used)
    out.append(f"source commit {proj.commit or '-'}")
    out.append(f"{'top folder':<28}{'notes kept':>11}{'excluded':>10}{'other files':>13}")
    for t in sorted(set(kept) | set(dropped) | set(unused)):
        out.append(f"{t:<28}{kept[t]:>11}{dropped[t]:>10}{unused[t]:>13}")
    out.append(f"{'total':<28}{sum(kept.values()):>11}{sum(dropped.values()):>10}{sum(unused.values()):>13}")
    out.append("")
    if proj.plain:
        out.append("plain pages: every file is copied as it is, the other files too.")
        out.append(f"pages from the source: {len(sel.notes)}, other files: {len(sel.assets)}")
    else:
        out.append("'other files' are non-note files nobody embeds; they are not projected.")
        out.append(f"embedded files projected: {len(proj.stats.assets_used)}")
        out.append(f"links rewritten: {proj.stats.links}, unresolved (rendered as italic text): {proj.stats.unresolved}")
        out.append(f"pages in the collective: {sum(1 for f in proj.files if not f.startswith(ASSET_DIR + '/'))}")
    out.append("")
    out.append("exclusion rules hit:")
    for reason, n in sorted(sel.rules_hit.items(), key=lambda kv: (-kv[1], kv[0])):
        out.append(f"  {n:>6}  {reason}")
    if show_excluded:
        out.append("")
        out.append("excluded paths:")
        for p, r in sorted(sel.excluded.items()):
            if r not in ("hidden path (.*)", "outside include"):
                out.append(f"  {p}  [{r}]")
    return "\n".join(out)


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    ap.add_argument("--list-excluded", action="store_true", help="list every excluded path in the report")
    ap.add_argument("--init", action="store_true", help="create the target marker file, then stop")
    ap.add_argument("--adopt-source-paths", action="store_true",
                    help="treat every file now on a path the source produces as written by this tool; "
                         "such a file is overwritten. Run with --dry-run first and read the list")
    ap.add_argument("--adopt-all", action="store_true",
                    help="treat every file now in the target as written by this tool; files without a source are deleted. "
                         "Only for a target no person writes in. Run with --dry-run first and read the list")
    args = ap.parse_args(argv)
    cfg = Config.load(args.config)

    if args.init:
        cfg.target.mkdir(parents=True, exist_ok=True)
        (cfg.target / MARKER).write_text("obsidian-collectives writes pages into this folder. The files it wrote are listed in "
            f"{MANIFEST}; edits to those are {'kept and reported' if cfg.plain_pages else 'overwritten'}. Other files are left alone.\n"
            + (f"{PEOPLE_WRITE}\n" if people_write(cfg) else ""))
        print(f"marked {cfg.target}")
        return 0

    started = time.time()
    proj = project(cfg)
    print(report(proj, args.list_excluded))
    if not cfg.target.exists() and args.dry_run:
        print(f"\ntarget {cfg.target} does not exist yet: every page would be written")
        return 0
    adopt = "all" if args.adopt_all else "source-paths" if args.adopt_source_paths else ""
    res = sync(cfg, proj, args.dry_run, adopt=adopt)
    verb = "would write" if args.dry_run else "wrote"
    print(f"\n{verb} {len(res.written)}, {'would delete' if args.dry_run else 'deleted'} {len(res.deleted)}, unchanged {res.unchanged}")
    print(f"files of others left alone: {res.foreign}")
    if res.taken:
        print(f"already equal to the source, {'would count' if args.dry_run else 'count'} as written by this tool: {len(res.taken)}")
    if args.dry_run:
        for what, rels in (("would write", res.written), ("would delete", res.deleted), ("would take over, equal to the source", res.taken)):
            for rel in rels:
                print(f"{what}: {rel}")
    for rel in res.adopted:
        print(f"adopted, {'would be' if args.dry_run else 'now'} {'deleted' if rel in res.deleted else 'overwritten'}: {rel}")
    why = "it was edited by hand, or somebody else holds the path" if cfg.plain_pages else "a file or folder of somebody else holds the path"
    for rel in res.kept:
        print(f"not written, {why}: {rel}", file=sys.stderr)
    for rel in res.released:
        print(f"not deleted, edited by hand since it was written: {rel}", file=sys.stderr)
    if args.dry_run:
        if res.refusal:
            print(f"a real run would stop: {res.refusal}", file=sys.stderr)
            return 1
        return 0
    if cfg.post_command and (res.written or res.deleted):
        r = subprocess.run(shlex.split(cfg.post_command))
        if r.returncode != 0:
            print(f"post_command failed with {r.returncode}", file=sys.stderr)
            return 1
    if cfg.last_ok:
        Path(cfg.last_ok).write_text(
            json.dumps({"finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "commit": proj.commit,
                        "pages": len(proj.files), "written": len(res.written), "deleted": len(res.deleted),
                        "kept": len(res.kept), "foreign": res.foreign,
                        "seconds": round(time.time() - started, 1)}) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
