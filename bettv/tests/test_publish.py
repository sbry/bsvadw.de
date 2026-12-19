import ftplib
import tempfile
import unittest
from pathlib import Path

from bettv.publish import FTPSPublisher


class FakeFTP:
    def __init__(self, directories=None, allow_overwrite_rename=True):
        self.directories = set(directories or [])
        self.current = "/"
        self.files = {}
        self.allow_overwrite_rename = allow_overwrite_rename
        self.commands = []

    def cwd(self, path):
        target = path if path.startswith("/") else (self.current.rstrip("/") + "/" + path)
        if target == "/":
            self.current = "/"
            return
        if target not in self.directories:
            raise ftplib.error_perm("550 no such directory")
        self.current = target

    def mkd(self, path):
        target = self.current.rstrip("/") + "/" + path
        self.directories.add(target)
        self.commands.append(("mkd", target))

    def delete(self, name):
        if name not in self.files:
            raise ftplib.error_perm("550 no such file")
        del self.files[name]
        self.commands.append(("delete", name))

    def storbinary(self, cmd, fh):
        name = cmd.split(" ", 1)[1]
        self.files[name] = fh.read()
        self.commands.append(("stor", name))

    def rename(self, src, dst):
        if src not in self.files:
            raise ftplib.error_perm("550 no such file")
        if dst in self.files and not self.allow_overwrite_rename:
            raise ftplib.error_perm("550 target exists")
        if not self.allow_overwrite_rename and dst in self.files:
            raise ftplib.error_perm("550 target exists")
        self.files[dst] = self.files.pop(src)
        self.commands.append(("rename", src, dst))

    def sendcmd(self, cmd):
        self.commands.append(("cmd", cmd))


class PublishTests(unittest.TestCase):
    def test_upload_creates_directory_and_renames_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / "bettv.json"
            local.write_bytes(b'{"ok":true}')
            fake = FakeFTP(directories={"/html"})
            publisher = FTPSPublisher("ftps://user:p%40ss@example.invalid:2121")
            publisher.ftp = fake
            remote = publisher.upload(local, "/html/bettv-data")
            self.assertEqual(remote, "/html/bettv-data/bettv.json")
            self.assertEqual(fake.current, "/html/bettv-data")
            self.assertIn("/html/bettv-data", fake.directories)
            self.assertEqual(fake.files["bettv.json"], b'{"ok":true}')
            self.assertNotIn(".bettv.json.uploading", fake.files)
            self.assertIn(("cmd", "SITE CHMOD 644 bettv.json"), fake.commands)

    def test_upload_replaces_existing_file(self):
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / "bettv.json"
            local.write_bytes(b"new")
            fake = FakeFTP(directories={"/html", "/html/bettv-data"})
            fake.files["bettv.json"] = b"old"
            fake.current = "/html/bettv-data"
            publisher = FTPSPublisher("ftps://user:pass@example.invalid")
            publisher.ftp = fake
            publisher.upload(local, "/html/bettv-data")
            self.assertEqual(fake.files["bettv.json"], b"new")

    def test_upload_falls_back_when_rename_is_unsupported(self):
        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / "bettv.json"
            local.write_bytes(b"new")
            fake = FakeFTP(directories={"/html", "/html/bettv-data"}, allow_overwrite_rename=False)
            fake.files["bettv.json"] = b"old"
            fake.current = "/html/bettv-data"
            publisher = FTPSPublisher("ftps://user:pass@example.invalid")
            publisher.ftp = fake
            publisher.upload(local, "/html/bettv-data")
            self.assertEqual(fake.files["bettv.json"], b"new")
            self.assertNotIn(".bettv.json.uploading", fake.files)


if __name__ == "__main__":
    unittest.main()
