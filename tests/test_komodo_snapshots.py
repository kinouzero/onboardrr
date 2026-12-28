import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr import komodo_snapshots as snapshots
from onboardrr import recovery_reviews, zerobyte
from onboardrr.inventory import PROFILE
from onboardrr.remote import zerobyte_sources as worker

DEVICE = {"name": "lab", "id": "inventory-lab", "profile": PROFILE}
SETTINGS = {"local_host": "lab", "local_mount": "/docker"}
SERVER = {"name": "Lab", "id": "1" * 24}
PROJECT = "openbao-raft"
ROLE = recovery_reviews.EXTERNAL_ROLE
NAME = f"compose.{PROJECT}.yml"
OLD = "services:\n  server:\n    image: registry.invalid/demo:1\n"
NEW = OLD.replace("demo:1", "demo:2")
OLD_HASH = hashlib.sha256(OLD.encode()).hexdigest()
NEW_HASH = hashlib.sha256(NEW.encode()).hexdigest()
APPROVE = f"{PROJECT}={NEW_HASH}"
STACK = {"name": "an-alias", "_id": {"$oid": "2" * 24}, "config": {
    "server_id": SERVER["id"], "project_name": PROJECT, "file_contents": NEW,
    "environment": "DO_NOT_FORWARD=secret-fixture",
}}


def private_file(path, source):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.write_text(source)
    path.chmod(0o600)
    return path


class KomodoSources(unittest.TestCase):
    def fetch(self, servers, stacks):
        api = Mock()
        api._request.side_effect = [servers, stacks]
        return snapshots.sources_for("lab", [PROJECT], api=api)

    def test_local_pg18_ownership_checked_with_same_stack_inventory_even_without_snapshots(self):
        other = {"name": "other", "id": "5" * 24}
        allowed = {**STACK, "config": {**STACK["config"], "server_id": other["id"]}}
        api = Mock()
        unrelated = {**STACK, "config": {**STACK["config"], "project_name": "other"}}
        api._request.side_effect = [[SERVER, other], [allowed, unrelated]]
        plan = snapshots.plan_snapshots(DEVICE, {}, (), api=api, local_projects=[PROJECT])
        self.assertFalse(plan.blocked)
        self.assertEqual(api._request.call_count, 2)
        for conflict in (
            STACK, {**STACK, "name": None}, {**allowed, "info": {"server_id": SERVER["id"]}},
            {**STACK, "name": " LAB-OPENBAO-RAFT ", "config": {"project_name": "different", "server_id": SERVER["id"]}},
            {**allowed, "config": {"project_name": PROJECT, "server_id": "6" * 24}},
        ):
            api._request.side_effect = [[SERVER, other], [conflict]]
            with self.subTest(stack=conflict), self.assertRaises(ValueError):
                snapshots.plan_snapshots(DEVICE, {}, (), api=api, local_projects=[PROJECT])

    def test_project_identity_is_scoped_to_the_verified_server_and_non_template_stack(self):
        other = {**STACK, "config": {**STACK["config"], "server_id": "3" * 24}}
        template = {**STACK, "template": True}
        named = {**STACK, "name": PROJECT, "config": {**STACK["config"], "project_name": ""}}
        for chosen in (STACK, named):
            self.assertEqual(self.fetch([SERVER], [other, template, chosen]), {PROJECT: NEW})
        for servers, stacks in (
            (None, []), ([SERVER, SERVER], []), ([{"name": "lab", "id": "bad"}], []), ([], []),
            ([SERVER], [template, other]), ([SERVER], [STACK, STACK]), ([SERVER], [None]),
            ([SERVER], [{"config": []}]), ([SERVER], [{"config": {"project_name": False}}]),
            ([SERVER], [{**STACK, "info": {"server_name": "other"}}]),
            ([SERVER], [{**STACK, "info": {"server_id": "3" * 24}}]),
            ([SERVER], [{**STACK, "_id": {}}]),
            ([SERVER], [{**STACK, "config": {**STACK["config"], "files_on_host": True}}]),
        ):
            with self.subTest(servers=servers, stacks=stacks), self.assertRaises(ValueError):
                self.fetch(servers, stacks)

    def test_only_approved_service_names_and_unrendered_credentials_are_allowed(self):
        for env in (
            "      DB_PASSWORD: file:///run/secrets/db\n      DB_TOKEN: ${TOKEN:?Set a token}",
            "      - API_KEY=[[API_KEY]]\n      - USER=server",
        ):
            raw = NEW + "    environment:\n" + env
            self.assertEqual(snapshots.checked_digest(raw, PROJECT, ["server"]), hashlib.sha256(raw.encode()).hexdigest())
        for raw in (
            None, "[]", "services: [secret-fixture", "x" * 262145, NEW.replace("server", "other"),
            NEW + "    image: secret-fixture", NEW + "    command: --token=secret-fixture",
            NEW + "    command: curl https://user:secret-fixture@host/",
            NEW + "    environment:\n      - DB_TOKEN=secret-fixture",
            NEW + "    environment:\n      PASSWORD: ${KEY:-secret-fixture}",
            NEW + "    environment:\n      KEY: '-----BEGIN PRIVATE KEY-----'",
            NEW + "    extends: secret-fixture", NEW + "secrets:\n  db:\n    content: secret-fixture",
            NEW + "x-common: &common {}\nx-macros: *common",
        ):
            with self.subTest(kind=type(raw).__name__), self.assertRaisesRegex(ValueError, "raw Komodo") as error:
                snapshots.checked_digest(raw, PROJECT, ["server"])
            self.assertNotIn("secret-fixture", str(error.exception))


