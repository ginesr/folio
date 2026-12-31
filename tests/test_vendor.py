import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@unittest.skipUnless(
    shutil.which("bash") and shutil.which("rsync"), "needs Bash and rsync"
)
class VendorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.app = self.tmp / "my project"
        self.app.mkdir()
        self.dest = self.app / "folio"

    def vendor(self, *args, script: Path | None = None):
        return subprocess.run(
            [script or (ROOT / "scripts/vendor.sh"), *args],
            cwd=self.app,
            capture_output=True,
            text=True,
            check=False,
        )

    def _make_git_repo(self) -> Path:
        repo = self.tmp / "folio repo"
        shutil.copytree(
            ROOT / "src/folio",
            repo / "src/folio",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        (repo / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/vendor.sh", repo / "scripts/vendor.sh")
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial")
        return repo

    def test_copy_check_local_edit_guard_and_force_refresh(self):
        if not shutil.which("git"):
            self.skipTest("needs git")
        repo = self._make_git_repo()
        script = repo / "scripts/vendor.sh"
        head = _git(repo, "rev-parse", "HEAD")

        # Initial vendor succeeds cleanly and passes --check.
        result = self.vendor("folio/", script=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        revision = self.dest / "FOLIO_REVISION"
        self.assertEqual(revision.read_text().strip(), head)
        self.assertTrue((self.dest / "py.typed").is_file())
        self.assertFalse((self.dest / "__pycache__").exists())

        checked = self.vendor("--check", self.dest, script=script)
        self.assertEqual(checked.returncode, 0, checked.stderr)

        # Local edits in the vendored copy are detected by --check and protected by default.
        obsolete = self.dest / "obsolete.py"
        obsolete.touch()
        (self.dest / "catalog.py").write_text("broken copy", encoding="utf-8")

        drifted = self.vendor("--check", self.dest, script=script)
        self.assertEqual(drifted.returncode, 1)
        self.assertIn("differs", drifted.stderr)

        blocked = self.vendor(self.dest, script=script)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("local edits", blocked.stderr)
        self.assertTrue(obsolete.exists())
        self.assertEqual((self.dest / "catalog.py").read_text(), "broken copy")

        # --force overwrites local edits and removes obsolete files.
        forced = self.vendor("--force", self.dest, script=script)
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertFalse(obsolete.exists())
        self.assertEqual(self.vendor("--check", self.dest, script=script).returncode, 0)

        # Vendored package validates catalogs via python -m folio.
        queries = self.app / "queries"
        queries.mkdir()
        (queries / "test.yml").write_text("answer: {sql: 'SELECT 42'}")
        run_cli = subprocess.run(
            [sys.executable, "-m", "folio", "validate", "--list"],
            cwd=self.app,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run_cli.returncode, 0, run_cli.stderr)
        self.assertEqual(run_cli.stdout.strip(), "test.answer")

    def test_dirty_upstream_refused_unless_allow_dirty_and_stale_check(self):
        if not shutil.which("git"):
            self.skipTest("needs git")
        repo = self._make_git_repo()
        script = repo / "scripts/vendor.sh"

        self.assertEqual(self.vendor(self.dest, script=script).returncode, 0)

        # Uncommitted changes in src/folio are refused by default.
        marker_file = repo / "src/folio/errors.py"
        marker_file.write_text(
            marker_file.read_text(encoding="utf-8") + "\n# local edit\n",
            encoding="utf-8",
        )
        refused = self.vendor(self.dest, script=script)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("uncommitted changes", refused.stderr)

        # --allow-dirty stamps -dirty and lets --check --allow-dirty pass.
        allowed = self.vendor("--allow-dirty", self.dest, script=script)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(
            (self.dest / "FOLIO_REVISION").read_text().strip().endswith("-dirty")
        )
        self.assertEqual(
            self.vendor(
                "--check", "--allow-dirty", self.dest, script=script
            ).returncode,
            0,
        )

        # Committing upstream makes the old vendored copy stale for --check,
        # and a normal refresh brings it up to date cleanly.
        _git(repo, "add", "src/folio/errors.py")
        _git(repo, "commit", "-m", "update errors")
        new_head = _git(repo, "rev-parse", "HEAD")

        stale = self.vendor("--check", self.dest, script=script)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("revision mismatch", stale.stderr)

        refreshed = self.vendor(self.dest, script=script)
        self.assertEqual(refreshed.returncode, 0, refreshed.stderr)
        self.assertEqual((self.dest / "FOLIO_REVISION").read_text().strip(), new_head)
        self.assertEqual(self.vendor("--check", self.dest, script=script).returncode, 0)

    def test_refuses_unmanaged_directories_symlinks_and_bad_flags(self):
        self.dest.mkdir()
        existing = self.dest / ".keep"
        existing.write_text("original")
        self.assertNotEqual(self.vendor("--allow-dirty", self.dest).returncode, 0)
        self.assertEqual(existing.read_text(), "original")

        other = self.app / "other"
        other.mkdir()
        (other / "folio").symlink_to(self.dest, target_is_directory=True)
        (self.dest / "FOLIO_REVISION").touch()
        self.assertNotEqual(self.vendor("--allow-dirty", "other/folio").returncode, 0)
        self.assertEqual(existing.read_text(), "original")

        self.assertEqual(self.vendor("--check", "--force", self.dest).returncode, 2)
        self.assertEqual(self.vendor("--unknown", self.dest).returncode, 2)
