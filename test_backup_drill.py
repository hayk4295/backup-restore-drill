import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from backup_drill import BackupError, create, restore, safe_relative, verify

APP = Path(__file__).resolve().parent / "backup_drill.py"


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "files").mkdir()
        (self.source / "files" / "hello.txt").write_bytes(b"hello")
        (self.source / "untouched.txt").write_bytes(b"not selected")
        (self.source / "empty").touch()
        self.zip = self.base / "archive.zip"
        self.dest = self.base / "restored"

    def cli(self, *args):
        return subprocess.run([sys.executable, str(APP), *map(str, args)],
                              text=True, capture_output=True, timeout=10)

    def test_cli_round_trip_for_selected_files(self):
        for args in (("create", "--source", self.source, "--archive", self.zip,
                      "files/hello.txt", "empty"), ("verify", self.zip),
                     ("restore", self.zip, self.dest)):
            result = self.cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["files"], 2)
        self.assertEqual((self.dest / "files" / "hello.txt").read_bytes(), b"hello")
        self.assertEqual((self.dest / "empty").read_bytes(), b"")
        self.assertFalse((self.dest / "untouched.txt").exists())

    def test_cannot_overwrite_archive_or_destination(self):
        create(self.source, self.zip, ["empty"])
        original = self.zip.read_bytes()
        with self.assertRaises(FileExistsError):
            create(self.source, self.zip, ["files/hello.txt"])
        self.assertEqual(self.zip.read_bytes(), original)
        self.dest.mkdir()
        (self.dest / "keep").write_text("keep")
        with self.assertRaises(FileExistsError):
            restore(self.zip, self.dest)
        self.assertEqual((self.dest / "keep").read_text(), "keep")

    def test_tamper_rejected_and_no_partial_restore(self):
        create(self.source, self.zip, ["empty", "files/hello.txt"])
        with ZipFile(self.zip) as z:
            members = {name: z.read(name) for name in z.namelist()}
        members["files/files/hello.txt"] = b"HELLO"  # Same size; different digest.
        with ZipFile(self.zip, "w") as z:
            for name, body in members.items():
                z.writestr(name, body)
        with self.assertRaisesRegex(BackupError, "SHA-256"):
            verify(self.zip)
        with self.assertRaisesRegex(BackupError, "SHA-256"):
            restore(self.zip, self.dest)
        self.assertFalse(self.dest.exists())

    def test_traversal_in_manifest_is_rejected(self):
        with ZipFile(self.zip, "w") as z:
            z.writestr("files/harmless.txt", b"x")
            z.writestr("backup-manifest.json", json.dumps({
                "format": 1, "files": [{"path":"../../outside.txt","size":1,"sha256":"0"*64}]
            }))
        with self.assertRaisesRegex(BackupError, "Unsafe"):
            restore(self.zip, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertFalse((self.base / "outside.txt").exists())

    def test_cannot_follow_symlink(self):
        symlink = self.source / "link"
        try:
            symlink.symlink_to(self.source / "files" / "hello.txt")
        except OSError as exc:
            self.skipTest(f"Cannot create symlinks: {exc}")
        with self.assertRaisesRegex(BackupError, "Symbolic links"):
            create(self.source, self.zip, ["link"])
        self.assertFalse(self.zip.exists())

    def test_rejects_cross_platform_unsafe_paths(self):
        for name in ("", "/abs", "../out", "foo//bar", "Z:drive", "name.", "CON.txt"):
            with self.subTest(name=name), self.assertRaises(BackupError):
                safe_relative(name)
        self.assertEqual(safe_relative("folder/a.txt").as_posix(), "folder/a.txt")

    def test_case_insensitive_names_are_rejected(self):
        with self.assertRaisesRegex(BackupError, "Conflicting path"):
            create(self.source, self.zip, ["empty", "EMPTY"])
        self.assertFalse(self.zip.exists())

    def test_undeclared_member_is_rejected(self):
        create(self.source, self.zip, ["empty"])
        with ZipFile(self.zip, "a") as z:
            z.writestr("files/another", b"unexpected")
        with self.assertRaisesRegex(BackupError, "does not match"):
            verify(self.zip)
