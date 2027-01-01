import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import projector as P  # noqa: E402

PAGES = {
    "Readme.md": b"# Handbook\n\n[Terms](/apps/collectives/Handbook-9/Terms)\n",
    "Guide to Acme/Readme.md": b"no line end at the end",
    "Guide to Acme/01 Tour [draft].md": b"- [up](../Terms/Alpha%20%28AL%29.md)\n- [[wiki]]\n- ![p](.attachments.77/a.png)\n\n\n",
    "Terms/Readme.md": b"# Terms\n",
    "Terms/Alpha (AL).md": b"---\ntype: term\n---\n# Alpha\n",
    "Terms/Beta.md": b"# Beta\r\n\r\nDOS line ends\r\n",
    "Terms/plan.png": b"\x89PNG\0\0",
}


def put(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.name not in (P.MARKER, P.MANIFEST)}


def git(where: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.src, self.dst = self.base / "src", self.base / "dst"
        put(self.src, PAGES)
        self.cfg_path = self.base / "c.toml"
        self.cfg_path.write_text(f'source = "{self.src}"\ntarget = "{self.dst}"\nplain_pages = true\n'
                                 f'last_ok = "{self.base}/LAST_OK"\n')
        self.run_main("--init")

    def run_main(self, *flags: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = P.main([str(self.cfg_path), *flags])
        return code, out.getvalue(), err.getvalue()

    def owned(self) -> set[str]:
        return set(json.loads((self.dst / P.MANIFEST).read_text())["files"])


class Plain(Base):
    def test_files_arrive_byte_for_byte(self):
        self.run_main()
        self.assertEqual(tree(self.dst), PAGES)
        _, out, _ = self.run_main()
        self.assertIn("wrote 0, deleted 0", out)

    def test_no_folder_page_is_made_up(self):
        (self.src / "Terms/Readme.md").unlink()
        self.run_main()
        self.assertFalse((self.dst / "Terms/Readme.md").exists())

    def test_pages_already_there_are_taken_over_without_a_write(self):
        put(self.dst, PAGES)
        before = {p: p.stat().st_mtime_ns for p in self.dst.rglob("*.md")}
        _, out, _ = self.run_main("--dry-run")
        self.assertIn("would take over, equal to the source: Terms/Beta.md", out)
        self.assertFalse((self.dst / P.MANIFEST).exists())
        _, out, _ = self.run_main()
        self.assertIn("wrote 0, deleted 0", out)
        self.assertEqual({p: p.stat().st_mtime_ns for p in before}, before)
        self.assertEqual(self.owned(), set(PAGES))
        put(self.src, {"Terms/Beta.md": b"new\n"})
        self.run_main()
        self.assertEqual((self.dst / "Terms/Beta.md").read_bytes(), b"new\n")

    def test_page_that_differs_is_left_alone_until_it_equals_the_source(self):
        put(self.dst, {"Terms/Beta.md": b"by hand\n", "Mine.md": b"mine\n"})
        _, out, err = self.run_main("--dry-run")
        self.assertIn("would write: Terms/Alpha (AL).md", out)
        self.assertNotIn("would write: Terms/Beta.md", out)
        self.assertIn("Terms/Beta.md", err)
        self.run_main()
        self.assertEqual((self.dst / "Terms/Beta.md").read_bytes(), b"by hand\n")
        self.assertNotIn("Terms/Beta.md", self.owned())
        self.assertEqual(json.loads((self.base / "LAST_OK").read_text())["kept"], 1)
        put(self.src, {"Terms/Beta.md": b"by hand\n"})
        self.run_main()
        self.assertIn("Terms/Beta.md", self.owned())
        self.assertEqual((self.dst / "Mine.md").read_bytes(), b"mine\n")

    def test_edit_by_hand_on_our_page_survives_a_new_version_and_a_removal(self):
        self.run_main()
        put(self.dst, {"Terms/Beta.md": b"edited\n", "Terms/Alpha (AL).md": b"edited too\n"})
        put(self.src, {"Terms/Beta.md": b"version two\n"})
        (self.src / "Terms/Alpha (AL).md").unlink()
        _, _, err = self.run_main()
        self.assertIn("edited by hand", err)
        self.assertEqual((self.dst / "Terms/Beta.md").read_bytes(), b"edited\n")
        self.assertEqual((self.dst / "Terms/Alpha (AL).md").read_bytes(), b"edited too\n")
        self.run_main()
        self.assertEqual((self.dst / "Terms/Beta.md").read_bytes(), b"edited\n")
        self.assertEqual((self.dst / "Terms/Alpha (AL).md").read_bytes(), b"edited too\n")

    def test_page_gone_from_the_source_is_deleted(self):
        put(self.dst, {"Mine.md": b"mine\n"})
        self.run_main()
        (self.src / "Terms/Beta.md").unlink()
        self.run_main()
        self.assertEqual(tree(self.dst), {**{k: v for k, v in PAGES.items() if k != "Terms/Beta.md"}, "Mine.md": b"mine\n"})

    def test_stopped_run_is_finished_by_the_next(self):
        self.run_main()
        put(self.src, {"Terms/Beta.md": b"two\n", "Terms/Readme.md": b"two\n"})
        real, calls = P._write_atomic, []

        def stop(dest, data, uid, gid):
            calls.append(dest.name)
            if calls.count("Readme.md") + calls.count("Beta.md") == 2:
                raise KeyboardInterrupt
            real(dest, data, uid, gid)

        with unittest.mock.patch.object(P, "_write_atomic", stop), self.assertRaises(KeyboardInterrupt):
            self.run_main()
        _, _, err = self.run_main()
        self.assertEqual(err, "")
        self.assertEqual(tree(self.dst), tree(self.src))

    def test_hidden_files_and_secrets_stay_out(self):
        put(self.src, {".gitattributes": b"* -text\n", "Terms/.x/y.md": b"y", "Terms/key.md": b"password: correcthorsebattery\n"})
        self.run_main()
        self.assertEqual(tree(self.dst), PAGES)

    def test_adopt_flags_are_refused_without_people_write_in_the_config(self):
        for flag in ("--adopt-source-paths", "--adopt-all"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                self.run_main(flag)
        marker = (self.dst / P.MARKER).read_text()
        self.assertIn(P.PEOPLE_WRITE, marker.splitlines())
        self.assertIn("kept and reported", marker)

    def test_source_above_a_limit_is_refused_before_a_write(self):
        for line in ("max_files = 6", "max_bytes = 50"):
            with self.subTest(line=line):
                text = self.cfg_path.read_text()
                self.cfg_path.write_text(text + line + "\n")
                with self.assertRaises(SystemExit):
                    self.run_main()
                self.cfg_path.write_text(text)
        self.assertEqual(tree(self.dst), {})
        self.cfg_path.write_text(self.cfg_path.read_text() + "max_files = 7\nmax_bytes = 5000\n")
        self.run_main()
        self.assertEqual(tree(self.dst), PAGES)

    def test_a_pipe_in_the_source_does_not_block_the_run(self):
        os.mkfifo(self.src / "Terms/pipe.md")
        _, out, _ = self.run_main("--dry-run", "--list-excluded")
        self.assertIn("Terms/pipe.md  [not a regular file]", out)


class SymbolicLinks(Base):
    """A link in the source must not publish a file from outside it, in either mode."""

    def test_link_is_not_followed(self):
        put(self.base, {"outside.md": b"not for the collective\n", "outside.png": b"nor this\n"})
        (self.src / "Terms/leak.md").symlink_to(self.base / "outside.md")
        (self.src / "Terms/leak.png").symlink_to(self.base / "outside.png")
        (self.src / "Terms/inner.md").symlink_to("Beta.md")
        (self.src / "leak folder").symlink_to(self.base)
        (self.src / "broken.md").symlink_to("nowhere.md")
        put(self.src, {"Terms/Gamma.md": b"![[leak.png]] [[leak]]\n"})
        for checkout, plain in ((False, "true"), (True, "true"), (True, "false")):
            if checkout and not (self.src / ".git").exists():
                git(self.src, "init", "-q")
                git(self.src, "add", "-A")
            with self.subTest(checkout=checkout, plain=plain):
                text = self.cfg_path.read_text().replace("plain_pages = true", f"plain_pages = {plain}")
                self.cfg_path.write_text(text)
                _, out, _ = self.run_main("--dry-run", "--list-excluded")
                for name in ("Terms/leak.md", "leak folder", "broken.md"):
                    self.assertIn(f"{name}  [symbolic link]", out)
                self.run_main()
                got = tree(self.dst)
                self.assertFalse([p for p in got if "leak" in p or "inner" in p])
                self.assertFalse([p for p, d in got.items() if b"not for the collective" in d or b"nor this" in d])


class Instances(unittest.TestCase):
    """examples/sync.sh with one env file per collective."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def instance(self, name: str) -> Path:
        origin, checkout, target = (self.base / name / d for d in ("origin", "checkout", "target"))
        put(origin, {"Readme.md": name.encode()})
        git(origin, "init", "-q", "-b", "main")
        git(origin, "add", "-A")
        git(origin, "commit", "-qm", "one")
        git(self.base, "clone", "-q", str(origin), str(checkout))
        cfg = self.base / f"{name}.toml"
        cfg.write_text(f'source = "{checkout}"\ntarget = "{target}"\nplain_pages = true\nlast_ok = "{self.base}/{name}.ok"\n')
        with contextlib.redirect_stdout(io.StringIO()):
            P.main([str(cfg), "--init"])
        env = self.base / f"{name}.env"
        env.write_text(f"CONFIG='{cfg}'\nLIBDIR='{ROOT}'\nCHECKOUT='{checkout}'\nDEPLOY_KEY=/nonexistent\n")
        return env

    def sync(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(ROOT / "examples/sync.sh"), *args], capture_output=True, text=True, cwd=self.base,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})

    def test_each_env_file_writes_its_own_target(self):
        one, two = self.instance("one"), self.instance("two")
        self.assertEqual(self.sync(str(one)).returncode, 0)
        self.assertEqual(tree(self.base / "one/target"), {"Readme.md": b"one"})
        self.assertEqual(tree(self.base / "two/target"), {})
        self.assertFalse((self.base / "two.ok").exists())
        put(self.base / "two/origin", {"New page.md": b"new\n"})
        git(self.base / "two/origin", "add", "-A")
        git(self.base / "two/origin", "commit", "-qm", "two")
        self.assertEqual(self.sync(str(two)).returncode, 0)
        self.assertEqual(tree(self.base / "two/target"), {"Readme.md": b"two", "New page.md": b"new\n"})
        self.assertEqual(tree(self.base / "one/target"), {"Readme.md": b"one"})

    def test_wrong_argument_stops(self):
        self.instance("one")
        for arg in ("one.env", str(self.base / "missing.env")):
            with self.subTest(arg=arg):
                res = self.sync(arg)
                self.assertEqual(res.returncode, 2)
                self.assertIn(arg, res.stderr)

    @unittest.skipIf(Path("/etc/obsidian-collectives/sync.env").exists(), "this machine has a real env file")
    def test_without_an_argument_the_first_file_is_read(self):
        res = self.sync()
        self.assertEqual(res.returncode, 2)
        self.assertIn("/etc/obsidian-collectives/sync.env", res.stderr)

    def test_scan_runs_when_due_and_is_tried_again_after_a_failure(self):
        due, ran, ok, mark = (self.base / n for n in ("due", "ran", "ok", "mark"))
        env = self.base / "scan.env"
        env.write_text(f"SCAN_DUE='{due}'\nSCAN_OK='{mark}'\nSCAN_COMMAND=\"echo x >>'{ran}'; test -e '{ok}'\"\n")

        def rescan() -> int:
            return subprocess.run(["sh", str(ROOT / "examples/rescan.sh"), str(env)], capture_output=True).returncode

        self.assertEqual(rescan(), 0)
        self.assertFalse(ran.exists())
        self.assertTrue(mark.exists())
        mark.unlink()
        due.touch()
        self.assertNotEqual(rescan(), 0)
        self.assertTrue(due.exists())
        self.assertFalse(mark.exists())
        ok.touch()
        self.assertEqual(rescan(), 0)
        self.assertFalse(due.exists())
        self.assertTrue(mark.exists())
        self.assertEqual(ran.read_text(), "x\nx\n")


if __name__ == "__main__":
    unittest.main()
