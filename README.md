# obsidian-collectives

Project an Obsidian vault into a [Nextcloud Collectives](https://apps.nextcloud.com/apps/collectives) collective, one way. The vault stays the source for the pages this tool writes, and a timer keeps them in step: edits made to those pages in the collective are overwritten on the next run, and a page whose note is gone is deleted. The tool touches only files it wrote itself, so people can write their own pages in the same collective.

Python 3.11+, standard library only. Tested against Collectives 4.8 on Nextcloud 35.

Two tools:

- `projector.py`: an Obsidian vault (or any folder of Markdown notes with `[[wikilinks]]`) to a collective.
- `graph_to_notes.py`: a link graph in JSON (nodes and links, as a site crawler writes them) to a folder of notes, which `projector.py` then projects. Use it to keep a site's map, or a published knowledge graph, readable inside Nextcloud.

## How it works

Collectives keeps each collective as Markdown files in `<datadirectory>/appdata_<instanceid>/collectives/<folder id>/` and builds its page tree from Nextcloud's file cache. Database rows per page only hold optional metadata (emoji, order, tags). So the projector writes the files straight into that folder, then runs `occ files:scan-app-data collectives/<folder id>` (the `post_command`) so the file cache sees them. It needs no API account and no membership in the collective.

Each run:

1. Lists the vault's files (`git ls-files` in a git checkout, so untracked and ignored files never leave the vault).
2. Selects notes: scope (`include`, `include_frontmatter`), then exclusions (`exclude` globs, `exclude_frontmatter`, `exclude_content` regexes, built-in secret patterns). Dot files and folders are always out.
3. Renders each note as a page and writes only what changed, atomically. Deletes pages it wrote whose source is gone, and removes folders that this emptied. Files it did not write are left alone.
4. Runs `post_command` when something changed, then writes `last_ok` (JSON: time, commit, counts) for a freshness alert.

## Mapping

| Vault | Collective |
|---|---|
| Folder | Page `folder/Readme.md` (the Collectives form of a page with subpages) |
| Index note in a folder (`index_names`, for example an MOC) | That folder page's text |
| Folder without an index note | Generated page listing its children |
| `X.md` beside a folder `X/` that has no index note | The folder's page |
| `[[note]]`, `[[note\|label]]`, `[[note#heading]]`, aliases, `[label](other.md)` | Relative Markdown link to the target page. A bare name resolves to the nearest candidate by path, as Obsidian does. |
| Link to a note that is not projected | The label in italics, with no link, so an excluded note's path never shows |
| `![[image.png]]` and other file embeds | Copied to `.vault-assets/` (a hidden folder, so it is not listed as a page) and linked |
| `![[note]]` | An "Embedded:" link to the note |
| Frontmatter | `summary` (default): one italic line with `summary_keys`; or `strip`, or `keep` |
| Every page | A banner: read-only projection, source path and commit, edits are overwritten |

Links inside code spans and fenced code blocks are left alone.

Set `collective_url` to the collective's address as the browser shows it (for example `/apps/collectives/Notes-7`). The Collectives web app resolves a link against the browser URL, where a page has no `.md` and a folder page has no `Readme.md`, so with `collective_url` set every page link is written as a router path: `<collective_url>/<folder>/<page title>`. Without it, links stay relative file paths, which other Markdown readers follow but Collectives does not. Links to embedded files stay relative file paths either way.

## Link graphs

`graph_to_notes.py graph.json notes/` reads

```json
{"generated": "...",
 "nodes": [{"id": "https://host/a/b/", "title": "...", "kind": "...", "site": "...", "desc": "...", "date": "...", "tags": []}],
 "links": [{"source": "https://host/a/", "target": "https://host/a/b/", "kind": "body"}]}
```

Only `id` and `title` are required, and only the fields above are carried over; anything else in a node is dropped. Each node becomes a note under `<host>/<url path>`. A node with other nodes below its URL becomes that folder's `index.md` (set `index_names = ["index.md"]` in the projector config); any other node is a note named after its title (`:` becomes ` - `, other characters a file name cannot hold become `-`, a title clash in one folder gets the URL slug added). A note holds the description, a link to the live URL, and sections "Part of" (`tree` links), "Links" (`body` links) and "Linked from" (incoming links). `nav` links are left out unless `--links body,tree,nav`. The output folder is replaced on every run; the tool refuses a non-empty folder it did not make, and `--min-nodes` refuses a graph that came back too small.

`--style readable` writes each note as a page that reads from the top: a table of key facts (kind, address, date, tags), the description as the lead, a section "Where it sits" that names the page it is part of and the six most linked pages it links to, and "Linked from" in one line with a count. A page with more than six links in one direction ends with "All links", the complete lists as one paragraph each, so no link of the graph is left out. `nav` links are never shown in this style. The default style, `list`, is unchanged. One thing changes in both styles: a host name that holds `/`, `\`, `|`, or square brackets (an IPv6 address), or that is only dots, gets a safe folder name. Ordinary hosts, also with a port, keep theirs.

`--summaries DIR` (with `--style readable`) adds a section "What the page says" to every note that has a file `DIR/<note path>.md`, where the note path is the one this tool gives the note, for example `example.org/docs/Alpha.md`. The file's text is used as written, without the white space around it. The tool fetches nothing and runs no model: a summary is text that you wrote or checked. A summary longer than 20,000 characters is left out. In this style the table of key facts is escaped, so that a tag, a kind, or an address from the graph cannot add a link there or break the table.

`examples/sync.sh` with `GRAPH_URL` set fetches the graph, converts it and projects it in one run. `NOTES_STYLE=readable` and `SUMMARIES=<folder>` in `sync.env` pass the two options on.

## Safety rails

- The target folder must hold a `.obsidian-collectives-target` marker (made by `--init`). Without it the run stops, so a wrong path cannot be wiped.
- The tool keeps a manifest, `.obsidian-collectives-manifest.json` in the target folder: the path and hash of every file it wrote. Only those files are ever overwritten or deleted. It is written before the pages, so a run that stops halfway leaves no page of its own unlisted. See [Pages written by hand](#pages-written-by-hand).
- A run that would delete more than `max_delete_fraction` of the files the tool wrote stops (default 0.5), so an empty or broken checkout does not empty the collective.
- Every path is checked to lie inside the target folder before the first change; a path that leaves it, or a symbolic link, stops the run.
- Hidden folders that Collectives writes itself (`.attachments.<id>`) are left in place.
- `--dry-run --list-excluded` prints counts per top folder, every exclusion rule hit, and every excluded path inside the scope, and writes nothing. Run it and read it before the first real run.

## Install

```bash
install -d -m 755 /usr/local/lib/obsidian-collectives /etc/obsidian-collectives /var/lib/obsidian-collectives
install -m 755 projector.py graph_to_notes.py /usr/local/lib/obsidian-collectives/
install -m 755 examples/sync.sh /usr/local/sbin/obsidian-collectives-sync
install -m 600 examples/config.example.toml /etc/obsidian-collectives/config.toml   # then edit
# /etc/obsidian-collectives/sync.env: CONFIG, LIBDIR, CHECKOUT, and GRAPH_URL or SSH_CONFIG/DEPLOY_KEY (see examples/sync.sh)
# For a vault: clone it into CHECKOUT with a read-only deploy key. For a graph: nothing, the first run creates CHECKOUT.
occ collectives:create "Vault" --owner=<user>   # then find its folder id
python3 /usr/local/lib/obsidian-collectives/projector.py /etc/obsidian-collectives/config.toml --dry-run --list-excluded
python3 /usr/local/lib/obsidian-collectives/projector.py /etc/obsidian-collectives/config.toml --init
install -m 644 examples/systemd/obsidian-collectives.* /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now obsidian-collectives.timer
```

The folder of a collective is named by a number that `collectives:create` does not print: list `appdata_<instanceid>/collectives/` before and after and take the new number (the instance id is `occ config:system:get instanceid`). Check that the folder holds the collective's landing page (`Readme.md`) before you `--init` it; the first projection replaces that page.

## Pages written by hand

People can write pages in a collective that this tool also writes to. The rules:

- A file that is not in the manifest is never overwritten, moved, or deleted. This holds for pages, for folders (also empty ones), and for attachments.
- When the vault later produces a page on a path that a hand-written page already holds, the hand-written page stays and the run says so on stderr (`not written, a file of somebody else holds the path`). `last_ok` counts these as `kept`.
- A page the tool wrote is still overwritten on the next run when someone edits it; the banner on each page says so. When its source note is gone and the page was edited by hand since, it is left in place and dropped from the manifest.
- A target from before the manifest (marker, no manifest): the first run treats as its own only the files the source produces now, and leaves every other file alone. Old pages of earlier runs then stay. When no person has written in that collective, run once with `--adopt-all`: it treats every file now in the target as written by the tool. Run it with `--dry-run` first and read the delete count.
- A broken manifest stops the run.

Known limits. Collectives turns a page into a folder when someone adds a subpage under it (`Page.md` becomes `Page/Readme.md`). When that happens to a page the tool wrote, the next run writes `Page.md` again beside the folder, and the moved copy stays as a hand-written page. The same holds when someone renames or moves such a page. So keep hand-written pages under top pages of their own.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
