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
3. Renders each note as a page and writes only what changed, atomically. Deletes pages it wrote whose source is gone, and removes folders it made once they are empty. Files it did not write are left alone.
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

## Plain pages

With `plain_pages = true` the source holds the pages exactly as the collective shows them, and every file is copied as it is, byte for byte, to the same path. There is no banner, no link rewriting, and no generated folder page. This fits a git repository that several people or agents push pages to, in a collective where people write pages of their own.

- Files that are not Markdown are copied too, to the path they have in the source. Hidden paths, symbolic links, and files with a secret in them stay out, and `include`, `exclude`, and the frontmatter rules work as usual.
- A file that is already in the collective and equals the source counts as written by the tool from then on. So pages that were uploaded earlier come under the source without being written again: put the same files into the source first. A file that differs is left alone and named on stderr.
- A page that someone edits in the collective is left alone as well, because no banner told them that it would be overwritten. The run names it on every pass (`it was edited by hand, or somebody else holds the path`) and `last_ok` counts it under `kept`. The adopt flags refuse such a target, as with `people_write`. To bring a page back in step, put the edited text into the source, or delete the page in the collective and let the next run write it again.
- Give each folder its `Readme.md` in the source, and the top folder too if the tool should write the landing page. Collectives creates an empty `Readme.md` in a folder that has none, and that file then belongs to somebody else. A file named `README.md` is not the folder's page: it shows as a page called README.
- Links must be written the way the Collectives web app follows them: `/apps/collectives/<name>-<id>/<folder>/<page title>`.
- Git on a machine that converts line ends changes the bytes. A `.gitattributes` with the line `* -text` in the source prevents that.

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
- The tool keeps a manifest, `.obsidian-collectives-manifest.json` in the target folder: the path and hash of every file it wrote, and the folders it made. Only those are overwritten, deleted, or removed. See [Pages written by hand](#pages-written-by-hand) for the rules and their limits.
- A run that would delete more than `max_delete_fraction` of the files the tool wrote stops (default 0.5), so an empty or broken checkout does not empty the collective.
- Only regular files are read from the source. A symbolic link is never followed, in a git checkout or outside one. The run often has more rights than the people who write the source, and a link could otherwise publish any file it can read.
- `max_files` and `max_bytes` stop a run whose source is larger than that. Set both when somebody else can push to the source. They act after the fetch, so the disk needs its own guard: a limit on pushes at the git server, or a quota.
- Every path is checked to lie inside the target folder before the first change; a path that leaves it, or one that passes through a symbolic link, stops the run.
- Hidden folders that Collectives writes itself (`.attachments.<id>`) are left in place.
- `--dry-run --list-excluded` prints counts per top folder, every exclusion rule hit, and every excluded path inside the scope, and writes nothing. It also names every file the run would write, delete, or take over. Run it and read it before the first real run.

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

### More than one collective

Each collective has its own env file, config, and checkout. `obsidian-collectives-sync` takes the env file as its argument (an absolute path; without one it reads `/etc/obsidian-collectives/sync.env`), and the template units take its name:

```bash
# The units need the scripts of the same release: an older sync script ignores the argument and syncs the first collective.
install -m 755 projector.py graph_to_notes.py /usr/local/lib/obsidian-collectives/
install -m 755 examples/sync.sh /usr/local/sbin/obsidian-collectives-sync
install -m 755 examples/rescan.sh /usr/local/sbin/obsidian-collectives-rescan
# /etc/obsidian-collectives/handbook.env and handbook.toml: see below. Both must be readable for www-data.
state=/var/lib/obsidian-collectives-handbook
install -d -m 755 "$state"
GIT_SSH_COMMAND="ssh -i /etc/obsidian-collectives/handbook.deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=/etc/obsidian-collectives/known_hosts" \
  git clone git@git.example.org:team/handbook.git "$state/source"
chown -R www-data:www-data "$state"
python3 /usr/local/lib/obsidian-collectives/projector.py /etc/obsidian-collectives/handbook.toml --init
(cd / && runuser -u www-data -- python3 /usr/local/lib/obsidian-collectives/projector.py /etc/obsidian-collectives/handbook.toml --dry-run --list-excluded)   # git refuses a checkout of another user
install -m 644 examples/systemd/obsidian-collectives@.* /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now obsidian-collectives@handbook.timer
```

The template timer runs every 5 minutes. Two instances must not share a target, a checkout, or a `last_ok`.

The template service does not run the sync as root. It runs as `www-data`, the owner of the collective's files, in a sandbox that sees no home folder and can write only to its own state folder and to what a drop-in opens for it. Nextcloud's file scan needs more rights, so it is a second step: the sync leaves a note that a scan is due, and `obsidian-collectives-rescan` runs as root after it, reads nothing that came from the source, and takes the note away when the scan went through. A scan that fails is tried again after the next sync that succeeds. Point a freshness alert at `SCAN_OK`: it is written only when the sync and the scan both went through, while `last_ok` knows nothing of the scan.

```bash
# /etc/obsidian-collectives/handbook.env (root:root 644, no secret in it)
CONFIG=/etc/obsidian-collectives/handbook.toml
LIBDIR=/usr/local/lib/obsidian-collectives
CHECKOUT=/var/lib/obsidian-collectives-handbook/source
SSH_CONFIG=/etc/obsidian-collectives/handbook.ssh_config
SCAN_DUE=/var/lib/obsidian-collectives-handbook/scan-due
SCAN_OK=/var/lib/obsidian-collectives/handbook.ok
SCAN_COMMAND="cd /srv/nextcloud && docker compose exec -T -u www-data app php occ files:scan-app-data collectives/7 </dev/null"
```

```toml
# in handbook.toml
source = "/var/lib/obsidian-collectives-handbook/source"
post_command = "touch /var/lib/obsidian-collectives-handbook/scan-due"
last_ok = "/var/lib/obsidian-collectives-handbook/LAST_OK"
```

```ini
# /etc/systemd/system/obsidian-collectives@handbook.service.d/local.conf
[Service]
TemporaryFileSystem=/srv/nextcloud:ro
BindPaths=/srv/nextcloud/data/appdata_abc123/collectives/7
LoadCredential=deploy_key:/etc/obsidian-collectives/handbook.deploy_key
```

`TemporaryFileSystem=` hides the rest of the Nextcloud folder from the sync, which could otherwise read it as `www-data`. It is not needed when Nextcloud lies under `/home` or `/root`, which the unit hides anyway.

The key stays readable for root only; systemd hands the service a copy. In `handbook.ssh_config` name it as `IdentityFile ${CREDENTIALS_DIRECTORY}/deploy_key`, with `IdentitiesOnly yes`, `BatchMode yes`, and a `UserKnownHostsFile` that holds the server's host key.

## Pages written by hand

People can write pages in a collective that this tool also writes to. The tool changes a file only when its manifest says the tool wrote it. The rules:

- A file with no manifest entry is not overwritten and not deleted. This holds for pages and for attachments.
- A folder is removed only when the manifest lists it as made by the tool and it is empty. A folder a person made stays, also when it is empty and also when the tool's pages in it come and go.
- When the vault produces a page on a path that something else holds, the run leaves that path alone and says so on stderr (`not written, a file or folder of somebody else holds the path`). This covers a hand-written page of the same name, the same name in another spelling on a file system that ignores case, a folder where the page would go, and a file where a folder is needed. `last_ok` counts these as `kept`.
- A page the tool wrote is overwritten on the next run when someone edits it; the banner on each page says so. (With `plain_pages` it is kept and reported, see [Plain pages](#plain-pages).) When its source note is gone and the page was edited by hand since, it is left in place and dropped from the manifest.
- A run that stops halfway leaves a manifest that names what it was about to write, with the hash of the new content. The next run takes a file on such a path as its own only when the old manifest entry or that hash says so.
- A symbolic link on a path the tool would write or delete stops the run before any change.
- Names are compared in one Unicode form (NFC), and new pages are written in it. A note that a macOS checkout hands over with decomposed letters and the page on the server are one page. Two files in the target whose names differ only in Unicode form are both left alone.
- A broken manifest stops the run. Repair it or restore it from a backup.

### A target from before the manifest

A target with the marker and no manifest was written by an older version, or lost its manifest. The first run then treats a file as its own only when it sits on a path the source produces and either equals the projection or begins with the fixed start of the configured banner. It claims no folder. Every other file is left alone and counted under `files of others left alone`. Two things follow, and each has a flag for one run by hand:

- Pages of earlier runs whose source is gone stay, and so do folders that hold them. In a collective where no person has written, `--adopt-all` treats every file now in the target as written by the tool, so those pages are deleted. It also treats a folder as made by the tool when the folder holds files and all of them are the tool's, also a folder a person made.
- Pages of earlier runs that carry another banner than today's config are kept and not updated. `--adopt-source-paths` treats every file on a path the source produces as written by the tool, so they are overwritten. A hand-written page on such a path is overwritten too.

**Neither flag works on a collective where people write.** Both would destroy hand-written pages: `--adopt-all` deletes them, and the delete guard does not help, because a few hand pages among many of the tool's stay below it; `--adopt-source-paths` overwrites one that sits on a source path. So mark such a target: set `people_write = true` in the config, or put the word `people_write` on a line of its own in the target's `.obsidian-collectives-target` file (`--init` writes it when the config has the key). With either mark both flags stop before they read anything, also in a dry run. The mark in the marker file holds whichever config a run uses.

Run either flag with `--dry-run` first. The report lists every file the flag would overwrite or delete (`adopted, would be overwritten`, `adopted, would be deleted`); read that list before the real run. When the delete guard would stop the real run, the dry run still prints the list, says so, and ends with status 1. Neither flag belongs in a timer.

### Known limits

- When `post_command` fails, the run ends with an error, and the next run has nothing to write and does not repeat the command. Nextcloud then sees the new pages after the next change, or after the command is run by hand. The template service with `SCAN_DUE` repeats it. Only a run that is killed between the last write and the command leaves no note.
- Collectives turns a page into a folder when someone adds a subpage under it (`Page.md` becomes `Page/Readme.md`). When that happens to a page the tool wrote, the next run writes `Page.md` again beside the folder, and the moved copy stays as a hand-written page. The same holds when someone renames or moves such a page. So keep hand-written pages under top pages of their own.
- The check and the write are two steps. A person who creates a page on a path in the moment between them loses it to the run.
- A folder that an older version made and that a later run empties stays, because nothing records who made it. `--adopt-all` clears such a folder as long as it still holds a page.
- A person who deletes a folder the tool made and makes a folder of the same name gets a folder the manifest still lists as the tool's. It is removed when it is empty after a run.
- A note renamed in the vault only by upper and lower case, on a file system that ignores case: the first run reports the new path as held and deletes the old page, the next run writes the new one.
- A run that is killed can leave a `.tmp-` file, or a folder it had just made and not yet recorded. Both then count as files of others and stay.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
