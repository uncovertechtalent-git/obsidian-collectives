import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import projector as P  # noqa: E402


def write(root: Path, rel: str, text: str | bytes) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_text(textwrap.dedent(text).lstrip("\n"))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src, self.dst = base / "vault", base / "out"
        self.src.mkdir()
        write(self.src, "topics/_moc.md", """
            ---
            type: moc
            tags: [kb/topics]
            ---
            # Topics
            See [[Alpha]] and [[beta-note|the beta]] and [[Missing Note]].
            """)
        write(self.src, "topics/Alpha.md", """
            ---
            aliases:
              - First Letter
            ---
            Alpha links to [[beta-note#Some Heading]] and embeds ![[pic.png]].
            `[[not a link]]`
            ```
            [[also not a link]]
            ```
            """)
        write(self.src, "topics/beta-note.md", "Back to [[First Letter]]. Out: [[Secret Plan]].\n")
        write(self.src, "topics/pic.png", b"\x89PNG\r\n\x1a\n\0\0")
        write(self.src, "topics/deep/Gamma.md", "Gamma sees [[topics/Alpha]] and [md](../Alpha.md).\n")
        write(self.src, "topics/private-note.md", "---\nvisibility: private (until marked)\n---\nhidden\n")
        write(self.src, "topics/Secret Plan.md", "not a secret by content\n")
        write(self.src, "topics/keys.md", "aws AKIAABCDEFGHIJKLMNOP here\n")
        write(self.src, "topics/names.md", "This note names Jane Doe.\n")
        write(self.src, "elsewhere/Out.md", "out of scope\n")
        write(self.src, "elsewhere/Shared.md", "---\nvisibility: public\n---\nshared\n")
        write(self.src, ".obsidian/app.json", "{}")
        self.cfg_path = base / "c.toml"
        self.cfg_path.write_text(textwrap.dedent(f"""
            source = "{self.src}"
            target = "{self.dst}"
            title = "Test"
            include = ["topics/"]
            include_frontmatter = {{ visibility = ["public"] }}
            exclude = ["**/*Secret*", "!topics/Secret Plan.md", "**/*plan*"]
            exclude_frontmatter = {{ visibility = ["private"] }}
            exclude_content = ["Jane Doe"]
            """))

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self):
        return P.Config.load(self.cfg_path)


class TestGlob(unittest.TestCase):
    def test_anchored_and_floating(self):
        self.assertTrue(P.glob_to_regex("personal-kb/").match("personal-kb/a/b.md"))
        self.assertFalse(P.glob_to_regex("personal-kb/").match("x/personal-kb/a.md"))
        self.assertTrue(P.glob_to_regex("**/*divorce*").match("a/b/x-divorce-y.md"))
        self.assertTrue(P.glob_to_regex("*.key").match("deep/path/id.key"))
        self.assertFalse(P.glob_to_regex("pillars/Personal *").match("pillars/sub/Personal x.md"))


class TestFrontmatter(unittest.TestCase):
    def test_parse(self):
        fields, body = P.split_frontmatter("---\na: 1\nb: [x, 'y z']\nc:\n  - p\n  - q\n---\nbody\n")
        self.assertEqual(fields, {"a": "1", "b": ["x", "y z"], "c": ["p", "q"]})
        self.assertEqual(body, "body\n")

    def test_no_frontmatter(self):
        self.assertEqual(P.split_frontmatter("# x\n"), ({}, "# x\n"))

    def test_first_word_match(self):
        self.assertTrue(P.fm_match({"visibility": "private (later)"}, {"visibility": ["private"]}))
        self.assertIsNone(P.fm_match({"visibility": "privateish"}, {"visibility": ["private"]}))


