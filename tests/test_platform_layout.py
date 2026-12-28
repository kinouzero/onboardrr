"""Exercise the platform sync CLI against isolated inventory, host files and Komodo records."""

import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr import cli_deploy, primary_storage
from onboardrr import platform_layout as controller
from onboardrr.__main__ import execute_internal
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, Inventory
from onboardrr.recovery_reviews import EXTERNAL_ROLE
from onboardrr.remote import platform_stack as worker

RAW = "services:\n  server:\n    image: registry.invalid/demo:1\n"
SHA = hashlib.sha256(RAW.encode()).hexdigest()
ASSET = "defaults\n  mode tcp\n"
EXTERNAL = {"projects": {"openbao-raft": SHA}, "services": {"openbao-raft": ["server"]},
            "snapshots": ["openbao-raft"], "reviewed": ["openbao-raft"], "assets": {}}


def private_file(path, source=RAW):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.write_text(source)
    path.chmod(0o600)
    return path


def catalog_for(device):
    projects = controller.layout(device)
    managed = {name: SHA for name in projects if name not in ("openbao-raft", "komodo")}
    result = {"managed": {"projects": managed, "reviewed": list(managed),
                          "assets": {"relay.cfg": hashlib.sha256(ASSET.encode()).hexdigest()}}}
    if "openbao-raft" in projects:
        result[EXTERNAL_ROLE] = {**EXTERNAL, "snapshots": ["openbao-raft"]}
    return result