class SnapshotSync(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / "host"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "controller")))
        self.review = private_file(root / "controller/onboardrr/recovery/lab.toml", (
            '# Operator note\ndevice_id = "inventory-lab"\n[projects.openbao-raft]\n'
            f'role = "{ROLE}"\nsha256 = "{OLD_HASH}"\nsource = "snapshot"\nservices = ["server"]\n'
        ))
        self.initial = self.review.read_text()
        self.directory = self.home / ".config/onboardrr/platform/recovery"
        self.original = private_file(self.directory / NAME, OLD)
        self.new = self.directory / NEW_HASH / NAME
        self.api = self.enterContext(patch.object(snapshots, "komodo_client")).return_value
        self.stacks = [STACK]
        self.api._request.side_effect = self.read_komodo
        self.enterContext(patch.object(zerobyte, "stored_host_ipv4", return_value=None))
        self.backup = self.enterContext(patch.object(zerobyte, "Zerobyte")).return_value
        self.backup.request.side_effect = self.read_backup
        self.remote = self.enterContext(patch.object(zerobyte.ssh, "script", side_effect=self.worker))
        self.docker = self.enterContext(patch.object(worker, "docker", return_value=""))
        self.enterContext(patch.object(worker, "source_mounts", return_value=("image", {"periphery-data": ("volume", "data")})))
        self.enterContext(patch.object(worker, "archive_health", return_value={
            "source_archive_status": "fresh", "source_exported_at": 123,
        }))
        self.enterContext(patch.object(worker, "compatible_archive", return_value=True))

    def read_komodo(self, route, operation, parameters):
        self.assertEqual(route, "/read")
        return {"ListServers": [SERVER], "ListFullStacks": self.stacks}[operation]

    def read_backup(self, method, path):
        self.assertEqual(method, "GET")
        return {
            "volumes": [{"name": "data", "id": 1, "sourceKind": "managed",
                         "config": {"backend": "directory", "path": "/docker"}}],
            "repositories": [{"id": "repo", "name": "s3", "type": "s3"}],
            "backups": [{"name": "routine", "volumeId": 1, "repositoryId": "repo", "enabled": True}],
        }[path]

    def worker(self, client, script, payload, **kwargs):
        self.assertEqual(script, "zerobyte_sources.py")
        self.assertNotIn(b"secret-fixture", payload)
        request = json.loads(payload)
        if not request["apply"]:
            self.assertNotIn("demo:2", payload.decode())
        return json.dumps(worker.export(request["device"], request["apply"], request["catalog"],
                                        snapshots=request["snapshots"]))

    def sync(self, *approvals, apply=True):
        return zerobyte.sync_connected(DEVICE, object(), apply=apply, settings=SETTINGS, approve_snapshots=approvals)

    def test_no_drift_uses_static_copy_and_can_refill_a_missing_generation(self):
        self.stacks = [{**STACK, "config": {**STACK["config"], "file_contents": OLD}}]
        self.assertEqual(self.sync()["komodo_snapshots"][PROJECT]["status"], "verified")
        self.assertEqual(list(self.directory.iterdir()), [self.original])
        self.original.unlink()
        self.assertEqual(self.sync()["status"], "scheduled")
        self.assertEqual((self.directory / OLD_HASH / NAME).read_text(), OLD)
        self.assertEqual(self.review.read_text(), self.initial)

    def test_drift_needs_an_exact_approval_and_never_includes_raw_data_in_the_report(self):
        for apply in (True, False):
            report = self.sync(apply=apply)
            self.assertEqual(report["status"], "source-required")
            self.assertEqual(report["komodo_snapshots"][PROJECT]["source_sha256"], NEW_HASH)
            self.assertNotIn("demo:2", json.dumps(report))
        for args in ((APPROVE, APPROVE), ("other=" + NEW_HASH,), (PROJECT + "=bad",), (PROJECT + "=" + OLD_HASH,)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.sync(*args)
        self.remote.assert_not_called()
        self.backup.request.assert_not_called()
        self.assertEqual(self.review.read_text(), self.initial)

    def test_explicit_approval_refreshes_only_the_snapshot_and_digest_then_reuses_the_generation(self):
        preview = self.sync(APPROVE, apply=False)
        self.assertEqual(preview["recovery_coverage"][ROLE]["pending_snapshots"], [PROJECT])
        self.assertFalse(self.new.exists())
        self.assertEqual(self.review.read_text(), self.initial)
        report = self.sync(APPROVE)
        self.assertEqual(report["status"], "scheduled")
        self.assertEqual(report["komodo_snapshots"][PROJECT]["status"], "updated")
        self.assertNotIn("pending_snapshots", report["recovery_coverage"][ROLE])
        self.assertEqual(self.review.read_text(), self.initial.replace(OLD_HASH, NEW_HASH))
        self.assertEqual(self.new.read_text(), NEW)
        self.assertEqual(self.new.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.original.read_text(), OLD)
        self.assertFalse((self.home / ".docker/compose").exists())
        self.assertEqual(self.sync()["status"], "scheduled")
        self.assertEqual(self.sync(APPROVE)["komodo_snapshots"][PROJECT]["status"], "verified")

    def test_partial_approval_of_two_changes_cannot_update_either_project(self):
        extra = self.initial[self.initial.index("[projects."):].replace(PROJECT, "komodo-standby")
        previous = OLD.replace("demo:1", "demo:0")
        self.review.write_text(self.initial + extra.replace(OLD_HASH, hashlib.sha256(previous.encode()).hexdigest()))
        self.stacks.append({**STACK, "_id": {"$oid": "4" * 24},
                            "config": {**STACK["config"], "project_name": "komodo-standby", "file_contents": OLD}})
        self.assertEqual(self.sync(APPROVE)["status"], "source-required")
        self.remote.assert_not_called()
        self.assertEqual(self.sync(APPROVE, "komodo-standby=" + OLD_HASH)["status"], "scheduled")
        self.assertEqual(self.new.read_text(), NEW)
        self.assertEqual((self.directory / OLD_HASH / "compose.komodo-standby.yml").read_text(), OLD)
        self.stacks[0] = {**STACK, "config": {**STACK["config"], "file_contents": OLD}}
        report = self.sync(PROJECT + "=" + OLD_HASH)
        self.assertEqual(report["komodo_snapshots"]["komodo-standby"]["status"], "verified")
        self.assertEqual(report["komodo_snapshots"][PROJECT]["status"], "updated")
        self.assertEqual(self.new.read_text(), NEW)
        self.assertEqual((self.directory / OLD_HASH / NAME).read_text(), OLD)

    def test_no_replacement_on_host_drift_or_unsafe_paths(self):
        self.original.write_text("changed")
        with self.assertRaisesRegex(ValueError, "previous recovery snapshot"):
            self.sync(APPROVE)
        self.original.write_text(OLD)
        self.new.parent.symlink_to(self.directory)
        self.assertEqual(self.sync(APPROVE)["status"], "source-required")
        self.new.parent.unlink()
        self.new.parent.symlink_to(self.home)
        with self.assertRaisesRegex(ValueError, "Unsafe recovery"):
            self.sync(APPROVE)
        self.assertEqual(self.review.read_text(), self.initial)
        self.backup.request.assert_not_called()
        self.assertFalse((self.home / NAME).exists())

    def test_recheck_before_apply_and_after_failed_export_keeps_review_unchanged(self):
        def changed(method, operation, params):
            if self.api._request.call_count > 2:
                return [SERVER] if operation == "ListServers" else [{**STACK, "config": {**STACK["config"], "file_contents": OLD}}]
            return self.read_komodo(method, operation, params)
        self.api._request.side_effect = changed
        with self.assertRaisesRegex(ValueError, "Komodo changed"):
            self.sync(APPROVE)
        self.assertFalse(self.new.exists())
        self.api._request.side_effect = self.read_komodo
        with patch.object(worker, "publish_snapshot", side_effect=OSError("read-only")), self.assertRaises(OSError):
            self.sync(APPROVE)
        with (patch.object(zerobyte, "reconcile", return_value={"status": "scheduled"}),
              self.assertRaisesRegex(ValueError, "did not confirm")):
            self.sync(APPROVE)
        self.assertEqual(self.review.read_text(), self.initial)
        self.assertEqual(self.original.read_text(), OLD)

    def test_publication_is_exclusive_and_digest_bound(self):
        for digest, source in ((OLD_HASH, NEW), (NEW_HASH, None)):
            with self.assertRaises(ValueError):
                worker.publish_snapshot(self.new, digest, source)
        with self.assertRaises(ValueError):
            worker.snapshot_file(self.home, NAME, "../unsafe", {})
        private_file(self.new, "operator change")
        with self.assertRaises(FileExistsError):
            worker.publish_snapshot(self.new, NEW_HASH, NEW)
        self.assertEqual(self.new.read_text(), "operator change")

    def test_concurrent_or_failed_review_write_does_not_replace_the_operator_copy(self):
        changes = {PROJECT: (OLD_HASH, NEW_HASH)}
        commit = recovery_reviews.review_update(DEVICE, changes)
        with patch("os.replace", side_effect=OSError("simulated")), self.assertRaises(OSError):
            commit()
        self.assertEqual(list(self.review.parent.iterdir()), [self.review])
        self.assertEqual(self.review.read_text(), self.initial)
        with patch("os.fsync", side_effect=lambda fd: self.review.write_text(self.initial + "# New note\n")), \
                self.assertRaisesRegex(ValueError, "changed"):
            commit()
        with self.assertRaisesRegex(ValueError, "changed"):
            commit()
        escaped = f"\\u{ord(OLD_HASH[0]):04x}" + OLD_HASH[1:]
        for text in (self.initial.replace("inventory-lab", "different"), self.initial + "# " + OLD_HASH,
                     self.initial.replace("snapshot", "compose"),
                     self.initial.replace(OLD_HASH, escaped) + "# " + OLD_HASH):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.review.write_text(text)
                recovery_reviews.review_update(DEVICE, changes)
        self.review.unlink()
        with self.assertRaisesRegex(ValueError, "changed"):
            recovery_reviews.review_update(DEVICE, changes)
