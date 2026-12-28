import gzip
import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import snapshot


class Opener:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def open(self, request, timeout):
        self.calls.append(request)
        if request.get_method() == "POST":
            return io.BytesIO(b'{"auth":{"client_token":"test-token"}}')
        return io.BytesIO(self.data)


class StreamTest(unittest.TestCase):
    def test_large_expanded_gzip_is_forwarded_unchanged(self):
        payload = gzip.compress(b"A" * (snapshot.BLOCK * 4))
        output = io.BytesIO()
        snapshot.stream_gzip(io.BytesIO(payload), output)
        self.assertEqual(output.getvalue(), payload)

    def test_truncated_gzip_and_trailing_bytes_fail(self):
        payload = gzip.compress(b"state")
        for data in (b"", payload[:-1], payload + b"unexpected", payload + payload):
            with self.subTest(data=data), self.assertRaises(ValueError):
                snapshot.stream_gzip(io.BytesIO(data), io.BytesIO())

    def test_expanded_limit(self):
        payload = gzip.compress(b"state" * 128)
        with patch.object(snapshot, "MAX_EXPANDED_BYTES", 100), self.assertRaises(ValueError):
            snapshot.stream_gzip(io.BytesIO(payload), io.BytesIO())

    def test_host_offsets(self):
        self.assertEqual(snapshot.next_capture(1, 0), 1800)
        self.assertEqual(snapshot.next_capture(1, 900), 900)
        self.assertEqual(snapshot.next_capture(901, 900), 2700)


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "age CLI required")
class PublicationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.identity = self.root / "identity"
        self.identity.mkdir()
        (self.identity / "role-id").write_text("test-role")
        (self.identity / "secret-id").write_text("test-secret")
        self.private = self.root / "private"
        self.recipients = self.root / "recipients"
        subprocess.run(["age-keygen", "-o", str(self.private)], check=True, capture_output=True)
        self.recipients.write_bytes(subprocess.check_output(["age-keygen", "-y", str(self.private)]))
        (self.root / ".openbao-snapshot-root").write_text(snapshot.RECOVERY_MARKER)
        self.payload = gzip.compress(b"real encryption of fixture state")

    def publish(self, day, payload=None):
        opener = Opener(self.payload if payload is None else payload)
        stamp = datetime(2026, 11, day, tzinfo=timezone.utc)
        result = snapshot.publish(self.root, "https://fixture.example", self.identity, self.recipients, opener, stamp)
        login, export = opener.calls
        self.assertTrue(login.full_url.endswith("/auth/openbao-snapshot/login"))
        self.assertIn("secret_id", json.loads(login.data))
        self.assertTrue(export.full_url.endswith("/sys/storage/raft/snapshot"))
        self.assertEqual(export.get_header("X-vault-token"), "test-token")
        return result

    def test_encrypts_atomically_and_keeps_previous_on_failure(self):
        self.assertEqual(self.publish(1), "20261101T000000Z")
        pointer = self.root / "current"
        copy = pointer.resolve(strict=True)
        digest = hashlib.sha256(copy.read_bytes()).hexdigest()
        self.assertIn(digest, copy.name)
        clear = subprocess.check_output(["age", "-d", "-i", str(self.private), str(copy)])
        self.assertEqual(clear, self.payload)
        with self.assertRaises(ValueError):
            self.publish(2, self.payload[:-1])
        self.assertEqual(pointer.resolve(strict=True), copy)
        self.assertEqual(len(list(self.root.glob("*.snap.age"))), 1)
        with self.assertRaises(ValueError):
            self.publish(1)

    def test_retains_only_managed_generations(self):
        other = self.root / "manual.snap.age"
        other.touch()
        with patch.object(snapshot, "KEEP_GENERATIONS", 2):
            for day in (1, 2, 3):
                self.publish(day)
        self.assertEqual(len([path for path in self.root.iterdir() if snapshot.GENERATION.fullmatch(path.name)]), 2)
        self.assertTrue(other.exists())

    def test_refuses_wrong_filesystem_marker(self):
        (self.root / ".openbao-snapshot-root").unlink()
        with self.assertRaises(FileNotFoundError):
            self.publish(1)
        self.assertFalse((self.root / "current").exists())


if __name__ == "__main__":
    unittest.main()