class TestSelection(Fixture):
    def test_scope_and_exclusions(self):
        proj = P.project(self.cfg())
        notes = set(proj.selection.notes)
        self.assertIn("topics/Alpha.md", notes)
        self.assertIn("elsewhere/Shared.md", notes)  # included by frontmatter
        self.assertNotIn("elsewhere/Out.md", notes)
        self.assertNotIn("topics/private-note.md", notes)
        self.assertNotIn("topics/keys.md", notes)  # secret pattern
        self.assertNotIn("topics/names.md", notes)  # exclude_content
        # '!topics/Secret Plan.md' re-includes it, then '**/*plan*' excludes it again: last match wins
        self.assertNotIn("topics/Secret Plan.md", notes)
        ex = proj.selection.excluded
        self.assertEqual(ex["topics/keys.md"], "secret pattern in content")
        self.assertTrue(ex["topics/private-note.md"].startswith("frontmatter visibility"))

    def test_negation(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(', "**/*plan*"', ""))
        self.assertIn("topics/Secret Plan.md", P.project(self.cfg()).selection.notes)


class TestReviewFixes(Fixture):
    def test_binary_with_null_is_scanned(self):
        write(self.src, "topics/blob.bin", b"\0\0-----BEGIN RSA PRIVATE KEY-----\n")
        sel = P.project(self.cfg()).selection
        self.assertEqual(sel.excluded["topics/blob.bin"], "secret pattern in content")

    def test_asset_rescanned_at_copy(self):
        cfg = self.cfg()
        orig = P.select

        def select_then_change(c, paths):
            sel = orig(c, paths)
            self.assertIn("topics/pic.png", sel.assets)  # clean when selected
            (self.src / "topics/pic.png").write_bytes(b"AKIAABCDEFGHIJKLMNOP")
            return sel

        P.select = select_then_change
        try:
            proj = P.project(cfg)
        finally:
            P.select = orig
        self.assertNotIn(".vault-assets/topics/pic.png", proj.files)
        self.assertEqual(proj.selection.excluded["topics/pic.png"], "secret pattern in content")
        self.assertNotIn(".vault-assets", proj.files["topics/Alpha.md"].decode())  # no link to the missing file

    def test_asset_gone_at_copy(self):
        orig = P.select

        def select_then_delete(c, paths):
            sel = orig(c, paths)
            (self.src / "topics/pic.png").unlink()
            return sel

        P.select = select_then_delete
        try:
            proj = P.project(self.cfg())
        finally:
            P.select = orig
        self.assertEqual(proj.selection.excluded["topics/pic.png"], "unreadable at copy")
        self.assertNotIn(".vault-assets", proj.files["topics/Alpha.md"].decode())

    def test_long_fences(self):
        write(self.src, "topics/fence.md", "````\n```\n[[Alpha]]\n```\n````\n[[Alpha]]\n")
        text = P.project(self.cfg()).files["topics/fence.md"].decode()
        self.assertIn("```\n[[Alpha]]\n```", text)  # inside the 4-backtick block: untouched
        self.assertTrue(text.rstrip().endswith("[Alpha](Alpha.md)"))  # after it: rewritten

    def test_bad_owner_rejected(self):
        self.cfg_path.write_text(self.cfg_path.read_text() + 'owner = "33"\n')
        with self.assertRaises(SystemExit):
            self.cfg()


