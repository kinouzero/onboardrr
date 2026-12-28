import hashlib
import io
import json
import os
import stat
import tarfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from onboardrr import zerobyte as zb
from onboardrr.__main__ import main
from onboardrr.inventory import PROFILE, Inventory
from onboardrr.zerobyte_restore import MAX_BYTES, restore

DEVICE = {"name": "lab", "profile": PROFILE, "ssh_user": "operator", "host": "lab.local", "ssh_port": 22}
SOURCE = "/docker-hub/zerobyte-sources/lab"
EXPORT_TIME = 1700000000
PLATFORM = ".onboardrr/platform/"
PRIVATE = b"private baseline fixture"
LEGACY = "authentik-logical-replica"
PG18 = LEGACY + "-pg18"


def critical_tar(*, stamp=EXPORT_TIME, members=(), index=None, files=None):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tar:
        def add(name, data):
            item = tarfile.TarInfo(name)
            item.mode = 0o777
            if data is None:
                item.type = tarfile.DIRTYPE
            elif isinstance(data, tuple):
                item.type, item.linkname = data
            else:
                item.size = len(data)
            tar.addfile(item, io.BytesIO(data) if item.size else None)
        if stamp is not None:
            add(".onboardrr/exported-at", f"{stamp}\n".encode())
        add("periphery-keys", None)
        add("periphery-keys/private", PRIVATE)
        for name, value in members:
            add(name, value)
        if index is not None:
            add(PLATFORM, None)
            add(PLATFORM + "roles.json", index if isinstance(index, bytes) else json.dumps(index).encode())
            for name, value in files.items():
                add(PLATFORM + name, value)
    return raw.getvalue()


class OfflineRestoreTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.home / "critical.tar"
        self.parent = self.home / "isolated"
        self.parent.mkdir(mode=0o700)
        self.enterContext(patch.object(zb, "configuration", side_effect=AssertionError("Offline restore contacted OpenBao")))
        self.catalog = zb.recovery_catalog(DEVICE)
        self.enterContext(patch.object(zb, "recovery_catalog", return_value=self.catalog))

    def local(self, payload):
        self.source.write_bytes(payload)
        self.source.chmod(0o600)
        return restore(DEVICE, archive=self.source, destination=self.parent, apply=True)

    def rejected(self, payload):
        with self.assertRaises(ValueError) as raised:
            self.local(payload)
        self.assertNotIn(PRIVATE.decode(), str(raised.exception))
        self.assertEqual(list(self.parent.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), payload)

    def test_isolated_restore_preserves_shared_pg18_assets_and_keeps_keys_private(self):
        from onboardrr.platform_topologies import topology_payload

        files, index = {}, {}
        for role in (LEGACY, PG18):
            payload = topology_payload(DEVICE, "authentik", role)
            source = {f"compose.{p['name']}.yml": p["compose"].encode() for p in payload["projects"]}
            source.update({name: data.encode() for name, data in payload["assets"].items()})
            files.update(source)
            index[role] = list(source)
        payload = critical_tar(index=index, files=files, members=(("komodo-keys", None), ("openbao-config", None)))
        report = self.local(payload)
        target = Path(report["destination"])
        self.assertEqual(report["status"], "restored")
        self.assertEqual(report["archive_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(report["platform_files_verified"], len(files))
        self.assertEqual(set(report["verified_roles"]), set(index))
        self.assertIn("PostgreSQL 18", report["verify_separately"][PG18])
        self.assertEqual(report["role_files"][LEGACY], [PLATFORM + n for n in sorted(index[LEGACY])])
        self.assertNotIn(PRIVATE.decode(), json.dumps(report))
        self.assertEqual((target / "periphery-keys/private").read_bytes(), PRIVATE)
        for name, data in files.items():
            self.assertEqual((target / PLATFORM / name).read_bytes(), data)
        for path in [target, *target.rglob("*")]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
        self.assertFalse((target / "critical.tar").exists())
        self.assertNotEqual(self.local(payload)["destination"], str(target))
        self.assertEqual(self.source.read_bytes(), payload)

    def test_offline_preview_requires_private_input_and_destination_but_writes_nothing(self):
        self.source.write_bytes(critical_tar())
        self.source.chmod(0o600)
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.home)):
            result = restore(DEVICE, archive=self.source)
        self.assertEqual(result["status"], "preview")
        self.assertTrue(result["offline"])
        self.assertFalse(Path(result["destination_parent"]).exists())
        link = self.home / "link"
        link.symlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "symbolic"):
            restore(DEVICE, archive=link)
        with self.assertRaisesRegex(ValueError, "symbolic"):
            restore(DEVICE, archive=self.source, destination=link)
        self.parent.chmod(0o750)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            restore(DEVICE, archive=self.source, destination=self.parent)
        self.source.chmod(0o640)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            restore(DEVICE, archive=self.source)
        self.source.chmod(0o600)
        (self.home / "other").hardlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            restore(DEVICE, archive=self.source)
        with self.assertRaisesRegex(ValueError, "snapshot"):
            restore(DEVICE, archive=self.source, snapshot="1234abcd")

    def test_long_gnu_names_restore_with_their_exact_contents_in_archive_order(self):
        prefix = "periphery-keys/" + "a" * 128
        members = [(f"{prefix}-{n}", f"key-{n}".encode()) for n in range(12)]
        report = self.local(critical_tar(members=members))
        target = Path(report["destination"])
        for name, value in members:
            self.assertEqual((target / name).read_bytes(), value)
        self.assertEqual(report["files_staged"], len(members) + 2)

    def test_cli_restores_locally_without_ssh_or_openbao_and_does_not_print_file_contents(self):
        database = self.home / "state" / "inventory.sqlite3"
        Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
        self.source.write_bytes(critical_tar())
        self.source.chmod(0o600)
        args = ["--database", str(database), "zerobyte-restore", "lab", "--archive", str(self.source),
                "--destination", str(self.home / "new")]
        with patch.object(zb.ssh, "connect", side_effect=AssertionError("SSH during offline restore")):
            with redirect_stdout(io.StringIO()) as preview:
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(preview.getvalue())["status"], "preview")
            self.assertFalse((self.home / "new").exists())
            with redirect_stdout(io.StringIO()) as applied:
                self.assertEqual(main([*args, "--apply"]), 0)
        self.assertNotIn(PRIVATE.decode(), applied.getvalue())
        stage = Path(json.loads(applied.getvalue())["destination"])
        self.assertEqual(stage.parent, self.home / "new")
        self.assertEqual((stage / "periphery-keys/private").read_bytes(), PRIVATE)

    def test_bad_tar_entries_never_escape_or_leave_partial_secrets(self):
        outside = self.home / "outside"
        outside.write_bytes(b"untouched")
        for entry in (
            (str(outside), b"unsafe"), ("periphery-keys/../outside", PRIVATE),
            ("periphery-keys/link", (tarfile.SYMTYPE, str(outside))),
            ("periphery-keys/hard", (tarfile.LNKTYPE, "periphery-keys/private")),
            ("periphery-keys/fifo", (tarfile.FIFOTYPE, "")),
            ("periphery-keys/private", b"duplicate"), ("periphery-keys/foo\\bar", b"bad"),
            ("periphery-keys/" + "a" * 140 + "/../../outside", PRIVATE), ("unknown", None),
        ):
            with self.subTest(entry=entry[0]):
                self.rejected(critical_tar(members=(entry,)))
        self.rejected(critical_tar() + critical_tar())
        self.rejected(critical_tar(stamp=None))
        self.rejected(critical_tar(stamp=9999999999))
        self.assertEqual(outside.read_bytes(), b"untouched")

    def test_rejects_digest_drift_missing_assets_and_conflicting_ownership(self):
        name = "compose.lab-pangolin.yml"
        files = {name: b"expected"}
        self.catalog = {"external": {"projects": {"lab-pangolin": hashlib.sha256(files[name]).hexdigest()},
                                     "assets": {}}}
        with patch.object(zb, "recovery_catalog", return_value=self.catalog):
            self.rejected(critical_tar(index={"external": [name]}, files={name: PRIVATE}))
            self.rejected(critical_tar(index={"external": [name]}, files={name: b""}))
            self.rejected(critical_tar(index={"external": [name, name]}, files=files))
            self.rejected(critical_tar(index={"unknown": [name]}, files=files))
            duplicate = f'{{"external":["{name}"],"external":["{name}"]}}'.encode()
            self.rejected(critical_tar(index=duplicate, files=files))
            self.catalog["other"] = self.catalog["external"].copy()
            self.rejected(critical_tar(index={"external": [name], "other": [name]}, files=files))
            self.catalog["external"]["reviewed"] = ["lab-pangolin"]
            self.rejected(critical_tar(index={"other": [name]}, files=files))
            report = self.local(critical_tar(index={"external": [name]}, files=files))
            self.assertIn("TimescaleDB", str(report["recovery_requirements"]))
            self.catalog["external"]["assets"]["relay.cfg"] = "0" * 64
            self.parent = self.home / "empty"
            self.parent.mkdir(mode=0o700)
            self.rejected(critical_tar(index={"external": [name]}, files=files))


class SnapshotRestoreTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.parent = self.home / "stage"
        self.settings = {"url": "https://backup.example:8443", "api_key": "test-key",
                         "local_host": "hub", "local_mount": "/docker-hub"}
        self.config = self.enterContext(patch.object(zb, "configuration", return_value=self.settings))
        self.enterContext(patch.object(zb, "stored_host_ipv4", return_value="192.168.1.9"))
        self.enterContext(patch.object(zb, "recovery_catalog", return_value={}))
        self.volume = {"id": 3, "name": "docker-hub", "sourceKind": "managed", "shortId": "volume",
                       "config": {"backend": "directory", "path": "/docker-hub"}}
        self.job = {"name": "docker-hub", "shortId": "schedule", "enabled": True, "volumeId": 3, "repositoryId": 7}
        self.repo = {"id": 7, "type": "s3", "shortId": "repo"}
        self.snapshot = {"short_id": "1234abcd", "paths": ["/docker-hub"], "tags": ["schedule"],
                         "time": (EXPORT_TIME + 900) * 1000}
        self.rows = [self.snapshot]
        self.data = critical_tar()
        self.item = {"path": SOURCE + "/critical.tar", "size": len(self.data), "type": "file"}
        self.listing = {"files": [self.item], "snapshot": self.snapshot}

        def reply(method, resource, **kwargs):
            self.assertEqual(method, "GET")
            if "/files?" in resource:
                self.assertEqual(parse_qs(urlsplit(resource).query)["path"], [self.item["path"]])
                return self.listing
            return {"/api/v1/volumes": [self.volume], "/api/v1/backups": [self.job],
                    "/api/v1/repositories": [self.repo],
                    "/api/v1/repositories/repo/snapshots?backupId=schedule": self.rows}[resource]

        self.enterContext(patch.object(zb.JsonService, "request", side_effect=reply))
        self.https = self.enterContext(patch("onboardrr.zerobyte_restore.http.client.HTTPSConnection"))
        self.connection = self.https.return_value
        self.response(self.data)

    def response(self, data, status=200, media="application/octet-stream"):
        response = Mock(status=status)
        response.getheader.side_effect = lambda name, default: media if name == "Content-Type" else default
        response.read1.side_effect = io.BytesIO(data).read1
        self.connection.getresponse.return_value = response

    def execute(self, *, device=DEVICE, **options):
        return restore(device, destination=self.parent, **options)

    def test_preview_pins_newest_snapshot_and_apply_can_select_older_source_without_contacting_host(self):
        recent = {**self.snapshot, "short_id": "deadbeef", "time": (EXPORT_TIME + 9000) * 1000}
        self.rows.insert(0, recent)
        self.listing["snapshot"] = recent
        preview = self.execute()
        self.assertEqual(preview["snapshot"], "deadbeef")
        self.https.assert_not_called()
        self.assertFalse(self.parent.exists())
        self.listing["snapshot"] = self.snapshot
        result = self.execute(snapshot="1234abcd", apply=True)
        self.https.assert_called_once_with("backup.example", 8443, timeout=30)
        method, url = self.connection.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(urlsplit(url).path, "/api/v1/repositories/repo/snapshots/1234abcd/dump")
        self.assertEqual(parse_qs(urlsplit(url).query), {"path": [SOURCE + "/critical.tar"], "kind": ["file"]})
        self.assertEqual(result["source_exported_at"], EXPORT_TIME)
        self.assertEqual(result["verified_roles"], [])
        self.assertEqual(len(result["warnings"]), 1)
        self.connection.close.assert_called_once()
        self.listing["snapshot"] = recent
        self.response(self.data)
        self.assertIn("two hours", str(self.execute(apply=True)["warnings"]))

    def test_dedicated_schedule_must_match_hub_copy_even_when_disabled(self):
        self.job.update(name="critical-lab", enabled=False)
        with patch.dict(self.job, volumeId=4), self.assertRaisesRegex(ValueError, "volume"):
            self.execute()
        with self.assertRaisesRegex(ValueError, "dedicated"):
            self.execute()
        self.volume["name"] = "critical-lab"
        self.volume["config"]["path"] = SOURCE
        self.snapshot["paths"] = [SOURCE]
        self.assertEqual(self.execute()["status"], "preview")

    def test_equal_latest_timestamps_require_a_pinned_snapshot_before_download(self):
        other = {**self.snapshot, "short_id": "deadbeef"}
        self.rows.append(other)
        with self.assertRaisesRegex(ValueError, "--snapshot"):
            self.execute(apply=True)
        self.https.assert_not_called()
        self.assertFalse(self.parent.exists())
        self.listing["snapshot"] = other
        self.assertEqual(self.execute(snapshot="deadbeef", apply=True)["snapshot"], "deadbeef")

    def test_schedule_ids_require_an_exact_type_match_and_support_text_repositories(self):
        for target, job_key, job_id, row_id in (
            (self.repo, "repositoryId", True, 1),
            (self.repo, "repositoryId", 1, True),
            (self.repo, "repositoryId", 7.0, 7),
            (self.volume, "volumeId", 3.0, 3),
        ):
            with (
                self.subTest(key=job_key, job_id=job_id, row_id=row_id),
                patch.dict(self.job, {job_key: job_id}),
                patch.dict(target, id=row_id),
                self.assertRaises(ValueError),
            ):
                self.execute(apply=True)
        self.https.assert_not_called()
        self.job["repositoryId"] = self.repo["id"] = "repo"
        self.assertEqual(self.execute()["status"], "preview")

    def test_whole_directory_sftp_uses_verified_device_and_internal_volume_mount(self):
        self.volume["config"] = {"backend": "sftp", "path": "/home/operator/.config/docker",
                                 "host": "lab.local", "skipHostKeyCheck": False}
        mount = "/var/lib/zerobyte/volumes/volume/_data"
        self.snapshot["paths"] = [mount]
        self.item["path"] = mount + "/zerobyte-sources/lab/critical.tar"
        self.assertEqual(self.execute()["status"], "preview")
        self.volume["config"]["skipHostKeyCheck"] = True
        with self.assertRaisesRegex(ValueError, "No matching"):
            self.execute()

    def test_untrusted_or_unrelated_snapshot_metadata_stops_before_transfer(self):
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.execute(device={**DEVICE, "ssh_user": ".."})
        with self.assertRaisesRegex(ValueError, "snapshot"):
            self.execute(snapshot="abcdef01")
        for target, key, invalid in (
            (self.repo, "type", "other"), (self.snapshot, "time", False),
            (self.snapshot, "tags", ["another-job"]), (self.snapshot, "paths", ["/other"]),
            (self.listing, "snapshot", {}), (self.listing, "files", []),
            (self.item, "size", MAX_BYTES + 512),
        ):
            with self.subTest(key=key), patch.dict(target, {key: invalid}), self.assertRaises(ValueError):
                self.execute(apply=True)
        self.config.return_value = {}
        with self.assertRaisesRegex(ValueError, "OpenBao"):
            self.execute(apply=True)
        self.assertFalse(self.parent.exists())
        self.https.assert_not_called()

    def test_failed_or_redirected_transfer_cannot_publish_partial_files(self):
        for status, media, content in (
            (302, "application/octet-stream", b""), (200, "application/zip", self.data),
            (200, "application/octet-stream", self.data[:-512]),
            (200, "application/octet-stream", self.data + b"extra"),
            (200, "application/octet-stream", critical_tar(stamp=EXPORT_TIME + 1201)),
        ):
            with self.subTest(status=status, media=media), self.assertRaises(ValueError):
                self.response(content, status, media)
                self.execute(apply=True)
            self.assertEqual(list(self.parent.iterdir()), [])
        self.connection.request.side_effect = OSError("private transport detail")
        with self.assertRaisesRegex(ValueError, "over HTTPS") as error:
            self.execute(apply=True)
        self.assertNotIn("private transport detail", str(error.exception))
        self.assertEqual(list(self.parent.iterdir()), [])
        self.assertEqual(self.connection.close.call_count, 6)
