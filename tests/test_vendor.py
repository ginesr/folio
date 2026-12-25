import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(
    shutil.which("bash") and shutil.which("rsync"), "needs Bash and rsync"
)
class VendorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name) / "my project"
        self.app.mkdir()
        self.dest = self.app / "folio"

    def vendor(self, *args):
        return subprocess.run(
            [ROOT / "scripts/vendor.sh", *args],
            cwd=self.app,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_copy_and_refresh_from_another_directory(self):
        result = self.vendor("folio/")
        self.assertEqual(result.returncode, 0, result.stderr)
        revision = self.dest / "FOLIO_REVISION"
        self.assertTrue(revision.read_text().strip())
        self.assertTrue((self.dest / "py.typed").is_file())
        self.assertFalse((self.dest / "__pycache__").exists())

        obsolete = self.dest / "obsolete.py"
        obsolete.touch()
        (self.dest / "catalog.py").write_text("broken copy")
        queries = self.app / "queries"
        queries.mkdir()
        (queries / "test.yml").write_text("answer: {sql: 'SELECT 42'}")
        result = self.vendor(self.dest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(obsolete.exists())
        result = subprocess.run(
            [sys.executable, "-m", "folio", "validate", "--list"],
            cwd=self.app,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "test.answer")

    def test_refuses_unmanaged_directories_and_symlinks(self):
        self.dest.mkdir()
        existing = self.dest / ".keep"
        existing.write_text("original")
        self.assertNotEqual(self.vendor(self.dest).returncode, 0)
        self.assertEqual(existing.read_text(), "original")

        other = self.app / "other"
        other.mkdir()
        (other / "folio").symlink_to(self.dest, target_is_directory=True)
        (self.dest / "FOLIO_REVISION").touch()
        self.assertNotEqual(self.vendor("other/folio").returncode, 0)
        self.assertEqual(existing.read_text(), "original")