class PlatformSyncController(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.database = self.root / "inventory.sqlite"
        inventory = Inventory(self.database)
        self.devices = {host: inventory.add(host, None, "operator", 22, profile)
                        for host, profile in (("zero", SERVER_PROFILE), ("fly", PROFILE),
                                              ("naruto", PROFILE), ("goku", NAS_PROFILE))}
        self.catalog = self.enterContext(patch.object(controller, "recovery_catalog", side_effect=catalog_for))
        self.komodo = self.enterContext(patch.object(cli_deploy, "komodo_client"))
        self.komodo.return_value._request.side_effect = self.read_komodo
        self.storage = self.enterContext(patch.object(primary_storage, "storage_endpoint"))
        self.storage.return_value.name = "goku"
        self.ssh = self.enterContext(patch.object(controller, "ssh"))
        self.ssh.script.side_effect = self.remote
        self.requests = []
        self.host = self.root / "device"
        self.workspace = self.host / ".docker/compose"

    def read_komodo(self, route, action, params):
        self.assertEqual(route, "/read")
        servers = [{"name": name, "id": str(i) * 24} for i, name in enumerate(self.devices, 1)]
        if action == "ListServers":
            return servers
        self.assertEqual(action, "ListFullStacks")
        return [{"_id": {"$oid": s["id"]}, "name": s["name"] + "-raft",
                 "config": {"server_id": s["id"], "project_name": "openbao-raft", "file_contents": RAW}}
                for s in servers]

    def remote(self, client, script, payload, **options):
        request = json.loads(payload)
        self.requests.append(request)
        self.assertEqual(script, "platform_stack.py")
        self.assertEqual(request["operation"], "platform-sync")
        self.assertEqual(options["entware"], request["name"] == "goku")
        if request["stage_only"]:
            return json.dumps(worker.stage_layout(request, self.host, self.workspace))
        projects = {name: {"owner": "komodo" if name in request["komodo"] else "local",
                           "expected": services, "state": "running" if services else "parked"}
                    for name, services in request["projects"].items()}
        return json.dumps({"device": request["name"], "projects": projects, "blockers": [],
                           "status": "ready" if request["apply"] else "preview"})

    def sync(self, host, *options):
        return execute_internal(["--database", str(self.database), "platform-sync", host,
                                 "--public-key", "operator.pub", "--known-hosts", "known_hosts", *options])

    def test_enrolled_host_profiles_retain_the_relays_and_parked_projects(self):
        for host in ("zero", "fly", "naruto"):
            with self.subTest(host=host):
                result = self.sync(host)
                self.assertEqual(result["status"], "preview")
                request = self.requests[-1]
                self.assertFalse(request["activate"])
                self.assertEqual(request["komodo"], ["openbao-raft"])
                self.assertNotIn("openbao-raft", request["definitions"])
                self.assertNotIn("komodo", request["definitions"])
                self.assertEqual(len(request["databases"]), 2)
                for project, (service, image) in request["databases"].items():
                    self.assertIn(service, request["projects"][project])
                    self.assertIn("@sha256:", image)
                    self.assertEqual(request["definitions"][project]["digest"], SHA)
                if host == "zero":
                    self.assertIn("authentik", request["databases"])
                    self.assertIn("zero-pangolin-recovery-pg18", request["databases"])
                    self.assertIn("komodo-ferretdb", request["projects"]["komodo"])
                else:
                    self.assertEqual(request["projects"][host + "-authentik"],
                                     ["authentik-etcd", "authentik-openbao-agent", "origin-tls"])
                    self.assertIn(host + "-authentik-replica-pg18", request["databases"])
                    self.assertIn(host + "-pangolin-ha-pg18", request["databases"])
                    self.assertIn("pangolin-sql", request["projects"][host + "-pangolin-ha"])
                    self.assertEqual(request["projects"][host + "-authentik-standby-pg18"], [])
                    self.assertEqual("komodo-standby" in request["projects"], host == "naruto")
        self.assertEqual(self.sync("fly", "--apply")["status"], "ready")
        self.assertFalse(self.requests[-1]["activate"])
        self.assertEqual(self.sync("fly", "--activate-pg18", "fly", "--apply")["status"], "ready")
        self.assertTrue(self.requests[-1]["activate"])

    def test_nas_quorum_requires_current_primary_and_cannot_start_databases(self):
        self.storage.return_value.name = "other"
        with self.assertRaisesRegex(ValueError, "primary NAS"):
            self.sync("goku")
        self.ssh.connect.assert_not_called()
        self.storage.return_value.name = "goku"
        self.assertEqual(self.sync("goku")["projects"], {
            "goku-failover-quorum": {"owner": "local", "expected": ["failover-etcd"], "state": "running"},
        })
        self.assertEqual(self.requests[-1]["databases"], {})
        with self.assertRaisesRegex(ValueError, "exact PostgreSQL"):
            self.sync("goku", "--activate-pg18", "goku", "--apply")
        self.komodo.assert_not_called()

    def test_local_recovery_projects_are_checked_without_komodo_even_for_an_activation_preview(self):
        self.catalog.side_effect = None
        for host, migrated in (
            ("zero", ("openbao-raft", "zero-authentik-quorum", "zero-pangolin-ha")),
            ("fly", ("openbao-raft", "fly-authentik")),
            ("naruto", ("openbao-raft", "naruto-authentik", "komodo-standby")),
        ):
            device = self.devices[host]
            catalog = self.catalog.return_value = catalog_for(device)
            catalog[EXTERNAL_ROLE] = {
                "projects": dict.fromkeys(migrated, SHA), "reviewed": migrated, "assets": {},
                "services": {name: controller.layout(device)[name] or ["core"] for name in migrated},
            }
            for name in migrated[1:]:
                catalog["managed"]["reviewed"].remove(name)
            with self.subTest(host=host):
                result = self.sync(host, "--activate-pg18", host)
                self.assertEqual(result["status"], "preview")
                for name in migrated:
                    self.assertEqual(result["projects"][name]["owner"], "local")
                    self.assertEqual(self.requests[-1]["definitions"][name],
                                     {"digest": SHA, "role": EXTERNAL_ROLE})
                if host == "naruto":
                    self.assertEqual(result["projects"]["komodo-standby"]["state"], "parked")
                catalog[EXTERNAL_ROLE]["reviewed"] = migrated[1:]
                with self.assertRaisesRegex(ValueError, "Review the local OpenBao Raft"):
                    self.sync(host)
        self.komodo.assert_not_called()

    def test_activation_cannot_bypass_host_profile_or_manifest_approval(self):
        for wrong in ({"name": "unknown", "profile": PROFILE}, {"name": "zero", "profile": PROFILE}):
            with self.assertRaisesRegex(ValueError, "matching inventory"):
                controller.layout(wrong)
        with self.assertRaisesRegex(ValueError, "exact PostgreSQL"):
            self.sync("naruto", "--activate-pg18", "fly", "--apply")
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "Invalid internal"):
            self.sync("fly", "--activate-pg18", "fly", "--restore-dir", str(self.root))
        catalog = catalog_for(self.devices["zero"])
        self.catalog.side_effect = None
        self.catalog.return_value = catalog
        catalog[EXTERNAL_ROLE]["snapshots"].append("authentik")
        with self.assertRaisesRegex(ValueError, "local PostgreSQL 18 owner"):
            self.sync("zero")
        catalog[EXTERNAL_ROLE]["snapshots"].remove("authentik")
        catalog["managed"]["reviewed"].remove("authentik")
        with self.assertRaisesRegex(ValueError, "Review the enrolled"):
            self.sync("zero")
        catalog["older"] = {"projects": {"authentik": SHA}}
        with self.assertRaisesRegex(ValueError, "exact deployment manifest"):
            self.sync("zero")
        self.ssh.connect.assert_not_called()

    def test_mismatched_komodo_assignments_and_unapproved_changes_stop_before_remote_execution(self):
        catalog = self.catalog.return_value = catalog_for(self.devices["fly"])
        self.catalog.side_effect = None
        catalog[EXTERNAL_ROLE]["projects"] = {"openbao-raft": "0" * 64}
        with self.assertRaisesRegex(ValueError, "zerobyte-sync"):
            self.sync("fly", "--apply")
        catalog[EXTERNAL_ROLE]["snapshots"] = []
        with self.assertRaisesRegex(ValueError, "Komodo assignments"):
            self.sync("fly", "--apply")
        self.ssh.script.assert_not_called()

    def test_local_raft_does_not_skip_other_snapshot_approvals_during_migration(self):
        device = self.devices["fly"]
        catalog = self.catalog.return_value = catalog_for(device)
        self.catalog.side_effect = None
        external = catalog[EXTERNAL_ROLE]
        external["services"] = {"openbao-raft": controller.layout(device)["openbao-raft"],
                                "fly-authentik": ["server"]}
        external["projects"] = {"openbao-raft": SHA, "fly-authentik": "0" * 64}
        external["snapshots"] = ["fly-authentik"]
        self.komodo.return_value._request.side_effect = [
            [{"name": "fly", "id": "1" * 24}],
            [{"_id": {"$oid": "2" * 24}, "name": "fly-authentik",
              "config": {"server_id": "1" * 24, "file_contents": RAW}}],
        ]
        with self.assertRaisesRegex(ValueError, "zerobyte-sync"):
            self.sync("fly")
        self.ssh.script.assert_not_called()

    def test_invalid_or_inconsistent_remote_results_do_not_count_as_success(self):
        expected = {"device": "fly", "projects": controller.layout(self.devices["fly"]),
                    "status": "preview", "blockers": []}
        self.ssh.script.side_effect = None
        for changes in ({"device": "zero"}, {"projects": {}}, {"projects": []}, {"status": "ready"},
                        {"blockers": ["incomplete"]}, {"blockers": 1}):
            self.ssh.script.return_value = json.dumps({**expected, **changes})
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "Invalid platform"):
                self.sync("fly")
        self.ssh.script.return_value = json.dumps({"error": "Verify the host."})
        with self.assertRaisesRegex(ValueError, "Verify the host"):
            self.sync("fly")
        self.ssh.script.return_value = json.dumps({**expected, "status": "blocked", "blockers": ["verify"]})
        self.assertEqual(self.sync("fly", "--apply")["blockers"], ["verify"])

    def test_success_requires_matching_owners_services_and_current_state(self):
        healthy = self.sync("fly", "--apply")
        request = self.requests[-1]
        db = next(iter(request["databases"]))
        for project, change in (
            (db, None), (db, {"owner": "komodo"}), (db, {"expected": []}), (db, {"state": "started"}),
            ("openbao-raft", {"owner": "local"}), ("fly-pangolin-recovery", {"state": "running"}),
        ):
            row = {**healthy["projects"][project], **change} if change else None
            result = {**healthy, "projects": {**healthy["projects"], project: row}}
            with self.subTest(project=project, change=change), self.assertRaisesRegex(ValueError, "Invalid platform"):
                controller.validate_layout_report(request, result)
        activated = {**healthy["projects"][db], "state": "started"}
        self.assertTrue(controller.confirmed_project({**request, "activate": True}, db, activated))
        self.assertFalse(controller.confirmed_project({**request, "activate": True, "apply": False}, db, activated))
        self.assertFalse(controller.confirmed_project({**request, "stage_only": True}, db, {"state": "missing"}))

    def test_shared_assets_are_read_once_and_require_consistent_role_approvals(self):
        device = self.devices["fly"]
        catalog = catalog_for(device)
        with patch.object(controller, "reviewed_file", return_value=RAW) as read:
            request = controller.layout_request(device, catalog, apply=False, activate=None, restored=self.root)
            self.assertEqual(read.call_count, len(request["definitions"]) + 1)
            name, digest = catalog["managed"]["projects"].popitem()
            catalog["managed"]["reviewed"].remove(name)
            catalog["another"] = {"projects": {name: digest}, "reviewed": [name], "assets": {"relay.cfg": "0" * 64}}
            with self.assertRaisesRegex(ValueError, "Conflicting approvals"):
                controller.layout_request(device, catalog, apply=False, activate=None, restored=self.root)

    def test_isolated_restore_stages_files_only_without_core_and_preserves_local_environment(self):
        stage = self.root / "restored/.onboardrr/platform"
        definitions = catalog_for(self.devices["fly"])["managed"]["projects"]
        for name in definitions:
            private_file(stage / f"compose.{name}.yml")
        private_file(stage / "relay.cfg", ASSET)
        cache = private_file(self.host / ".config/docker/openbao/compose/cache/config.env", "TEST=local-fixture")
        options = ("--restore-dir", str(self.root / "restored"))
        with patch.object(worker.subprocess, "run", side_effect=AssertionError("Unexpected Docker action")):
            preview = self.sync("fly", *options)
            self.assertEqual(preview["status"], "preview")
            self.assertFalse(self.workspace.exists())
            staged = self.sync("fly", *options, "--apply")
            self.assertEqual(staged["status"], "staged")
            self.assertEqual(staged["projects"]["openbao-raft"]["state"], "separate-restore")
            self.assertFalse((self.workspace / "compose.openbao-raft.yml").exists())
            platform = self.host / ".config/onboardrr/platform"
            self.assertEqual((platform / "assets/relay.cfg").read_text(), ASSET)
            for name in definitions:
                self.assertEqual(staged["projects"][name]["state"], "staged")
                self.assertEqual((self.workspace / f"compose.{name}.yml").read_text(), RAW)
                metadata = (platform / f"{name}.env").read_text()
                self.assertIn(str(cache), metadata)
                self.assertNotIn("local-fixture", metadata)
            again = self.sync("fly", *options, "--apply")
            self.assertEqual(again["files"], [])
            self.assertTrue(all(again["projects"][project]["state"] == "preserved" for project in definitions))
        self.komodo.assert_not_called()

    def test_controller_rejects_tampered_or_redirected_recovery_input(self):
        path = private_file(self.root / "source")
        self.assertEqual(controller.reviewed_file(path, SHA), RAW)
        link = self.root / "alias"
        link.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "without links"):
            controller.reviewed_file(link, SHA)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            controller.reviewed_file(path, SHA)
        private_file(path, "changed")
        with self.assertRaisesRegex(ValueError, "differs from"):
            controller.reviewed_file(path, SHA)
        path.unlink()
        os.mkfifo(path, mode=0o600)
        with self.assertRaisesRegex(ValueError, "private"):
            controller.reviewed_file(path, SHA)


class StageLayoutTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.platform = self.home / ".config/onboardrr/platform"
        self.workspace = self.home / ".docker/compose"
        self.manifest = self.workspace / "compose.authentik.yml"
        self.metadata = self.platform / "authentik.env"
        self.definition = {"digest": SHA, "role": EXTERNAL_ROLE, "restore": RAW}
        self.request = {"name": "zero", "projects": ["authentik"], "definitions": {"authentik": self.definition},
                        "apply": True, "assets": {"relay.cfg": ASSET}}

    def stage(self):
        return worker.stage_layout(self.request, self.home, self.workspace)

    def test_primary_nas_restores_through_its_trusted_local_compose_link(self):
        share = self.home / "share/compose"
        share.mkdir(parents=True)
        self.workspace.parent.mkdir()
        self.workspace.symlink_to(share, target_is_directory=True)
        request = {**self.request, "operation": "platform-sync", "name": "goku", "stage_only": True}
        with patch.object(worker, "Path", side_effect=lambda p: share if p == "/share/compose" else Path(p)) as factory:
            factory.home.return_value = self.home
            result = worker.deploy(request)
        self.assertEqual(result["status"], "staged")
        self.assertEqual((share / self.manifest.name).read_text(), RAW)

    def test_external_manifest_never_gets_a_managed_marker(self):
        self.assertEqual(self.stage()["status"], "staged")
        self.assertFalse(self.metadata.exists())
        self.assertEqual(self.stage()["files"], [])
        private_file(self.metadata, 'ONBOARDRR_TOPOLOGY="managed"')
        self.assertEqual(self.stage()["status"], "blocked")

    def test_restored_host_ip_uses_the_new_ssh_destination(self):
        raw = RAW + "x-host: ${HOST_IP}\n"
        self.definition.update(role="managed", restore=raw, digest=hashlib.sha256(raw.encode()).hexdigest())
        with patch.dict(os.environ, SSH_CONNECTION="192.0.2.1 11234 192.0.2.55 22"):
            self.assertEqual(self.stage()["status"], "staged")
        self.assertIn('HOST_IP="192.0.2.55"', self.metadata.read_text().splitlines())

    def test_reject_unsafe_manifest_and_ownership_changes_before_writing_any_other_file(self):
        self.definition["role"] = "managed"
        self.definition.pop("restore")
        self.assertIn("Restore the reviewed", self.stage()["blockers"][0])
        private_file(self.manifest, "modified")
        self.assertIn("Review the changed", self.stage()["blockers"][0])
        private_file(self.manifest)
        self.assertIn("Verify the owner", self.stage()["blockers"][0])
        hard = self.home / "hard"
        hard.hardlink_to(self.manifest)
        self.assertIn("single-link", self.stage()["blockers"][0])
        self.manifest.unlink()
        self.manifest.symlink_to(hard)
        self.assertIn("local Compose path", self.stage()["blockers"][0])
        self.manifest.unlink()
        private_file(self.manifest)
        self.metadata.parent.mkdir(parents=True)
        self.metadata.symlink_to(hard)
        self.assertIn("metadata path", self.stage()["blockers"][0])
        self.assertFalse((self.platform / "assets").exists())

    def test_existing_asset_conflict_prevents_partial_restore(self):
        existing = private_file(self.platform / "assets/relay.cfg", "custom")
        self.assertEqual(self.stage()["status"], "blocked")
        self.assertEqual(existing.read_text(), "custom")
        self.assertFalse(self.manifest.exists())
        self.request["assets"] = {"../asset.cfg": ASSET}
        with self.assertRaisesRegex(ValueError, "Invalid platform asset"):
            self.stage()

    def test_rollback_removes_only_unchanged_files_created_during_the_failed_attempt(self):
        write = worker.write_file
        for modified in (False, True):
            def intervene(path, data, modified=modified):
                if path == self.manifest:
                    write(path, data)
                    return
                if modified:
                    self.manifest.write_text("owner update")
                raise OSError("disk full")
            with (self.subTest(modified=modified), patch.object(worker, "write_file", side_effect=intervene),
                  self.assertRaisesRegex(ValueError, "destination changed")):
                self.stage()
            self.assertEqual(self.manifest.exists(), modified)
        self.assertEqual(self.manifest.read_text(), "owner update")

    def test_recheck_path_after_creating_directories_prevents_redirected_asset(self):
        redirected = self.home / "elsewhere"
        redirected.mkdir()
        write = worker.write_file

        def intervene(path, data):
            write(path, data)
            self.platform.mkdir(parents=True)
            (self.platform / "assets").symlink_to(redirected)

        with patch.object(worker, "write_file", side_effect=intervene), self.assertRaisesRegex(ValueError, "destination changed"):
            self.stage()
        self.assertFalse(self.manifest.exists())
        self.assertEqual(list(redirected.iterdir()), [])
