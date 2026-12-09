"""publish.sh against a local bare repository (no network): one commit, the lease that stops two
jobs interleaving, and the refusal to publish a directory without a valid manifest."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET = "ghs_Secr3tTokenValue"


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class PublishTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.t = Path(self._tmp.name)
        self.remote = self.t / "remote.git"
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "HOME": str(self.t)}
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True, env=self.env)

    def data(self, name: str, mark: str) -> Path:
        d = self.t / name
        d.mkdir(exist_ok=True)
        (d / "manifest.json").write_text(json.dumps({"format": 1, "snapshots": [], "mark": mark}))
        return d

    def publish(self, d: Path, expect: Path | None, remote: str | None = None):
        env = {**self.env, "REMOTE_URL": remote or str(self.remote)}
        if expect is not None:
            env["EXPECT_FILE"] = str(expect)
        return subprocess.run(["bash", str(ROOT / "publish.sh"), str(d)], env=env, capture_output=True, text=True)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "--git-dir", str(self.remote), *args], check=True, capture_output=True,
                              text=True, env=self.env).stdout.strip()

    def published(self) -> dict:
        return json.loads(self.git("show", "data:manifest.json"))

    def test_branch_is_always_one_commit(self):
        a, exp = self.data("a", "1"), self.t / "exp_a"
        exp.write_text("")                                      # the job saw no data branch
        r = self.publish(a, exp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.git("rev-list", "--count", "data"), self.published()["mark"]), ("1", "1"))
        self.assertEqual(exp.read_text(), self.git("rev-parse", "data"))
        self.assertFalse((a / ".git").exists())
        for mark in ("2", "3"):
            self.data("a", mark)
            self.assertEqual(self.publish(a, exp).returncode, 0)
        self.assertEqual((self.git("rev-list", "--count", "data"), self.published()["mark"]), ("1", "3"))
        self.assertIn("data branch size:", self.publish(self.data("a", "4"), exp).stdout)

    def test_two_jobs_cannot_interleave(self):
        a, exp_a = self.data("a", "A1"), self.t / "exp_a"
        exp_a.write_text("")
        self.assertEqual(self.publish(a, exp_a).returncode, 0)
        # job B started before A published (it saw no branch) and has its own files
        b, exp_b = self.data("b", "B1"), self.t / "exp_b"
        exp_b.write_text("")
        (b / "only-b.txt").write_text("x")
        r = self.publish(b, exp_b)
        self.assertEqual(r.returncode, 3, r.stderr)             # refused: nothing of A is overwritten
        self.assertEqual(self.published()["mark"], "A1")
        self.assertEqual(json.loads((b / "manifest.json").read_text())["mark"], "A1")    # B adopted what is published
        self.assertFalse((b / "only-b.txt").exists())
        self.assertEqual(exp_b.read_text(), self.git("rev-parse", "data"))
        # from there B can publish, and then A is the stale one
        self.data("b", "B2")
        self.assertEqual(self.publish(b, exp_b).returncode, 0)
        self.data("a", "A2")
        self.assertEqual(self.publish(a, exp_a).returncode, 3)
        self.assertEqual(self.published()["mark"], "B2")

    def test_no_valid_manifest_nothing_published(self):
        a, exp = self.data("a", "1"), self.t / "exp"
        exp.write_text("")
        self.assertEqual(self.publish(a, exp).returncode, 0)
        (a / "manifest.json").write_text('{"format": 1, "snapshots": [')         # cut short
        r = self.publish(a, exp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no valid manifest.json", r.stdout)
        self.assertEqual(self.published()["mark"], "1")
        (a / "manifest.json").write_text('{"format": 2, "snapshots": []}')
        self.assertEqual(self.publish(a, exp).returncode, 1)
        (a / "manifest.json").unlink()
        self.assertEqual(self.publish(a, exp).returncode, 1)

    def test_leftover_temp_files_are_not_published(self):
        a, exp = self.data("a", "1"), self.t / "exp"
        exp.write_text("")
        (a / "items.json.gz.tmp").write_text("half")
        self.assertEqual(self.publish(a, exp).returncode, 0)
        self.assertEqual(self.git("ls-tree", "--name-only", "data"), "manifest.json")

    def test_the_token_never_reaches_the_log(self):
        a = self.data("a", "1")
        r = self.publish(a, None, remote=f"https://x-access-token:{SECRET}@invalid.invalid/o/r.git")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(SECRET, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