class TestRender(Fixture):
    def test_layout_and_links(self):
        files = P.project(self.cfg()).files
        self.assertIn("topics/Readme.md", files)  # MOC became the folder page
        self.assertIn("topics/deep/Readme.md", files)  # generated folder page
        self.assertIn("Readme.md", files)
        moc = files["topics/Readme.md"].decode()
        self.assertIn("[Alpha](Alpha.md)", moc)
        self.assertIn("[the beta](beta-note.md)", moc)
        self.assertIn("*Missing Note*", moc)
        self.assertNotIn("---\ntype", moc)
        self.assertIn("*type: moc · tags: kb/topics*", moc)
        alpha = files["topics/Alpha.md"].decode()
        self.assertIn("(beta-note.md#some-heading)", alpha)
        self.assertIn("![pic.png](../.vault-assets/topics/pic.png)", alpha)
        self.assertIn("`[[not a link]]`", alpha)
        self.assertIn("[[also not a link]]", alpha)
        beta = files["topics/beta-note.md"].decode()
        self.assertIn("[First Letter](Alpha.md)", beta)  # alias
        self.assertIn("*Secret Plan*", beta)  # link to an excluded note leaks no target
        gamma = files["topics/deep/Gamma.md"].decode()
        self.assertIn("[topics/Alpha](../Alpha.md)", gamma)
        self.assertIn("[md](../Alpha.md)", gamma)
        self.assertIn(".vault-assets/topics/pic.png", files)
        self.assertTrue(alpha.startswith("> **Read-only projection.**"))

    def test_router_links(self):
        self.cfg_path.write_text(self.cfg_path.read_text() + 'collective_url = "/apps/collectives/Test-3/"\n')
        files = P.project(self.cfg()).files
        alpha = files["topics/Alpha.md"].decode()
        self.assertIn("(/apps/collectives/Test-3/topics/beta-note#some-heading)", alpha)
        self.assertIn("(../.vault-assets/topics/pic.png)", alpha)  # files stay file-relative
        gamma = files["topics/deep/Gamma.md"].decode()
        self.assertIn("[md](/apps/collectives/Test-3/topics/Alpha)", gamma)
        root = files["Readme.md"].decode()
        self.assertIn("[topics](/apps/collectives/Test-3/topics)", root)  # a folder page is its folder path
        deep = files["topics/deep/Readme.md"].decode()  # generated folder page
        self.assertIn("[Gamma](/apps/collectives/Test-3/topics/deep/Gamma)", deep)

    def test_note_beside_folder_becomes_folder_page(self):
        write(self.src, "topics/deep.md", "deep page text\n")
        files = P.project(self.cfg()).files
        self.assertIn("deep page text", files["topics/deep/Readme.md"].decode())
        self.assertNotIn("topics/deep.md", files)


