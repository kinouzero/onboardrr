import hashlib
import io
import json
import os
import runpy
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import ANY, patch

import yaml

from onboardrr import ssh
from onboardrr.__main__ import execute_internal
from onboardrr.compose_templates import core_periphery_template, periphery_template
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.localize import replace_mounts
from onboardrr.platform_stacks import stack_template
from onboardrr.remote import localize
from onboardrr.storage import device_lock


class LocalStorageTest(unittest.TestCase):
    def test_generated_critical_storage_uses_host_local_docker_volumes(self):
        for model in (periphery_template(), core_periphery_template("2.3.4"), stack_template("komodo")):
            for volume in model["volumes"].values():
                self.assertEqual(volume["driver"], "local")
                self.assertNotIn("driver_opts", volume)
                self.assertTrue(volume["name"].startswith("${HOSTNAME}_"))

    def test_replaces_only_the_selected_mount_and_removes_its_old_definition(self):
        old = """
services:
  komodo:
    volumes:
      - komodo_keys:/config/keys
      - example:/other
volumes:
  komodo_keys:
    driver_opts: {type: nfs, device: ":/keys"}
  example: {}
"""
        migrated = yaml.safe_load(replace_mounts(old, {
            "komodo": {"destination": "/config/keys", "volume": "lab_komodo_keys"},
        }))
        self.assertEqual(migrated["volumes"], {
            "local_komodo_keys": {"name": "lab_komodo_keys", "external": True},
            "example": {},
        })
        self.assertIn("example:/other", migrated["services"]["komodo"]["volumes"])

    def test_shared_yaml_anchors_do_not_redirect_another_services_storage(self):
        state = {"komodo": {"destination": "/config/keys", "volume": "lab_komodo_keys"}}
        for sharing in (
            "  komodo: &service {volumes: ['old:/config/keys']}\n  archive: *service",
            "  komodo: {volumes: &mounts ['old:/config/keys']}\n  archive: {volumes: *mounts}",
        ):
            with self.subTest(sharing=sharing):
                source = f"services:\n{sharing}\nvolumes:\n  old: {{external: true}}\n"
                updated = yaml.safe_load(replace_mounts(source, state))
                self.assertEqual(updated["services"]["archive"]["volumes"], ["old:/config/keys"])
                self.assertEqual(updated["volumes"]["old"], {"external": True})
                self.assertEqual(updated["services"]["komodo"]["volumes"][0]["source"], "local_komodo_keys")

    def test_short_and_long_periphery_targets_keep_sibling_mounts_and_are_repeatable(self):
        variable = "${KOMODO_PERIPHERY_ROOT_DIRECTORY}"
        state = {"komodo-agent": {"destination": "/data", "volume": "lab_periphery_data"}}
        for source in (f"old:{variable}", {"type": "volume", "source": "old", "target": variable}):
            with self.subTest(source=source):
                model = {"services": {
                    "komodo-agent": {"volumes": [source, "/var/run/docker.sock:/var/run/docker.sock"]},
                    "other": {"volumes": [{"source": "old", "target": "/backup", "type": "volume"}]},
                }, "volumes": {"old": {"name": "legacy"}}}
                updated = replace_mounts(yaml.safe_dump(model), state)
                self.assertEqual(replace_mounts(updated, state), updated)
                result = yaml.safe_load(updated)
                self.assertIn("old", result["volumes"])
                volume, socket = result["services"]["komodo-agent"]["volumes"]
                self.assertEqual(volume["target"], "/data")
                self.assertEqual(volume["source"], "local_periphery_data")
                self.assertEqual(socket, "/var/run/docker.sock:/var/run/docker.sock")

    def test_invalid_or_ambiguous_mounts_and_volume_conflicts_require_review(self):
        state = {"komodo": {"destination": "/config/keys", "volume": "lab_komodo_keys"}}
        valid = "services: {komodo: {volumes: ['old:/config/keys']}}"
        for source in (
            "services: [", "services: []", "services: {}", "services: {komodo: {}}",
            "services: {komodo: {volumes: [42]}}", "services: {komodo: {volumes: [{source: [], target: /config/keys}]}}",
            "services: {komodo: {volumes: null}}", "services: {komodo: {volumes: ['a:/config/keys', 'b:/config/keys']}}",
            valid + "\nvolumes: []", valid + "\nvolumes: {local_komodo_keys: {name: other}}",
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "Compose|volume"):
                replace_mounts(source, state)

    def test_failed_copy_restores_the_original_container_and_source(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manifest = folder / "compose.komodo.yml"
        manifest.write_text("old manifest")
        state = {"id": "old", "destination": "/data", "volume": "lab_periphery_data",
                 "running": True, "image": "fixture"}
        snapshot = {str(manifest): {
            "project": "komodo", "directory": str(folder), "environment": [], "manifest": manifest.read_text(),
            "services": {"komodo-agent": state},
        }}
        change = {str(manifest): {"digest": hashlib.sha256(b"old manifest").hexdigest(), "compose": "new manifest"}}
        with (
            patch.object(localize, "snapshot", return_value=snapshot),
            patch.object(localize, "verify_config"),
            patch.object(localize, "verify_volume"),
            patch.object(localize, "copy_data", side_effect=ValueError("copy failed")),
            patch.object(localize, "docker", return_value="") as docker,
            self.assertRaisesRegex(ValueError, "previous deployment was restored"),
        ):
            localize.migrate("lab", change, True)
        self.assertEqual(manifest.read_text(), "old manifest")
        self.assertEqual((folder / ".compose.komodo.yml.before-local-storage").read_text(), "old manifest")
        self.assertEqual([call.args for call in docker.call_args_list], [
            ("volume", "ls", "--quiet"),
            ("volume", "create", "--driver", "local", "--label", ANY, "lab_periphery_data"),
            ("stop", "old"),
            ("start", "old"),
            ("volume", "rm", "lab_periphery_data"),
        ])


class StorageMigrationTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.path = home / ".docker/compose/compose.baseline.yml"
        self.path.parent.mkdir(parents=True)
        self.backup = self.path.with_name(".compose.baseline.yml.before-local-storage")
        self.original = """services:
  komodo-agent:
    environment: {PERIPHERY_ROOT_DIRECTORY: /data}
    volumes: [{type: bind, source: /old, target: /data}]
"""
        self.agent = {
            "Id": "old",
            "Image": "sha256:fixture",
            "State": {"Running": True},
            "Config": {"Env": ["PERIPHERY_ROOT_DIRECTORY=/data"], "Labels": {
                "com.docker.compose.project": "baseline",
                "com.docker.compose.project.config_files": str(self.path),
                "com.docker.compose.project.environment_file": str(home / "lab.env"),
                "com.docker.compose.service": "komodo-agent",
            }},
            "Mounts": [{"Type": "bind", "Source": "/old", "Destination": "/data"}],
        }
        self.local = {"Type": "volume", "Name": "lab_periphery_data", "Destination": "/data"}
        self.volume = {"Name": "lab_periphery_data", "Driver": "local", "Options": None}
        self.existing = ""
        self.actions = []
        self.attach = True
        self.enterContext(patch.object(localize.subprocess, "check_output", side_effect=self.docker))
        self.configure(self.original)

    def configure(self, contents):
        self.path.write_text(contents)
        self.path.chmod(0o640)
        self.rendered = yaml.safe_load(contents)
        self.changes = {str(self.path): {
            "digest": hashlib.sha256(contents.encode()).hexdigest(),
            "compose": replace_mounts(contents, {"komodo-agent": {
                "destination": "/data", "volume": "lab_periphery_data",
            }}),
        }}

    def docker(self, argv, **kwargs):
        _, operation, *args = argv
        if operation == "ps":
            return "old" if args[-1] == "name=^/komodo-agent$" else ""
        if operation == "inspect":
            return json.dumps([self.agent])
        if operation == "volume":
            if args[0] == "inspect":
                return json.dumps([self.volume])
            if args[0] == "ls":
                return self.existing
            if args[0] == "create":
                key, value = args[args.index("--label") + 1].split("=", 1)
                self.volume["Labels"] = {key: value}
            self.actions.append((args[0], args[-1]))
        elif operation == "compose":
            source = Path(args[args.index("--file") + 1])
            self.assertEqual(args[args.index("--env-file") + 1], str(self.path.parents[2] / "lab.env"))
            if "config" in args:
                return json.dumps(self.rendered if source == self.path else yaml.safe_load(source.read_text()))
            self.actions.append(("up", source.read_text()))
            if self.attach:
                self.agent["Mounts"] = [self.local]
        elif operation == "run":
            self.assertEqual(args[args.index("--network") + 1], "none")
            source = self.agent["Mounts"][0]
            expected = source.get("Name") or source["Source"]
            self.assertIn(f"type={source['Type']},src={expected},dst=/source-copy,readonly", args)
            self.assertIn("type=volume,src=lab_periphery_data,dst=/local-copy,volume-nocopy", args)
            self.actions.append(("copy", args[-3]))
        else:
            self.actions.append((operation, *args))
        return ""

    def controller(self, profile):
        database = self.path.parents[2] / "inventory.sqlite3"
        Inventory(database).add("lab", "192.0.2.8", "operator", 22, profile)
        self.enterContext(patch.object(ssh, "load_public_key"))
        self.enterContext(patch.object(ssh, "agent_identity"))
        self.enterContext(patch.object(ssh, "connect"))
        self.transport = self.enterContext(patch.object(ssh, "script", side_effect=self.remote_script))
        return ["--database", str(database), "localize-storage", "lab", "--public-key", "key.pub"]

    def remote_script(self, client, script, payload, **options):
        self.assertEqual(script, "localize.py")
        output = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(payload.decode())),
            patch.dict(os.environ, {}, clear=True),
            redirect_stdout(output),
        ):
            runpy.run_path(localize.__file__, run_name="__main__")
        return output.getvalue().encode()

    def test_cli_migration_reaches_the_remote_worker_and_skips_a_completed_migration(self):
        args = self.controller(NAS_PROFILE)
        self.assertEqual(execute_internal(args), {"device": "lab", "status": "preview", "services": ["komodo-agent"]})
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())
        self.assertEqual(execute_internal([*args, "--apply"])["status"], "localized")
        self.assertEqual(self.backup.read_text(), self.original)
        self.assertEqual(self.path.read_text(), self.changes[str(self.path)]["compose"])
        self.actions.clear()
        self.assertEqual(execute_internal([*args, "--apply"]), {"device": "lab", "status": "already-local"})
        self.assertFalse(self.actions)
        self.assertTrue(all(call.kwargs["entware"] for call in self.transport.call_args_list))

    def test_cli_failure_keeps_the_manifest_and_releases_the_device_for_retry(self):
        args = self.controller(PROFILE)
        database = Path(args[1])
        with device_lock(database, Inventory(database).get("lab")), self.assertRaisesRegex(ValueError, "already running"):
            execute_internal([*args, "--apply"])
        self.transport.assert_not_called()
        self.agent["State"]["Running"] = False
        with self.assertRaisesRegex(ValueError, "Start the existing"):
            execute_internal([*args, "--apply"])
        self.assertEqual(self.path.read_text(), self.original)
        self.assertFalse(self.actions)
        self.agent["State"]["Running"] = True
        self.assertEqual(execute_internal(args)["status"], "preview")
        self.assertFalse(self.transport.call_args.kwargs["entware"])

    def test_preview_copy_verify_and_retry_preserve_original_and_permissions(self):
        result = localize.migrate("lab", self.changes, False)
        self.assertEqual(result, {"status": "preview", "services": ["komodo-agent"]})
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.actions)
        self.assertEqual(localize.migrate("lab", self.changes, True)["status"], "localized")
        self.assertEqual(localize.snapshot("lab"), {})
        self.assertEqual(self.backup.read_text(), self.original)
        self.assertEqual(self.backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.actions, [
            ("create", "lab_periphery_data"), ("stop", "old"), ("copy", "sha256:fixture"),
            ("up", self.changes[str(self.path)]["compose"]),
        ])

    def test_invalid_host_never_starts_discovery_and_ambiguous_containers_block_migration(self):
        response = self.remote_script(None, "localize.py", b'{"device":"../lab","read":true}')
        self.assertIn("Invalid device name", json.loads(response)["error"])
        localize.subprocess.check_output.assert_not_called()
        with (patch.object(localize.subprocess, "check_output", return_value="one\ntwo\n"),
              self.assertRaisesRegex(ValueError, "Ambiguous container")):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())

    def test_changed_selection_and_unsupported_mount_types_block_before_backup(self):
        with self.assertRaisesRegex(ValueError, "set of Komodo Compose files"):
            localize.migrate("lab", {}, True)
        self.agent["Mounts"][0]["Type"] = "tmpfs"
        with self.assertRaisesRegex(ValueError, "Unsupported storage"):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())

    def test_mismatched_inventory_cannot_attribute_another_containers_storage_to_the_agent(self):
        self.agent["Id"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "container identity"):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())

    def test_matching_backup_is_reused_when_retrying_after_a_failed_copy(self):
        with (patch.object(localize, "copy_data", side_effect=ValueError("copy failed")),
              self.assertRaisesRegex(ValueError, "restored")):
            localize.migrate("lab", self.changes, True)
        original_backup = self.backup.stat()
        self.assertEqual(localize.migrate("lab", self.changes, True)["status"], "localized")
        self.assertTrue(os.path.samestat(original_backup, self.backup.stat()))
        self.assertEqual(self.backup.read_text(), self.original)

    def test_volume_created_by_another_operator_after_listing_is_never_used_or_removed(self):
        def intervene(argv, **kwargs):
            output = self.docker(argv, **kwargs)
            if argv[1:3] == ["volume", "create"]:
                self.volume["Labels"] = {"owner": "operator"}
            return output

        with (patch.object(localize.subprocess, "check_output", side_effect=intervene),
              self.assertRaisesRegex(ValueError, "destination volume")):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.actions, [("create", "lab_periphery_data")])
        self.assertEqual(self.path.read_text(), self.original)

    def test_replaced_destination_is_not_used_or_deleted_after_copy(self):
        for copy_failed in (True, False):
            self.actions.clear()

            def replace(_state, *, owner, fail=copy_failed):
                self.volume["Labels"] = {"owner": "operator"}
                if fail:
                    raise ValueError("copy failed")

            with self.subTest(copy_failed=copy_failed):
                with (patch.object(localize, "copy_data", side_effect=replace),
                      self.assertRaisesRegex(ValueError, "rollback needs review")):
                    localize.migrate("lab", self.changes, True)
                self.assertEqual(self.actions[-1], ("start", "old"))
                self.assertNotIn(("rm", "lab_periphery_data"), self.actions)
                self.assertEqual(self.path.read_text(), self.original)

    def test_replaced_destination_during_compose_recreation_cannot_verify_by_name_alone(self):
        def intervene(argv, **kwargs):
            output = self.docker(argv, **kwargs)
            if "up" in argv and self.path.read_text() != self.original:
                self.volume["Labels"] = {"owner": "operator"}
            return output

        with (patch.object(localize.subprocess, "check_output", side_effect=intervene),
              self.assertRaisesRegex(ValueError, "rollback needs review")):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.path.read_text(), self.original)
        self.assertEqual(self.actions[-1], ("up", self.original))
        self.assertNotIn(("rm", "lab_periphery_data"), self.actions)

    def test_replaced_or_unverifiable_destination_after_stop_never_receives_data(self):
        for replacement in (None, {"Name": "other", "Driver": "local"}, {"Name": "lab_periphery_data", "Driver": "local"}):
            self.actions.clear()

            def intervene(argv, replacement=replacement, **kwargs):
                if argv[1:3] == ["volume", "inspect"] and ("stop", "old") in self.actions:
                    return json.dumps([replacement])
                return self.docker(argv, **kwargs)

            with (self.subTest(replacement=replacement),
                  patch.object(localize.subprocess, "check_output", side_effect=intervene),
                  self.assertRaisesRegex(ValueError, "rollback needs review")):
                localize.migrate("lab", self.changes, True)
            self.assertEqual(self.actions, [("create", "lab_periphery_data"), ("stop", "old"), ("start", "old")])
            self.assertEqual(self.path.read_text(), self.original)

    def test_incomplete_container_inspection_after_recreation_still_rolls_back(self):
        def incomplete(argv, **kwargs):
            if argv[1] == "inspect" and argv[-1] == "komodo-agent":
                return json.dumps([{"Mounts": [self.local]}])
            return self.docker(argv, **kwargs)

        with (patch.object(localize.subprocess, "check_output", side_effect=incomplete),
              self.assertRaisesRegex(ValueError, "Could not verify.*restored")):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.actions[-2:], [("up", self.original), ("rm", "lab_periphery_data")])
        self.assertEqual(self.path.read_text(), self.original)

    def test_unrepresentable_bind_mount_blocks_before_stopping_the_workload(self):
        self.configure(self.original.replace("source: /old", "source: '/old,folder'"))
        self.agent["Mounts"][0]["Source"] = "/old,folder"
        with self.assertRaisesRegex(ValueError, "source path"):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())

    def test_existing_compose_mount_must_match_live_storage_before_any_stop(self):
        mount, = self.rendered["services"]["komodo-agent"]["volumes"]
        for drift in ({"source": "/other"}, {"target": "/other"}, {"type": "volume"}):
            with self.subTest(drift=drift), patch.dict(mount, drift):
                for apply in (False, True):
                    with self.assertRaisesRegex(ValueError, "existing storage"):
                        localize.migrate("lab", self.changes, apply)
                self.assertFalse(self.actions)
                self.assertFalse(self.backup.exists())
                self.assertEqual(self.path.read_text(), self.original)

    def test_volume_source_uses_the_engine_name_instead_of_the_compose_alias(self):
        self.agent["Mounts"] = [{"Type": "volume", "Name": "previous_data", "Destination": "/data",
                                 "Source": "/var/lib/docker/volumes/previous_data/_data"}]
        self.configure(self.original.replace("type: bind, source: /old", "type: volume, source: data")
                       + "volumes:\n  data: {name: other_data}\n")
        with self.assertRaisesRegex(ValueError, "existing storage"):
            localize.migrate("lab", self.changes, False)
        self.assertFalse(self.actions)
        self.configure(self.path.read_text().replace("other_data", "previous_data"))
        self.assertEqual(localize.migrate("lab", self.changes, False)["status"], "preview")
        self.assertEqual(localize.migrate("lab", self.changes, True)["status"], "localized")
        self.assertIn(("copy", "sha256:fixture"), self.actions)

    def test_failed_mount_verification_rolls_back_before_deleting_only_the_new_volume(self):
        self.attach = False
        with self.assertRaisesRegex(ValueError, "Could not verify.*restored"):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.actions[-2:], [("up", self.original), ("rm", "lab_periphery_data")])
        self.assertEqual(self.path.read_text(), self.original)
        self.assertEqual(self.backup.read_text(), self.original)

    def test_operator_edit_during_copy_is_preserved_and_original_container_is_restarted(self):
        with (patch.object(localize, "copy_data", side_effect=lambda state, owner: self.path.write_text("external edit")),
              self.assertRaisesRegex(ValueError, "changed during the storage copy")):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.actions[-2:], [("start", "old"), ("rm", "lab_periphery_data")])
        self.assertEqual(self.path.read_text(), "external edit")
        self.assertEqual(self.backup.read_text(), self.original)

    def test_operator_edit_during_failed_recreation_preserves_manifest_backup_and_volume(self):
        def intervene(argv, **kwargs):
            if "up" in argv and self.path.read_text() != self.original:
                self.path.write_text("external edit")
                raise OSError("compose failed")
            return self.docker(argv, **kwargs)

        with (patch.object(localize.subprocess, "check_output", side_effect=intervene),
              self.assertRaisesRegex(ValueError, "rollback needs review")):
            localize.migrate("lab", self.changes, True)
        self.assertEqual(self.path.read_text(), "external edit")
        self.assertEqual(self.backup.read_text(), self.original)
        self.assertNotIn(("rm", "lab_periphery_data"), self.actions)

    def test_failed_rollback_retains_the_volume_and_reports_manual_review_without_command_details(self):
        def fail_on_recreate(argv, **kwargs):
            if "up" in argv:
                raise OSError("sensitive command details")
            return self.docker(argv, **kwargs)

        with (patch.object(localize.subprocess, "check_output", side_effect=fail_on_recreate),
              self.assertRaisesRegex(ValueError, "rollback needs review") as error):
            localize.migrate("lab", self.changes, True)
        self.assertNotIn("sensitive", str(error.exception))
        self.assertNotIn(("rm", "lab_periphery_data"), self.actions)
        self.assertEqual(self.path.read_text(), self.original)

    def test_preview_requires_bounded_regular_manifests_without_shared_write_access(self):
        self.path.chmod(0o660)
        with self.assertRaisesRegex(ValueError, "operator-owned"):
            localize.snapshot("lab")
        self.path.chmod(0o600)
        self.path.write_bytes(b"x" * (524288 + 1))
        with self.assertRaisesRegex(ValueError, "512 KiB"):
            localize.snapshot("lab")
        self.path.rename(self.backup)
        self.path.symlink_to(self.backup)
        with self.assertRaisesRegex(ValueError, "operator-owned"):
            localize.snapshot("lab")
        self.assertFalse(self.actions)

    def test_existing_destination_or_unrelated_backup_stops_before_container_changes(self):
        self.existing = "lab_periphery_data"
        with self.assertRaisesRegex(ValueError, "existing destination volume"):
            localize.migrate("lab", self.changes, True)
        self.backup.write_text("other deployment")
        with self.assertRaisesRegex(ValueError, "existing storage migration backup"):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertEqual(self.path.read_text(), self.original)

    def test_rejects_changed_project_service_configuration_or_preview_without_mutating(self):
        change = self.changes[str(self.path)]
        for field, value, reason in (
            ("digest", "stale", "manifest changed"),
            ("compose", self.original, "did not bind"),
            ("compose", change["compose"].replace(
                "PERIPHERY_ROOT_DIRECTORY: /data", "PERIPHERY_ROOT_DIRECTORY: /other"), "environment"),
        ):
            with self.subTest(field=field, reason=reason), self.assertRaisesRegex(ValueError, reason):
                localize.migrate("lab", {str(self.path): {**change, field: value}}, True)
        self.agent["State"]["Running"] = False
        with self.assertRaisesRegex(ValueError, "Start the existing"):
            localize.migrate("lab", self.changes, True)
        self.assertFalse(self.actions)
        self.assertFalse(self.backup.exists())

    def test_rejects_untrusted_sources_and_nonlocal_volumes(self):
        self.agent["Mounts"] = [self.local]
        self.volume["Options"] = {"type": "nfs"}
        with self.assertRaisesRegex(ValueError, "local disk"):
            localize.snapshot("lab")
        self.agent["Mounts"] = []
        with self.assertRaisesRegex(ValueError, "identify the existing"):
            localize.snapshot("lab")
        self.agent["Config"]["Env"] = ["PERIPHERY_ROOT_DIRECTORY=/data/../etc"]
        with self.assertRaisesRegex(ValueError, "Invalid storage destination"):
            localize.snapshot("lab")
        self.agent["Config"]["Labels"]["com.docker.compose.project"] = "foreign"
        with self.assertRaisesRegex(ValueError, "ownership"):
            localize.snapshot("lab")
        self.assertFalse(self.actions)
