"""Publish encrypted OpenBao Raft snapshots on an existing recovery filesystem."""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BLOCK = 65536
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 512 * 1024 * 1024
KEEP_GENERATIONS = 48
INTERVAL = 30 * 60
RETRY = 60
GENERATION = re.compile(r"openbao-raft-(\d{8}T\d{6}Z)-[a-f0-9]{64}\.snap\.age")
RECOVERY_MARKER = "openbao-raft-snapshot-v1\n"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def open_snapshot(origin, identity, opener):
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment):
        raise ValueError("Invalid OpenBao URL")
    base = origin.rstrip("/") + "/v1/"
    credentials = {
        "role_id": (identity / "role-id").read_text().strip(),
        "secret_id": (identity / "secret-id").read_text().strip(),
    }
    login = Request(base + "auth/openbao-snapshot/login", json.dumps(credentials).encode(),
                    {"Content-Type": "application/json"})
    with opener.open(login, timeout=12) as reply:
        access = json.loads(reply.read(BLOCK))["auth"]["client_token"]
    if not isinstance(access, str) or not access.strip():
        raise ValueError("OpenBao login returned no token")
    return opener.open(Request(base + "sys/storage/raft/snapshot",
                               headers={"X-Vault-Token": access}), timeout=40)


def stream_gzip(source, destination):
    """Validate the complete gzip member while forwarding compressed bytes."""
    verifier = zlib.decompressobj(wbits=31)
    received = expanded = 0
    while block := source.read(BLOCK):
        received += len(block)
        if received > MAX_SNAPSHOT_BYTES or verifier.eof:
            raise ValueError("Invalid snapshot size or trailing data")
        destination.write(block)
        while block:
            expanded += len(verifier.decompress(block, max_length=BLOCK))
            if expanded > MAX_EXPANDED_BYTES:
                raise ValueError("Expanded snapshot exceeds size limit")
            if verifier.eof:
                break
            block = verifier.unconsumed_tail
        if verifier.unused_data:
            raise ValueError("Unexpected trailing data in snapshot")
    if not received or not verifier.eof:
        raise ValueError("Incomplete gzip snapshot")


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def encrypt_snapshot(source, target, recipients):
    with target.open("xb") as result:
        with subprocess.Popen(["age", "--recipients-file", str(recipients)],
                              stdin=subprocess.PIPE, stdout=result) as encrypt:
            try:
                stream_gzip(source, encrypt.stdin)
                encrypt.stdin.close()
                if encrypt.wait(timeout=30) != 0:
                    raise RuntimeError("Snapshot encryption failed")
            except BaseException:
                encrypt.kill()
                raise
        result.flush()
        os.fsync(result.fileno())
    with target.open("rb") as ciphertext:
        return hashlib.file_digest(ciphertext, "sha256").hexdigest()


def publish(root, origin, identity, recipients, opener, now=None):
    if (root / ".openbao-snapshot-root").read_text() != RECOVERY_MARKER:
        raise ValueError("Recovery filesystem marker is missing or invalid")
    with (root / ".snapshot.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        generation = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        pointer = root / "current"
        if pointer.exists() or pointer.is_symlink():
            previous = GENERATION.fullmatch(os.readlink(pointer))
            if not previous or generation <= previous.group(1):
                raise ValueError("Invalid current pointer or snapshot generation did not advance")
        with tempfile.TemporaryDirectory(dir=root, prefix=".snapshot-") as temp:
            staging = Path(temp)
            encrypted = staging / "snapshot.age"
            with open_snapshot(origin, identity, opener) as source:
                digest = encrypt_snapshot(source, encrypted, recipients)
            name = f"openbao-raft-{generation}-{digest}.snap.age"
            os.link(encrypted, root / name)
            sync_directory(root)
            (staging / "current").symlink_to(name)
            (staging / "current").replace(pointer)
            sync_directory(root)
        generations = sorted((path for path in root.iterdir() if GENERATION.fullmatch(path.name)
                              and path.is_file() and not path.is_symlink()), reverse=True)
        for expired in generations[KEEP_GENERATIONS:]:
            expired.unlink()
        sync_directory(root)
        return generation


def next_capture(current, offset):
    return (int((current - offset) // INTERVAL) + 1) * INTERVAL + offset


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    root = Path("/recovery")
    identity = Path("/run/openbao-snapshot/identity")
    recipients = Path("/run/openbao-snapshot/recipients.txt")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    origin = os.environ["OPENBAO_SNAPSHOT_URL"]
    offset = int(os.environ["OPENBAO_SNAPSHOT_OFFSET_SECONDS"])
    if not 0 <= offset < INTERVAL:
        raise ValueError("Snapshot offset must be inside the capture interval")

    def capture():
        try:
            generation = publish(root, origin, identity, recipients, opener)
        except (OSError, ValueError, KeyError, RuntimeError, http.client.HTTPException,
                subprocess.SubprocessError, zlib.error) as error:
            print(f"OpenBao snapshot failed ({type(error).__name__})", flush=True)
            return False
        print(f"OpenBao encrypted snapshot published {generation}", flush=True)
        return True

    if args.once:
        raise SystemExit(0 if capture() else 1)
    while True:
        time.sleep(max(0, next_capture(time.time(), offset) - time.time()))
        while not capture():
            time.sleep(RETRY)


if __name__ == "__main__":
    main()