class TestSync(Fixture):
    def run_main(self, *args):
        return P.main([str(self.cfg_path), *args])

    def test_refuses_unmarked_target(self):
        self.dst.mkdir()
        with self.assertRaises(SystemExit):
            self.run_main()

    def test_idempotent_mirror_and_overwrite(self):
        self.run_main("--init")
        self.assertEqual(self.run_main(), 0)
        page = self.dst / "topics/Alpha.md"
        first = page.read_bytes()
        page.write_text("edited in Collectives")
        (self.dst / "topics/.attachments.42").mkdir()
        (self.dst / "topics/.attachments.42/x.png").write_bytes(b"x")
        self.run_main()
        self.assertEqual(page.read_bytes(), first)  # edit overwritten
        self.assertTrue((self.dst / "topics/.attachments.42/x.png").exists())  # not ours, kept
        (self.src / "topics/beta-note.md").unlink()
        self.run_main()
        self.assertFalse((self.dst / "topics/beta-note.md").exists())  # deletion mirrored
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual((res.written, res.deleted), ([], []))

    def test_delete_guard(self):
        self.run_main("--init")
        self.run_main()
        for p in list((self.src / "topics").rglob("*.md")) + [self.src / "elsewhere/Shared.md"]:
            p.unlink()
        with self.assertRaises(SystemExit):
            self.run_main()

    def test_hand_written_pages_survive(self):
        self.run_main("--init")
        self.run_main()
        mine = self.dst / "topics/Written by hand.md"
        mine.write_text("a page a person wrote beside ours")
        folder = self.dst / "Programme"
        (folder / "Week 1").mkdir(parents=True)
        (folder / "Readme.md").write_text("a folder a person made")
        (folder / "Week 1/Readme.md").write_text("a subpage")
        (self.dst / "Empty by hand").mkdir()
        self.run_main()
        (self.src / "topics/deep/Gamma.md").unlink()  # our own folder topics/deep empties
        self.run_main()
        self.assertEqual(mine.read_text(), "a page a person wrote beside ours")
        self.assertEqual((folder / "Readme.md").read_text(), "a folder a person made")
        self.assertEqual((folder / "Week 1/Readme.md").read_text(), "a subpage")
        self.assertTrue((self.dst / "Empty by hand").is_dir())
        self.assertFalse((self.dst / "topics/deep").exists())  # emptied by our deletion, removed
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual((res.written, res.deleted, res.kept, res.foreign), ([], [], [], 3))
        manifest = json.loads((self.dst / P.MANIFEST).read_text())["files"]
        self.assertNotIn("topics/Written by hand.md", manifest)
        self.assertNotIn("Programme/Readme.md", manifest)
        self.assertIn("topics/Alpha.md", manifest)

    def test_hand_written_page_on_a_source_path_is_kept(self):
        self.run_main("--init")
        self.run_main()
        write(self.dst, "topics/Delta.md", "written in the collective first\n")
        write(self.src, "topics/Delta.md", "the vault gets a note of the same name later\n")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual((self.dst / "topics/Delta.md").read_text(), "written in the collective first\n")
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual(res.kept, ["topics/Delta.md"])
        (self.src / "topics/Delta.md").unlink()
        self.run_main()
        self.assertTrue((self.dst / "topics/Delta.md").exists())  # never ours, so never deleted

    def test_edited_page_is_not_deleted_with_its_source(self):
        self.run_main("--init")
        self.run_main()
        page = self.dst / "topics/beta-note.md"
        page.write_text("our page, then edited by hand")
        (self.src / "topics/beta-note.md").unlink()
        self.run_main()
        self.assertEqual(page.read_text(), "our page, then edited by hand")
        self.assertNotIn("topics/beta-note.md", json.loads((self.dst / P.MANIFEST).read_text())["files"])
        self.run_main()
        self.assertTrue(page.exists())

    def test_target_from_before_the_manifest(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).unlink()
        write(self.dst, "topics/Stale or by hand.md", "no way to tell which\n")
        self.run_main()
        self.assertTrue((self.dst / "topics/Stale or by hand.md").exists())
        self.assertTrue((self.dst / P.MANIFEST).is_file())
        self.run_main("--adopt-all")
        self.assertFalse((self.dst / "topics/Stale or by hand.md").exists())

    def test_delete_guard_counts_our_files_only(self):
        self.run_main("--init")
        self.run_main()
        for i in range(40):
            write(self.dst, f"By hand/Page {i}.md", "x\n")
        for p in list((self.src / "topics").rglob("*.md")) + [self.src / "elsewhere/Shared.md"]:
            p.unlink()
        with self.assertRaises(SystemExit):
            self.run_main()
        self.assertEqual(len(list((self.dst / "By hand").iterdir())), 40)

    def test_stopped_run_leaves_no_strangers(self):
        self.run_main("--init")
        self.run_main()
        write(self.src, "topics/New one.md", "one\n")
        write(self.src, "topics/New two.md", "two\n")
        real, calls = P._write_atomic, []

        def failing(dest, data, uid, gid):
            calls.append(dest.name)
            if len(calls) == 3:  # the manifest and one page are written, then the disk fails
                raise OSError("disk full")
            real(dest, data, uid, gid)

        with mock.patch.object(P, "_write_atomic", failing), self.assertRaises(OSError):
            self.run_main()
        self.assertEqual(calls[0], P.MANIFEST)
        self.assertTrue((self.dst / calls[1]).exists() or (self.dst / "topics" / calls[1]).exists())
        self.assertEqual(self.run_main(), 0)
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual((res.written, res.kept, res.foreign), ([], [], 0))
        self.assertTrue((self.dst / "topics/New two.md").exists())

    def fail_at(self, n):
        real, calls = P._write_atomic, []

        def failing(dest, data, uid, gid):
            calls.append(dest.name)
            if len(calls) == n:
                raise OSError("disk full")
            real(dest, data, uid, gid)

        with mock.patch.object(P, "_write_atomic", failing), self.assertRaises(OSError):
            self.run_main()
        return calls

    def test_page_written_by_hand_after_a_stopped_run_is_kept(self):
        self.run_main("--init")
        self.run_main()
        write(self.src, "topics/New one.md", "one\n")
        write(self.src, "topics/New two.md", "two\n")
        calls = self.fail_at(3)  # the manifest, one page, then the disk fails
        missing = "New two.md" if calls[1] == "New one.md" else "New one.md"
        self.assertFalse((self.dst / "topics" / missing).exists())
        write(self.dst, f"topics/{missing}", "a person wrote this while the run was down\n")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual((self.dst / "topics" / missing).read_text(), "a person wrote this while the run was down\n")
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual(res.kept, [f"topics/{missing}"])

    def test_stopped_run_does_not_orphan_a_changed_page(self):
        self.run_main("--init")
        self.run_main()
        old = (self.dst / "topics/beta-note.md").read_bytes()
        write(self.src, "topics/beta-note.md", "changed in the vault\n")
        calls = self.fail_at(2)  # the manifest is written, the page is not
        self.assertEqual(calls, [P.MANIFEST, "beta-note.md"])
        self.assertEqual((self.dst / "topics/beta-note.md").read_bytes(), old)
        self.assertIn("topics/beta-note.md", json.loads((self.dst / P.MANIFEST).read_text())["pending"])
        (self.src / "topics/beta-note.md").unlink()
        self.assertEqual(self.run_main(), 0)
        self.assertFalse((self.dst / "topics/beta-note.md").exists())  # still ours, so deleted with its source

    def test_dry_run_shows_the_list_when_the_guard_would_refuse(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).unlink()
        for i in range(40):
            write(self.dst, f"Old/Page {i}.md", "left by an earlier run\n")
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True, adopt="all")
        self.assertEqual(len(res.adopted), 40)
        self.assertTrue(res.refusal)
        self.assertEqual(self.run_main("--adopt-all", "--dry-run"), 1)
        with self.assertRaises(SystemExit):
            self.run_main("--adopt-all")
        self.assertEqual(len(list((self.dst / "Old").iterdir())), 40)

    def test_old_target_claims_no_folders(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).unlink()
        (self.dst / "topics/Empty by hand").mkdir()
        (self.src / "topics/deep/Gamma.md").unlink()
        self.run_main()
        self.assertTrue((self.dst / "topics/deep/Gamma.md").exists())  # no source path, so not claimed
        self.assertEqual(json.loads((self.dst / P.MANIFEST).read_text())["dirs"], [])
        self.run_main("--adopt-all")
        self.assertFalse((self.dst / "topics/deep").exists())  # asked for by hand: page and its folder go
        self.assertTrue((self.dst / "topics/Empty by hand").is_dir())  # holds no file of ours, so it stays

    def test_banner_quoted_in_a_hand_written_page_does_not_claim_it(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).unlink()
        page = self.dst / "topics/Alpha.md"
        page.write_text("My notes.\n\n> **Read-only projection.** Source: `x` in the vault. I copied this line.\n")
        self.run_main()
        self.assertTrue(page.read_text().startswith("My notes."))

    def test_old_target_keeps_a_hand_written_page_on_a_source_path(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).unlink()
        page = self.dst / "topics/Alpha.md"
        page.write_text("written by hand, no banner")
        self.run_main()
        self.assertEqual(page.read_text(), "written by hand, no banner")
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True, adopt="source-paths")
        self.assertEqual((res.adopted, res.written), (["topics/Alpha.md"], ["topics/Alpha.md"]))
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True, adopt="all")
        self.assertEqual(res.adopted, ["topics/Alpha.md"])
        self.assertEqual(page.read_text(), "written by hand, no banner")
        self.run_main("--adopt-source-paths")
        self.assertIn("Read-only projection", page.read_text())

    def test_hand_made_folder_survives_our_pages_coming_and_going(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / "topics/Projects").mkdir()
        write(self.src, "topics/Projects/X.md", "x\n")
        self.run_main()
        self.assertTrue((self.dst / "topics/Projects/X.md").exists())
        (self.src / "topics/Projects/X.md").unlink()
        self.run_main()
        self.assertFalse((self.dst / "topics/Projects/X.md").exists())
        self.assertTrue((self.dst / "topics/Projects").is_dir())  # a person made it, so it stays, empty or not

    def test_folder_or_file_in_the_way_is_kept(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / "topics/Epsilon.md").mkdir()  # a folder where a page would go
        write(self.dst, "topics/sub", "a file where a folder is needed\n")
        write(self.src, "topics/Epsilon.md", "e\n")
        write(self.src, "topics/sub/Zeta.md", "z\n")
        self.assertEqual(self.run_main(), 0)
        self.assertTrue((self.dst / "topics/Epsilon.md").is_dir())
        self.assertEqual((self.dst / "topics/sub").read_text(), "a file where a folder is needed\n")
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertIn("topics/Epsilon.md", res.kept)
        self.assertIn("topics/sub/Zeta.md", res.kept)

    def test_other_spelling_of_a_source_path_is_kept(self):
        self.run_main("--init")
        self.run_main()
        write(self.dst, "topics/Delta.md", "written by hand\n")
        if not (self.dst / "topics/delta.md").exists():
            self.skipTest("this file system tells Delta.md and delta.md apart")
        write(self.src, "topics/delta.md", "from the vault\n")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual((self.dst / "topics/Delta.md").read_text(), "written by hand\n")

    def test_symbolic_link_inside_the_target_stops_the_run(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / "By hand").mkdir()
        (self.dst / "topics/linked").symlink_to(self.dst / "By hand", target_is_directory=True)
        write(self.src, "topics/linked/Eta.md", "eta\n")
        with self.assertRaises(SystemExit):
            self.run_main()
        self.assertEqual(list((self.dst / "By hand").iterdir()), [])

    def guarded_target_with_a_hand_page(self):
        self.run_main("--init")
        self.run_main()
        write(self.dst, "By hand/Mine.md", "a person wrote this\n")
        on_source_path = self.dst / "topics/Alpha.md"
        on_source_path.write_text("a person rewrote this page")
        (self.dst / P.MANIFEST).unlink()  # the state in which an operator reaches for an adopt flag
        marker = self.dst / P.MARKER
        marker.write_text(marker.read_text() + P.PEOPLE_WRITE + "\n")
        return on_source_path

    def test_adopt_all_refuses_a_target_where_people_write(self):
        page = self.guarded_target_with_a_hand_page()
        for extra in ([], ["--dry-run"]):
            with self.assertRaises(SystemExit) as cm:
                self.run_main("--adopt-all", *extra)
            self.assertIn("people write", str(cm.exception))
        self.assertEqual((self.dst / "By hand/Mine.md").read_text(), "a person wrote this\n")
        self.assertEqual(page.read_text(), "a person rewrote this page")
        self.assertEqual(self.run_main(), 0)  # a run without the flag still works and still spares them
        self.assertEqual((self.dst / "By hand/Mine.md").read_text(), "a person wrote this\n")
        self.assertEqual(page.read_text(), "a person rewrote this page")

    def test_adopt_source_paths_refuses_a_target_where_people_write(self):
        page = self.guarded_target_with_a_hand_page()
        for extra in ([], ["--dry-run"]):
            with self.assertRaises(SystemExit):
                self.run_main("--adopt-source-paths", *extra)
        self.assertEqual(page.read_text(), "a person rewrote this page")

    def test_people_write_in_the_config_guards_too_and_init_marks_it(self):
        self.cfg_path.write_text(self.cfg_path.read_text() + "people_write = true\n")
        self.run_main("--init")
        self.assertIn(P.PEOPLE_WRITE, (self.dst / P.MARKER).read_text().splitlines())
        self.run_main()
        write(self.dst, "By hand/Mine.md", "a person wrote this\n")
        for flag in ("--adopt-all", "--adopt-source-paths"):
            with self.assertRaises(SystemExit):
                self.run_main(flag)
        self.assertTrue((self.dst / "By hand/Mine.md").exists())

    def test_adopt_all_without_the_guard_does_delete(self):
        # The reason for the guard: one hand page among many of ours is below the delete brake.
        self.run_main("--init")
        self.run_main()
        write(self.dst, "By hand/Mine.md", "a person wrote this\n")
        self.run_main("--adopt-all")
        self.assertFalse((self.dst / "By hand/Mine.md").exists())

    def test_one_page_for_a_name_in_two_unicode_forms(self):
        import unicodedata
        nfd, nfc_name = unicodedata.normalize("NFD", "Café.md"), unicodedata.normalize("NFC", "Café.md")
        self.assertNotEqual(nfd, nfc_name)
        write(self.src, f"topics/{nfc_name}", "coffee\n")
        self.run_main("--init")
        self.run_main()
        cafes = [n for n in os.listdir(self.dst / "topics") if n.startswith("Caf")]
        self.assertEqual(cafes, [nfc_name])
        os.rename(self.src / "topics" / nfc_name, self.src / "topics" / "tmp.md")
        os.rename(self.src / "topics" / "tmp.md", self.src / "topics" / nfd)  # as a macOS checkout hands it over
        res = P.sync(self.cfg(), P.project(self.cfg()), dry_run=True)
        self.assertEqual((res.written, res.deleted, res.kept), ([], [], []))
        self.run_main()
        self.assertEqual([n for n in os.listdir(self.dst / "topics") if n.startswith("Caf")], [nfc_name])
        self.assertIn(f"topics/{nfc_name}", json.loads((self.dst / P.MANIFEST).read_text())["files"])

    def test_page_spelled_decomposed_on_disk_is_updated_in_place(self):
        import unicodedata
        nfd, nfc_name = unicodedata.normalize("NFD", "Café.md"), unicodedata.normalize("NFC", "Café.md")
        write(self.src, f"topics/{nfc_name}", "coffee\n")
        self.run_main("--init")
        self.run_main()
        os.rename(self.dst / "topics" / nfc_name, self.dst / "topics" / "tmp.md")
        os.rename(self.dst / "topics" / "tmp.md", self.dst / "topics" / nfd)
        write(self.src, f"topics/{nfc_name}", "tea\n")
        self.run_main()
        cafes = [n for n in os.listdir(self.dst / "topics") if n.startswith("Caf")]
        self.assertEqual(len(cafes), 1)  # no second page beside the first
        self.assertIn("tea", (self.dst / "topics" / cafes[0]).read_text())

    def test_broken_manifest_stops_the_run(self):
        self.run_main("--init")
        self.run_main()
        (self.dst / P.MANIFEST).write_text("{not json")
        with self.assertRaises(SystemExit):
            self.run_main()

    def test_nothing_is_touched_outside_the_target(self):
        self.run_main("--init")
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        with self.assertRaises(SystemExit):
            P.inside(self.dst, "../outside/x.md")
        with self.assertRaises(SystemExit):
            P.inside(self.dst, str(outside / "x.md"))
        (self.dst / "topics").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(SystemExit):
            self.run_main()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(P.inside(self.dst, "a/b.md"), self.dst / "a/b.md")

    def test_last_ok_written(self):
        last = Path(self.tmp.name) / "LAST_OK"
        self.cfg_path.write_text(self.cfg_path.read_text() + f'last_ok = "{last}"\n')
        self.run_main("--init")
        self.run_main()
        self.assertIn('"pages"', last.read_text())

    def test_git_source_lists_tracked_files_only(self):
        subprocess.run(["git", "init", "-q", str(self.src)], check=True)
        subprocess.run(["git", "-C", str(self.src), "add", "topics"], check=True)
        write(self.src, "topics/untracked.md", "x\n")
        self.assertNotIn("topics/untracked.md", P.list_source(self.src))
        self.assertIn("topics/Alpha.md", P.list_source(self.src))


if __name__ == "__main__":
    unittest.main()
