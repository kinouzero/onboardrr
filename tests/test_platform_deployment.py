"""Exercise the host deployment protocol with local manifests and a simulated Docker CLI."""

import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from onboardrr import platform_stacks as controller
from onboardrr import platform_topologies as topologies
from onboardrr.http_json import HttpTransportError
from onboardrr.remote import platform_stack as host


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(0o600)
    return path


class HostDeploymentTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.home / ".docker/compose"
        self.platform = self.home / ".config/onboardrr/platform"
        self.bao = self.home / ".config/docker/openbao"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.output = self.enterContext(patch.object(host.subprocess, "check_output", return_value=""))
        self.run = self.enterContext(patch.object(host.subprocess, "run", side_effect=self.docker))
        self.models = {}
        self.failed = set()
        self.up = []
        self.networks = set()

    def docker(self, args, **kwargs):
        status, output = 0, ""
        if "config" in args:
            project = args[args.index("--project-name") + 1]
            if "--environment" in args:
                status, output = 1, ""  # Fall back to the private env files.
            elif "--format" in args:
                output = json.dumps(self.models[project])
        elif "up" in args:
            self.up.append(args)
            status = int("up" in self.failed)
        elif args[1:3] == ["network", "ls"]:
            output = "\n".join(self.networks)
        elif args[1:3] == ["network", "inspect"]:
            status = int(args[-1] not in self.networks)
        elif args[1:3] == ["network", "create"]:
            self.networks.add(args[-1])
        elif args[1:3] == ["volume", "inspect"]:
            status = int(args[-1] in self.failed)
        elif args[1] not in ("rename", "stop", "start", "rm"):
            self.fail(f"Unexpected Docker operation {args[1]}")
        if args[1] in self.failed:
            status = 1
        if status and kwargs.get("check"):
            raise subprocess.CalledProcessError(status, args)
        return subprocess.CompletedProcess(args, status, output, "untrusted diagnostic")

    def docker_actions(self, *operations):
        return [call.args[0][1:] for call in self.run.call_args_list if call.args[0][1] in operations]


class BaselineDeploymentTest(HostDeploymentTest):
    def setUp(self):
        super().setUp()
        self.manifest = self.workspace / "compose.baseline.yml"
        self.settings = self.platform / "baseline.env"
        self.rows = []
        self.output.side_effect = self.inventory

    def inventory(self, args, **kwargs):
        if args[1] == "ps":
            return " ".join(row["id"] for row in self.rows)
        if args[1] == "inspect":
            return "\n".join(map(json.dumps, self.rows))
        self.assertEqual(args[1:3], ["network", "ls"])
        return "\n".join(self.networks)

    def container(self, name, project="baseline", *, running=True, filename=None):
        self.rows.append({"id": name + "-id", "name": "/" + name, "running": running, "labels": {
            "com.docker.compose.service": name, "com.docker.compose.project": project,
            "com.docker.compose.project.config_files": str(self.workspace / (filename or "compose.baseline.yml")),
        }})

    def deploy(self, **options):
        return host.deploy({"stack": "baseline", "name": "lab", "required": [], "apply": True, **options})

    def test_selective_retirement_without_a_manifest_keeps_settings_for_remaining_agents(self):
        self.container("newt")
        self.container("beszel-agent", running=False)
        private(self.settings, 'NEWT_ID="fixture"\nBESZEL_AGENT_KEY="fixture"\n')
        self.assertEqual(self.deploy(read=True)["compose"], "")
        request = {"remove": ["newt"], "previous_digest": digest(""), "compose": None}
        self.deploy(**request)
        self.assertTrue(self.settings.exists())
        self.assertEqual(self.settings.read_text(), 'BESZEL_AGENT_KEY="fixture"\n')
        self.assertFalse(self.manifest.exists())
        self.rows.pop(0)
        self.deploy(**request)
        self.assertEqual(self.settings.read_text(), 'BESZEL_AGENT_KEY="fixture"\n')
        self.assertEqual(self.docker_actions("rm"), [["rm", "--force", "newt-id"]])
        self.deploy(**{**request, "remove": sorted(host.BASELINE_SERVICES)})
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.docker_actions("rm")[-1], ["rm", "--force", "beszel-agent-id"])

    def test_ip_sync_resolves_an_existing_home_reference_on_the_current_device(self):
        self.container("newt")
        private(self.manifest, "services: {newt: {volumes: ['${ONBOARDRR_HOME}/newt:/data']}}\n")
        private(self.settings, 'ONBOARDRR_HOME="/old/home"\n')
        self.deploy(sync_ip="192.168.10.17")
        self.assertIn(f'ONBOARDRR_HOME="{self.home}"', self.settings.read_text())
        for call in self.run.call_args_list:
            if "config" in call.args[0] or "up" in call.args[0]:
                self.assertEqual(call.kwargs["env"]["ONBOARDRR_HOME"], str(self.home))

    def test_selective_retirement_ignores_one_off_jobs_and_rejects_ambiguous_containers(self):
        private(self.manifest, "original")
        self.container("newt")
        self.container("newt")
        duplicate = self.rows[-1]
        duplicate.update(id="manual-id", name="/baseline-newt-run")
        duplicate["labels"]["com.docker.compose.oneoff"] = "True"
        request = {"remove": ["newt"], "previous_digest": digest("original"), "compose": None}
        self.deploy(**request)
        self.assertEqual(self.docker_actions("rm"), [["rm", "--force", "newt-id"]])
        private(self.manifest, "original")
        duplicate["labels"]["com.docker.compose.oneoff"] = "False"
        self.run.reset_mock()
        with self.assertRaisesRegex(ValueError, "Several containers"):
            self.deploy(**request)
        self.run.assert_not_called()
        self.assertEqual(self.manifest.read_text(), "original")

    def test_selective_retirement_keeps_foreign_containers_and_removes_only_unused_settings(self):
        self.container("newt")
        self.container("beszel-agent", running=False)
        self.container("glances-agent")
        self.container("node-exporter")
        self.container("docker-api", "foreign")
        private(self.manifest, "original")
        private(self.settings, 'NEWT_ID="id"\nNEWT_SECRET="fixture"\nBESZEL_AGENT_KEY="fixture"\n'
                               'GLANCES_PORT="61208"\nNODE_EXPORTER_PORT="1"\n')
        selected = ["newt", "beszel-agent", "docker-api", "glances-agent"]
        self.assertEqual(self.deploy(remove=selected, apply=False)["services"], ["beszel-agent", "glances-agent", "newt"])
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            self.deploy(remove=selected, previous_digest=digest("stale"))
        self.run.assert_not_called()
        self.deploy(remove=selected, previous_digest=digest("original"), compose="remaining")
        self.assertEqual(self.settings.read_text(), 'NODE_EXPORTER_PORT="1"\n')
        self.assertEqual(self.manifest.read_text(), "remaining")
        self.deploy(remove=["node-exporter"], previous_digest=digest("remaining"), compose=None)
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.docker_actions("rm"), [["rm", "--force", name + "-id"]
                                                    for name in ("beszel-agent", "glances-agent", "newt", "node-exporter")])

    def test_retirement_rejects_untrusted_settings_before_removing_services_or_files(self):
        self.container("node-exporter")
        private(self.manifest, "original")
        private(self.settings, 'NODE_EXPORTER_PORT="9100"\n').chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.deploy(remove=["node-exporter"], previous_digest=digest("original"), compose="remaining")
        self.assertFalse(self.docker_actions("rm"))
        self.assertEqual(self.manifest.read_text(), "original")
        self.settings.chmod(0o600)
        self.deploy(remove=["node-exporter"], previous_digest=digest("original"), compose="remaining")
        self.assertNotIn("NODE_EXPORTER_PORT", self.settings.read_text())

    def test_retirement_preserves_changes_made_while_docker_removes_containers(self):
        private(self.manifest, "original")
        self.container("newt")

        def edit_settings(args, **kwargs):
            private(self.settings, 'HOSTNAME="operator"\n')
            return self.docker(args, **kwargs)

        self.run.side_effect = edit_settings
        with self.assertRaisesRegex(ValueError, "changed during removal"):
            self.deploy(remove=["newt"], previous_digest=digest("original"), compose=None)
        self.assertEqual(self.manifest.read_text(), "original")
        self.assertEqual(self.settings.read_text(), 'HOSTNAME="operator"\n')

    def test_first_monitoring_install_records_only_the_detected_docker_socket_group(self):
        for path in (self.home / "missing", private(self.home / "regular", "fixture")):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Unix socket"):
                host.docker_socket_group(path)
        socket = Mock()
        socket.stat.return_value = Mock(st_mode=0o140660, st_gid=42)
        self.assertEqual(host.docker_socket_group(socket), "42")
        manifest = "group_add: [${DOCKER_SOCKET_GID}]"
        request = {"baseline_selected": ["beszel-proxy"], "compose": manifest,
                   "baseline_values": {}, "previous_digest": digest("")}
        with patch.object(host, "docker_socket_group", return_value="42"):
            self.assertEqual(self.deploy(**request)["status"], "running")
        self.assertIn('DOCKER_SOCKET_GID="42"', self.settings.read_text())
        self.assertNotIn("42", self.manifest.read_text())

    def test_oversized_import_or_disappearing_agent_manifest_blocks_migration(self):
        request = self.migration()
        source = self.workspace / "compose.komodo.yml"
        source.write_text("x" * 262145)
        with self.assertRaisesRegex(ValueError, "256 KiB"):
            self.deploy(read=True)
        source.write_text("core-and-agent")

        def disappear(args, **kwargs):
            if "--quiet" in args:
                source.unlink()
            return self.docker(args, **kwargs)

        self.run.side_effect = disappear
        with self.assertRaisesRegex(ValueError, "agent manifest changed"):
            self.deploy(**request)
        self.assertFalse(self.docker_actions("stop", "rm", "rename"))
        self.assertEqual(self.manifest.read_text(), "before")

    def test_malformed_private_settings_block_ip_sync_without_printing_values(self):
        self.container("newt")
        private(self.manifest, "original")
        for line in ('NEWT_SECRET={"operator":"private"}', "bad-key=private", "NEWT_SECRET=private"):
            with self.subTest(line=line):
                private(self.settings, line)
                with self.assertRaisesRegex(ValueError, "baseline Compose environment") as error:
                    self.deploy(sync_ip="192.168.10.17")
                self.assertNotIn("operator", str(error.exception))
                self.assertEqual(self.settings.read_text(), line)
        self.run.assert_not_called()

    def test_operator_edit_during_validation_does_not_get_overwritten_by_ip_sync(self):
        private(self.manifest, "existing")
        private(self.settings, 'HOST_IP="192.168.10.3"\n')
        self.container("newt")

        def change_during_validation(args, **kwargs):
            if "--quiet" in args:
                self.settings.write_text('NEWT_SECRET="changed"\n')
            return self.docker(args, **kwargs)

        self.run.side_effect = change_during_validation
        with self.assertRaisesRegex(ValueError, "changed during preparation"):
            self.deploy(sync_ip="192.168.10.17")
        self.assertEqual(self.settings.read_text(), 'NEWT_SECRET="changed"\n')
        self.assertFalse(self.up)

    def test_ip_sync_does_not_restart_the_service_when_its_manifest_changes_during_validation(self):
        private(self.manifest, "existing")
        self.container("newt")

        def change_manifest(args, **kwargs):
            if "--quiet" in args:
                self.manifest.write_text("changed by operator")
            return self.docker(args, **kwargs)

        self.run.side_effect = change_manifest
        with self.assertRaisesRegex(ValueError, "baseline changed during preparation"):
            self.deploy(sync_ip="192.168.10.17")
        self.assertEqual(self.manifest.read_text(), "changed by operator")
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.up)

    def test_foreign_or_untrusted_baseline_is_not_replaced(self):
        self.container("newt", "network")
        private(self.manifest, "existing")
        self.assertEqual(self.deploy(read=True)["conflicts"], ["newt"])
        self.assertEqual(self.deploy(baseline_selected=["newt"])["status"], "blocked")
        with self.assertRaisesRegex(ValueError, "valid baseline"):
            self.deploy(baseline_selected=["unknown"])
        self.manifest.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.deploy(read=True)
        private(self.manifest, "x" * (262144 + 1))
        with self.assertRaisesRegex(ValueError, "256 KiB"):
            self.deploy(read=True)
        self.run.assert_not_called()

    def test_ip_sync_redeploys_only_running_services_and_preserves_escaped_settings(self):
        address = "192.168.10.17"
        self.assertEqual(self.deploy(sync_ip=address), {})
        private(self.manifest, "services: {}\n")
        private(self.settings, 'NEWT_SECRET="a$$b"\nONBOARDRR_HOME="obsolete"\nHOST_IP="192.168.10.3"\n')
        self.container("node-exporter", running=False)
        self.assertEqual(self.deploy(sync_ip=address), {})
        self.container("newt")
        with self.assertRaisesRegex(ValueError, "private IPv4"):
            self.deploy(sync_ip="8.8.8.8")
        result = self.deploy(sync_ip=address)
        self.assertEqual(result["baseline_ip_sync"], {"address": address, "services": ["newt"]})
        self.assertEqual(self.up[0][-1], "newt")
        self.assertNotIn("node-exporter", self.up[0])
        self.assertIn('NEWT_SECRET="a$$b"', self.settings.read_text())
        self.assertIn(f'HOST_IP="{address}"', self.settings.read_text())
        self.assertNotIn("ONBOARDRR_HOME", self.settings.read_text())
        self.assertNotIn("a$b", str(result))
        self.assertEqual(self.networks, {"lab"})

    def migration(self):
        private(self.manifest, "before")
        private(self.settings, 'HOSTNAME="lab"\n')
        self.container("newt")
        self.container("komodo-agent", "komodo", filename="compose.komodo.yml")
        self.container("openbao-agent-compose", "secrets", running=False, filename="compose.openbao.yml")
        private(self.workspace / "compose.komodo.yml", "core-and-agent")
        private(self.workspace / "compose.openbao.yml", "agent-only")
        return {
            "previous_digest": digest("before"), "compose": "after", "baseline_values": {},
            "baseline_selected": ["komodo-agent", "newt", "openbao-agent-compose"],
            "source_changes": {
                "komodo": {"digest": digest("core-and-agent"), "compose": "core-only"},
                "secrets": {"digest": digest("agent-only"), "compose": None},
            },
        }

    def test_edit_during_startup_preserves_operator_changes_and_removes_only_the_new_container(self):
        request = self.migration()
        source = self.workspace / "compose.komodo.yml"

        def change_during_up(args, **kwargs):
            if "up" in args and "komodo-agent" in args:
                self.container("komodo-agent")
                self.rows[-1]["id"] = "replacement-id"
                source.write_text("operator edit")
            return self.docker(args, **kwargs)

        self.run.side_effect = change_during_up
        with self.assertRaisesRegex(ValueError, "were restored"):
            self.deploy(**request)
        self.assertEqual(source.read_text(), "operator edit")
        self.assertEqual(self.manifest.read_text(), "before")
        self.assertEqual(self.docker_actions("rm"), [["rm", "--force", "replacement-id"]])
        self.assertEqual(self.docker_actions("start"), [["start", "komodo-agent-id"]])

    def test_successful_migration_backs_up_sources_and_retires_only_selected_agent_ids(self):
        result = self.deploy(**self.migration())
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.manifest.read_text(), "after")
        self.assertEqual((self.workspace / "compose.komodo.yml").read_text(), "core-only")
        self.assertFalse((self.workspace / "compose.openbao.yml").exists())
        self.assertEqual((self.workspace / ".compose.openbao.yml.before-baseline").read_text(), "agent-only")
        self.assertEqual(self.docker_actions("stop", "rm"), [
            ["stop", "komodo-agent-id"], ["rm", "komodo-agent-id"], ["rm", "openbao-agent-compose-id"],
        ])

    def test_partial_migration_leaves_unselected_and_unmanaged_services_untouched(self):
        request = self.migration()
        request["baseline_selected"].remove("openbao-agent-compose")
        del request["source_changes"]["secrets"]
        self.rows.append({"id": "manual", "name": "/manual", "labels": None, "running": True})
        self.assertEqual(self.deploy(**request)["status"], "running")
        self.assertEqual(self.docker_actions("rename", "stop", "rm"), [
            ["rename", "komodo-agent-id", "komodo-agent-before-baseline"],
            ["stop", "komodo-agent-id"], ["rm", "komodo-agent-id"],
        ])
        self.assertEqual((self.workspace / "compose.openbao.yml").read_text(), "agent-only")
        self.assertFalse((self.workspace / ".compose.openbao.yml.before-baseline").exists())

    def test_backup_created_during_startup_must_match_the_manifest_before_it_is_removed(self):
        request = self.migration()
        backup = self.workspace / ".compose.openbao.yml.before-baseline"

        def claim_backup(args, **kwargs):
            if "up" in args and "komodo-agent" in args:
                private(backup, "different generation")
            return self.docker(args, **kwargs)

        self.run.side_effect = claim_backup
        with self.assertRaisesRegex(ValueError, "were restored"):
            self.deploy(**request)
        self.assertEqual(backup.read_text(), "different generation")
        self.assertEqual((self.workspace / "compose.openbao.yml").read_text(), "agent-only")
        self.assertEqual((self.workspace / "compose.komodo.yml").read_text(), "core-and-agent")
        self.assertFalse(self.docker_actions("rm"))
        self.run.side_effect = self.docker
        private(backup, "agent-only")
        self.assertEqual(self.deploy(**request)["status"], "running")
        self.assertEqual(backup.read_text(), "agent-only")
        self.assertFalse((self.workspace / "compose.openbao.yml").exists())

    def test_late_migration_failure_restores_agent_files_and_previous_running_state(self):
        request = self.migration()
        write = host.atomic_file

        def fail_final_source(path, contents):
            if path.name == "compose.openbao.yml" and contents is None:
                raise OSError("second write failed")
            write(path, contents)

        with (patch.object(host, "atomic_file", side_effect=fail_final_source),
              self.assertRaisesRegex(ValueError, "were restored")):
            self.deploy(**request)
        self.assertEqual(self.manifest.read_text(), "before")
        self.assertEqual(self.settings.read_text(), 'HOSTNAME="lab"\n')
        self.assertEqual((self.workspace / "compose.komodo.yml").read_text(), "core-and-agent")
        self.assertEqual((self.workspace / "compose.openbao.yml").read_text(), "agent-only")
        self.assertEqual(self.up[-1][-1], "newt")
        self.assertEqual(self.docker_actions("start", "rm"), [["start", "komodo-agent-id"]])

    def test_partial_rollback_keeps_an_operator_edit_to_an_already_migrated_agent(self):
        request = self.migration()
        source = self.workspace / "compose.komodo.yml"
        write = host.atomic_file

        def edit_first_and_fail_second(path, contents):
            if path.name == "compose.openbao.yml" and contents is None:
                source.write_text("updated core")
                raise OSError("second write failed")
            write(path, contents)

        with (patch.object(host, "atomic_file", side_effect=edit_first_and_fail_second),
              self.assertRaisesRegex(ValueError, "could not fully restore")):
            self.deploy(**request)
        self.assertEqual(source.read_text(), "updated core")
        self.assertEqual((self.workspace / ".compose.komodo.yml.before-baseline").read_text(), "core-and-agent")
        self.assertEqual(self.docker_actions("start"), [["start", "komodo-agent-id"]])

    def test_migration_refuses_changed_sources_or_conflicting_backup_before_stopping_agents(self):
        request = self.migration()
        source = self.workspace / "compose.komodo.yml"
        source.unlink()
        self.assertEqual(self.deploy(**request)["status"], "blocked")
        for contents in ("modified", "core-and-agent"):
            private(source, contents)
            if contents == "core-and-agent":
                private(self.workspace / ".compose.komodo.yml.before-baseline", "previous")
            with self.subTest(contents=contents), self.assertRaisesRegex(ValueError, "agent manifest|backup"):
                self.deploy(**request)
        self.assertFalse(self.docker_actions("rename", "stop", "rm"))
        self.assertEqual(self.manifest.read_text(), "before")

    def test_partial_rollback_does_not_report_restoration_when_the_old_service_will_not_start(self):
        request = self.migration()
        self.failed.add("start")
        with (patch.object(host, "write_file", side_effect=OSError("cannot write backup")),
              self.assertRaisesRegex(ValueError, "could not fully restore")):
            self.deploy(**request)
        self.assertEqual(self.manifest.read_text(), "before")
        self.assertFalse(self.docker_actions("rm"))

    def test_failed_start_does_not_revert_concurrent_operator_edits(self):
        request = self.migration()

        def change_during_up(args, **kwargs):
            if "up" in args and "komodo-agent" in args:
                self.settings.write_text('OPERATOR="changed"\n')
                raise subprocess.CalledProcessError(1, args)
            return self.docker(args, **kwargs)

        self.run.side_effect = change_during_up
        with self.assertRaisesRegex(ValueError, "could not fully restore"):
            self.deploy(**request)
        self.assertEqual(self.settings.read_text(), 'OPERATOR="changed"\n')
        self.assertEqual(self.manifest.read_text(), "before")
        self.assertEqual(self.docker_actions("start"), [["start", "komodo-agent-id"]])
        self.assertFalse(self.up)

    def test_failure_to_restore_settings_does_not_leave_the_previous_agents_stopped(self):
        request = self.migration()
        write = host.atomic_file

        def fail_settings_restore(path, contents):
            if path == self.settings and contents == 'HOSTNAME="lab"\n':
                raise OSError("read-only storage")
            write(path, contents)

        self.failed.add("up")
        with (patch.object(host, "atomic_file", side_effect=fail_settings_restore),
              self.assertRaisesRegex(ValueError, "could not fully restore")):
            self.deploy(**request)
        self.assertEqual(self.docker_actions("start"), [["start", "komodo-agent-id"]])
        self.assertEqual(self.manifest.read_text(), "before")
        self.assertEqual(len(self.up), 1)


class PeripheryRemovalTest(HostDeploymentTest):
    def setUp(self):
        super().setUp()
        self.manifest = private(self.workspace / "compose.baseline.yml", "agent-only")
        self.settings = private(self.platform / "baseline.env", 'HOSTNAME="lab"\n')
        self.request = {"name": "lab", "stack": "baseline", "periphery": True, "project": "baseline",
                        "container": "periphery-id", "digests": {"baseline": digest("agent-only")},
                        "apply": True, "compose": None}
        self.agent = {
            "Name": "/komodo-agent", "Id": "periphery-id",
            "Config": {"Image": "ghcr.io/moghtech/komodo-periphery:2.1.3", "Env": ["PERIPHERY_ROOT_DIRECTORY=/data"],
                       "Labels": {"com.docker.compose.project": "baseline", "com.docker.compose.service": "komodo-agent",
                                  "com.docker.compose.project.config_files": str(self.manifest)}},
            "Mounts": [{"Type": "volume", "Name": "lab_periphery_data", "Destination": "/data"}],
        }

    def remove(self):
        self.output.side_effect = ["periphery-id", "periphery-id", json.dumps([self.agent]), "", ""]
        return host.deploy(self.request)

    def test_removal_fails_closed_for_ambiguous_containers_or_oversized_manifest(self):
        self.output.side_effect = ["periphery-id", "foreign-id"]
        with self.assertRaisesRegex(ValueError, "Several containers"):
            host.deploy(self.request)
        labels = self.agent["Config"]["Labels"]
        labels["com.docker.compose.oneoff"] = "True"
        with self.assertRaisesRegex(ValueError, "not a managed"):
            self.remove()
        del labels["com.docker.compose.oneoff"]
        self.manifest.write_bytes(b"X" * (262144 + 1))
        with self.assertRaisesRegex(ValueError, "256 KiB"):
            self.remove()
        self.run.assert_not_called()

    def test_final_agent_preflights_the_private_environment_before_removing_anything(self):
        self.settings.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.remove()
        self.run.assert_not_called()
        self.assertEqual(self.manifest.read_text(), "agent-only")
        self.settings.chmod(0o600)
        self.assertEqual(self.remove()["status"], "removed")
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.manifest.exists())

    def test_resume_final_agent_cleanup_without_recreating_missing_files_or_containers(self):
        self.settings.unlink()
        self.output.side_effect = ["", "", "", ""]
        result = host.deploy({**self.request, "container": None})
        self.assertEqual(result["status"], "removed")
        self.run.assert_not_called()
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.settings.exists())

    def test_final_agent_preserves_private_settings_changed_while_removing_the_container(self):
        self.run.side_effect = lambda *a, **k: self.settings.write_text('OPERATOR="changed"\n')
        with self.assertRaisesRegex(ValueError, "changed during removal"):
            self.remove()
        self.assertEqual(self.settings.read_text(), 'OPERATOR="changed"\n')
        self.assertEqual(self.manifest.read_text(), "agent-only")

    def test_final_agent_preserves_both_files_when_the_manifest_changes_during_removal(self):
        self.run.side_effect = lambda *a, **k: self.manifest.write_text("agent-and-new-service")
        with self.assertRaisesRegex(ValueError, "manifest changed during removal"):
            self.remove()
        self.assertEqual(self.manifest.read_text(), "agent-and-new-service")
        self.assertEqual(self.settings.read_text(), 'HOSTNAME="lab"\n')


class TopologyInputTest(HostDeploymentTest):
    def missing(self, services):
        return host.topology_prerequisites({"services": services}, {}, False, "docker", {"HOSTNAME": "lab"})

    def test_handoff_requires_private_directories_and_an_exact_read_only_passwd(self):
        service = topologies.load_template("platform-handoff")["services"]["platform-handoff"]
        services = {"platform-handoff": service}
        mounts = {mount["target"]: mount for mount in service["volumes"]}
        for name in ("identity", "controller"):
            directory = self.home / name
            directory.mkdir(mode=0o700)
            mounts[f"/{name}"]["source"] = str(directory)
        passwd = private(self.home / "controller/passwd", "wrong account\n")
        mounts["/etc/passwd"]["source"] = str(passwd)
        for path in self.missing(services):
            if path != str(passwd):
                private(Path(path), "fixture")
        self.assertEqual(self.missing(services), [str(passwd)])
        passwd.write_text("controller:x:1000:1000::/tmp:/bin/false\n")
        self.assertEqual(self.missing(services), [])
        mounts["/identity"]["read_only"] = False
        self.assertTrue(self.missing(services))
        mounts["/identity"]["read_only"] = True
        for name in ("controller", "identity"):
            with self.subTest(name=name):
                (self.home / name).chmod(0o755)
                self.assertTrue(self.missing(services))
                (self.home / name).chmod(0o700)
        mounts["/identity"]["type"] = "volume"
        self.assertTrue(self.missing(services))
        service["volumes"].remove(mounts["/identity"])
        self.assertTrue(self.missing(services))

    def test_pangolin_fence_requires_trusted_endpoint_records_and_readiness(self):
        runtime = self.home / "runtime"
        self.enterContext(patch.object(host, "PANGOLIN_FENCE_RUNTIME", runtime))
        mac = "02:00:00:00:00:11"
        services = {
            "pangolin-gerbil": {"networks": {"default": {"mac_address": mac}}},
            "pangolin-traefik": {"environment": {"PANGOLIN_FENCE_RUNTIME_DIR": str(runtime)}},
        }
        marker = private(runtime / "direct-endpoints", "corrupt")
        stat = Mock(st_mode=0o100644, st_uid=0)
        with patch.object(Path, "lstat", return_value=stat):
            self.assertIn(f"valid root-owned {marker}", self.missing(services))
            marker.write_text(json.dumps({"pangolin-gerbil": mac}))
            stat.st_mode = 0o100666
            self.assertIn(f"valid root-owned {marker}", self.missing(services))
            stat.st_mode = 0o100644
            ready = runtime / "fence-ready"
            self.assertEqual(self.missing(services), [str(ready)])
            ready.touch()
            self.assertEqual(self.missing(services), [str(ready)])
            services["pangolin-gerbil"]["environment"] = services["pangolin-traefik"]["environment"]
            self.assertEqual(self.missing(services), [])

    def test_oidc_preflight_blocks_if_the_bridge_cannot_be_verified(self):
        network = {"name": "standby", "internal": False}
        model = {"services": {"standby-oidc": {"environment": {}}}, "networks": {"default": network}}
        blocker = ["matching internal Docker bridge for standby OIDC"]
        self.assertEqual(host.topology_prerequisites(model, {}, True, "docker", {}), blocker)
        self.run.assert_not_called()
        network["internal"] = True
        self.assertEqual(host.topology_prerequisites(model, {}, True, "docker", {}), blocker)
        self.networks.add("standby")  # The network exists, but inspection returned no description.
        self.assertEqual(host.topology_prerequisites(model, {}, True, "docker", {}), blocker)

    def test_raft_needs_its_configuration_even_if_the_bind_directories_exist(self):
        for name in ("config", "data"):
            (self.home / name).mkdir()
        mounts = [{"type": "bind", "source": str(self.home / name), "target": f"/openbao/{name}"}
                  for name in ("config", "data")]
        services = {"openbao-raft": {"volumes": mounts}}
        path = self.home / "config/raft.hcl"
        self.assertEqual(self.missing(services), [str(path)])
        private(path, "fixture")
        self.assertEqual(self.missing(services), [])

    def test_standby_probe_requires_a_private_read_only_enrollment(self):
        directory = self.home / "standby"
        mount = {"type": "bind", "source": str(directory), "target": str(directory), "read_only": True}
        services = {"standby-admission": {"volumes": [mount]}}
        directory.mkdir(mode=0o700)
        names = ("admission_gate.py", "failover_authority.py", "standby-gate.json")
        self.assertEqual(self.missing(services), sorted(str(directory / name) for name in names))
        for name in names:
            private(directory / name, "fixture")
        self.assertEqual(self.missing(services), [])
        alias = self.home / "alias"
        alias.symlink_to(directory)
        for path, read_only, mode in ((alias, True, 0o700), (directory, False, 0o700), (directory, True, 0o755)):
            with self.subTest(path=path, read_only=read_only, mode=mode):
                directory.chmod(mode)
                mount.update(source=str(path), target=str(path), read_only=read_only)
                self.assertTrue(self.missing(services))

    def test_admission_probes_cannot_skip_enrollment_by_omitting_or_substituting_a_bind(self):
        for name in ("standby-admission", "authentik-admission"):
            for volumes in ([], [{"type": "volume", "source": "other", "target": "/admission"}],
                            [{"type": "bind", "source": str(self.home), "target": "/other", "read_only": True}]):
                with self.subTest(name=name, volumes=volumes):
                    self.assertEqual(self.missing({name: {"volumes": volumes}}),
                                     [f"private enrollment bind for {name}"])

    def test_authentik_probe_requires_three_distinct_https_voters_and_valid_private_files(self):
        directory = self.home / "authority"
        self.assertFalse(host.check_authentik_admission(directory, "lab"))
        directory.mkdir(mode=0o700)
        mount = {"type": "bind", "source": str(directory), "target": "/admission", "read_only": True}
        services = {"authentik-admission": {"volumes": [mount]}}
        self.assertTrue(self.missing(services))
        for name in ("admission_gate.py", "failover_authority.py", "ca.pem", "certificate.pem", "key.pem", "password"):
            private(directory / name, "fixture")
        private(directory / "generation.json", '{"node":"lab","generation":1}')
        config = private(directory / "authentik.json", "invalid")
        self.assertTrue(self.missing(services))
        settings = {"node": "lab", "authority_key": "/homelab/failover/authentik",
                    "listen_address": "0.0.0.0", "listen_port": 8080, "username": "authority-reader",
                    "ca": "/admission/ca.pem", "cert": "/admission/certificate.pem",
                    "key": "/admission/key.pem", "password_file": "/admission/password",
                    "generation_file": "/admission/generation.json", "cluster_id": "123"}
        settings["endpoints"] = ["https://a", "https://b:2379"]
        config.write_text(json.dumps(settings))
        self.assertTrue(self.missing(services))
        for third in ("https://", "https://a:bad", "https://A:443/", "https://b.:2379", "https://reader@voter",
                      "https://bad host", "https://a:0", None):
            with self.subTest(third=third):
                settings["endpoints"] = ["https://a", "https://b:2379", third]
                config.write_text(json.dumps(settings))
                self.assertTrue(self.missing(services))
        settings["endpoints"] = ["https://a", "https://b:2379", "https://[fd00::1]:2379"]
        config.write_text(json.dumps(settings))
        self.assertFalse(self.missing(services))
        directory.chmod(0o755)
        self.assertTrue(self.missing(services))
        directory.chmod(0o700)
        mount["read_only"] = False
        self.assertTrue(self.missing(services))


class TopologyDeploymentTest(HostDeploymentTest):
    def setUp(self):
        super().setUp()
        self.target = self.workspace / "compose.lab-app.yml"
        self.settings = self.platform / "lab-app.env"
        self.project = {"name": "lab-app", "services": ["worker"], "compose": "services: {worker: {image: app:2}}",
                        "required": ["KEY"]}
        self.request = {"name": "lab", "stack": "authentik", "topology": "authentik-ha", "kuma_tcp": {},
                        "projects": [self.project], "assets": {}, "apply": True, "stage_only": False, "adopt": False}
        self.model = {"services": {"worker": {}}, "networks": {"default": {"external": True, "name": "lab"}}}
        self.models["lab-app"] = self.model
        self.config = private(self.bao / "compose/cache/config.env", 'KEY="fixture-secret"\n')

    def test_unready_deployment_retains_only_environment_references_and_retries_the_same_project(self):
        specific = private(self.bao / "compose/cache/lab-app.env", "OTHER=fixture\n")
        old = private(self.home / ".config/docker/compose-openbao/cache/authentik-ha.env", "ROLE=fixture\n")
        self.request["assets"]["worker.cfg"] = "local config"
        self.failed.add("up")
        result = host.deploy(self.request)
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["blockers"])
        self.assertNotIn("untrusted diagnostic", str(result))
        self.assertEqual(self.target.read_text(), self.project["compose"])
        self.assertEqual((self.platform / "assets/worker.cfg").read_text(), "local config")
        settings = self.settings.read_text()
        self.assertNotIn("fixture-secret", settings)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.networks, {"lab"})
        self.failed.clear()
        self.assertEqual(host.deploy(self.request)["status"], "running")
        self.assertEqual(self.up[0], self.up[1])
        self.assertEqual([value for flag, value in zip(self.up[0], self.up[0][1:]) if flag == "--env-file"],
                         list(map(str, [self.config, old, specific])))
        self.assertEqual(sum(call[1] == "create" for call in self.docker_actions("network")), 1)

    def test_missing_openbao_inputs_and_dependencies_prevent_any_project_writes(self):
        self.config.write_text("KEY=''\n")
        blocked = host.deploy(self.request)
        self.assertEqual(blocked["blockers"], ["The OpenBao Compose environment needs: KEY."])
        self.config.write_text("KEY=valid\n")
        self.model["networks"]["default"]["name"] = "shared"
        self.model["volumes"] = {"storage": {"external": True, "name": "persistent"}}
        self.failed.add("persistent")
        self.model["services"]["worker"]["devices"] = [{"source": str(self.home / "missing")}]
        blocked = host.deploy(self.request)
        self.assertIn("Docker volume persistent", blocked["projects"][0]["missing_inputs"])
        self.assertIn("Prepare the existing external network shared.", blocked["blockers"])
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.up)
        self.networks.add("shared")
        self.failed.clear()
        (self.home / "missing").touch()
        self.model["volumes"]["managed"] = {"name": "local"}
        self.model["services"]["worker"]["volumes"] = [{"type": "volume", "source": "managed", "target": "/data"}]
        self.run.reset_mock()
        self.assertEqual(host.deploy(self.request)["status"], "running")
        self.assertEqual(self.docker_actions("volume"), [["volume", "inspect", "persistent"]])

    def test_empty_project_value_cannot_fall_back_to_a_secret_from_an_earlier_env_file(self):
        private(self.bao / "compose/cache/lab-app.env", 'KEY=""\n')
        report = host.deploy(self.request)
        self.assertIn("The OpenBao Compose environment needs: KEY.", report["blockers"])
        self.assertNotIn("fixture-secret", str(report))
        self.assertFalse(self.target.exists())
        self.assertFalse(self.up)

    def test_explicit_adoption_refuses_a_backup_for_a_different_manifest(self):
        private(self.target, "operator manifest")
        backup = private(self.workspace / ".compose.lab-app.yml.before-topology", "older deployment")
        self.request["adopt"] = True
        self.assertTrue(host.deploy({**self.request, "apply": False})["blockers"])
        blocked = host.deploy(self.request)
        self.assertTrue(blocked["blockers"])
        self.assertEqual(self.target.read_text(), "operator manifest")
        self.assertEqual(backup.read_text(), "older deployment")
        self.assertFalse(self.up)
        backup.write_text(self.target.read_text())
        self.assertEqual(host.deploy(self.request)["status"], "running")
        self.assertEqual(backup.read_text(), "operator manifest")

    def test_explicit_adoption_saves_the_previous_manifest_without_taking_over_other_topologies(self):
        private(self.target, "operator manifest")
        self.assertIn("adopt", host.deploy(self.request)["blockers"][0])
        self.request["adopt"] = True
        private(self.settings, 'ONBOARDRR_TOPOLOGY="other"\n')
        self.assertIn("another platform topology", host.deploy(self.request)["blockers"][0])
        self.assertEqual(self.target.read_text(), "operator manifest")
        self.settings.unlink()
        self.assertEqual(host.deploy(self.request)["status"], "running")
        self.assertEqual((self.workspace / ".compose.lab-app.yml.before-topology").read_text(), "operator manifest")
        self.assertEqual(self.target.read_text(), self.project["compose"])

    def test_adoption_rechecks_the_backup_after_compose_validation(self):
        private(self.target, "operator manifest")
        backup = private(self.workspace / ".compose.lab-app.yml.before-topology", "operator manifest")

        def changed(*args):
            backup.write_text("different deployment")
            return []

        with (patch.object(host, "topology_prerequisites", side_effect=changed),
              self.assertRaisesRegex(ValueError, "adoption backup changed")):
            host.deploy({**self.request, "adopt": True})
        self.assertEqual(self.target.read_text(), "operator manifest")
        self.assertEqual(backup.read_text(), "different deployment")
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.up)

    def test_concurrent_operator_edit_prevents_writes_and_stale_ownership_replacement(self):
        def changed(*args):
            private(self.target, "operator edit")
            return []

        with (patch.object(host, "topology_prerequisites", side_effect=changed),
              self.assertRaisesRegex(ValueError, "changed during preparation")):
            host.deploy(self.request)
        self.assertEqual(self.target.read_text(), "operator edit")
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.up)

    def test_failed_settings_write_restores_both_previous_files(self):
        old = 'ONBOARDRR_TOPOLOGY="authentik-ha"\n'
        private(self.target, "previous")
        private(self.settings, old)
        write = host.atomic_file

        def fail_settings(path, contents):
            if path == self.settings and contents != old:
                raise OSError("storage full")
            write(path, contents)

        with patch.object(host, "atomic_file", side_effect=fail_settings), self.assertRaises(OSError):
            host.deploy(self.request)
        self.assertEqual(self.target.read_text(), "previous")
        self.assertEqual(self.settings.read_text(), old)
        self.assertFalse(self.up)

    def test_topology_rollback_preserves_an_operator_edit_during_a_failed_settings_write(self):
        old = 'ONBOARDRR_TOPOLOGY="authentik-ha"\n'
        private(self.target, "previous")
        private(self.settings, old)
        write = host.atomic_file

        def fail_settings(path, contents):
            if path == self.settings and contents != old:
                self.target.write_text("operator edit")
                raise OSError("storage full")
            write(path, contents)

        with patch.object(host, "atomic_file", side_effect=fail_settings), self.assertRaisesRegex(
            ValueError, "Could not fully restore"
        ):
            host.deploy(self.request)
        self.assertEqual(self.target.read_text(), "operator edit")
        self.assertEqual(self.settings.read_text(), old)
        self.assertFalse(self.up)

    def test_invalid_asset_paths_and_mismatched_composed_services_are_rejected(self):
        for options in ({"assets": {"../override.cfg": ""}}, {"topology": "../role"},
                        {"projects": [dict(self.project, name="nested/path")]}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "Invalid platform"):
                host.deploy({**self.request, **options})
        self.run.assert_not_called()
        self.model["services"].clear()
        with self.assertRaisesRegex(ValueError, "different platform service"):
            host.deploy(self.request)
        self.assertFalse(self.target.exists())

    def test_asset_conflicts_and_rejected_compose_models_leave_private_files_untouched(self):
        self.request["assets"]["worker.cfg"] = "generated"
        asset = private(self.platform / "assets/worker.cfg", "operator")
        with self.assertRaisesRegex(ValueError, "existing platform asset"):
            host.deploy(self.request)
        self.assertEqual(asset.read_text(), "operator")
        self.request["assets"].clear()
        self.run.side_effect = [subprocess.CompletedProcess([], 0, "KEY=fixture-secret", ""),
                                subprocess.CompletedProcess([], 1, "", "private diagnostic")]
        blocked = host.deploy(self.request)
        self.assertIn("rejected the topology", blocked["blockers"][0])
        self.assertNotIn("private diagnostic", str(blocked))
        self.assertNotIn("fixture-secret", str(blocked))
        self.assertFalse(self.settings.exists())
        self.assertFalse(self.target.exists())

    def test_failover_voter_requires_nonempty_private_tls_material_and_writes_no_keys(self):
        tls = self.home / "voter"
        tls.mkdir()
        bind = {"type": "bind", "source": str(tls), "target": "/tls"}
        model = {"services": {"failover-etcd": {"volumes": [bind]}}}
        missing = host.topology_prerequisites(model, {}, False, "docker", {})
        self.assertEqual(len(missing), 8)
        for path in missing:
            self.assertEqual(Path(path).parent, tls)
            private(Path(path), "fixture")
        (tls / "health.key").write_text("")
        self.assertEqual(host.topology_prerequisites(model, {}, False, "docker", {}), [str(tls / "health.key")])
        (tls / "health.key").chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            host.topology_prerequisites(model, {}, False, "docker", {})

    def test_raft_bootstrap_overrides_regular_cache_without_duplicate_project_entries(self):
        default = private(self.bao / "compose/cache/openbao-raft.env", "HOST=lab\n")
        bootstrap = private(self.bao / "bootstrap/openbao-raft.env", "KEY=bootstrap\n")
        files = host.topology_environment(self.home, "lab", "openbao", "openbao-raft", "openbao-raft")
        self.assertEqual(files, [self.config, default, bootstrap])


class PlatformInstallationTest(HostDeploymentTest):
    """Run the packaged templates through both ends of the SSH protocol."""

    def setUp(self):
        super().setUp()
        self.device = {"name": "lab", "profile": controller.PROFILE}
        self.prepare = Mock()
        self.statuses = []
        self.kuma = {"HOST_IP": "192.0.2.15", "DOCKER_API_PORT": "2375"}
        self.enterContext(patch.object(controller, "device_lock"))
        self.enterContext(patch.object(controller, "target_architecture", return_value="arm64"))
        self.enterContext(patch.object(controller, "kuma_tcp_values", return_value=self.kuma))
        self.observations = self.enterContext(patch.object(controller, "deployment_observations"))
        self.images = self.enterContext(patch.object(controller, "resolve_deployment_images", side_effect=self.resolve))
        ssh = self.enterContext(patch.object(controller, "ssh"))
        ssh.script.side_effect = self.script
        self.enterContext(patch.object(host, "sleep"))

    def script(self, client, script, data, **kwargs):
        self.assertEqual(script, "platform_stack.py")
        self.assertEqual(kwargs["entware"], self.device["profile"] == controller.NAS_PROFILE)
        try:
            return json.dumps(host.deploy(json.loads(data)))
        except ValueError as error:
            return json.dumps({"error": str(error)})

    def resolve(self, model, architecture, name, **kwargs):
        for service, definition in model["services"].items():
            definition["image"] = f"registry.example/{service}:2.1.3"
        return {}

    def docker(self, args, **kwargs):
        if "--environment" in args:
            keys = set(controller.REQUIRED_VARIABLE.findall(kwargs["input"]))
            return subprocess.CompletedProcess(args, 0, "\n".join(f"{key}=fixture" for key in keys), "")
        if args[1] == "exec":
            return subprocess.CompletedProcess(args, 2, json.dumps(self.statuses.pop(0)), "")
        return super().docker(args, **kwargs)

    def install(self, stack, apply=True):
        return controller.install_stack(self.home / "db", self.device, stack, "key.pub", "known_hosts",
                                        apply=apply, prepare_agent=self.prepare)

    def test_custom_komodo_settings_prevent_replacing_the_standalone_agent_manifest(self):
        private(self.bao / "komodo/rendered/core.config.toml", "fixture")
        previous = json.dumps({"name": "komodo", "services": {
            "komodo-agent": {"environment": {"PERIPHERY_CONNECT_AS": "lab"}},
        }})
        manifest = private(self.workspace / "compose.komodo.yml", previous)
        settings = private(self.platform / "komodo.env", "OPERATOR=custom\n")
        with self.assertRaisesRegex(ValueError, "existing komodo local Compose environment"):
            self.install("komodo")
        self.assertEqual(manifest.read_text(), previous)
        self.assertEqual(settings.read_text(), "OPERATOR=custom\n")
        self.assertFalse(self.up)

    def test_remote_protocol_hides_invalid_payloads_and_oversized_private_manifests(self):
        read = {"name": "lab", "stack": "openbao", "read": True}

        def execute(payload):
            with patch("sys.stdin", StringIO(payload)), patch("sys.stdout", new_callable=StringIO) as output:
                runpy.run_path(host.__file__, run_name="__main__")
                return json.loads(output.getvalue())

        self.assertEqual(execute(json.dumps(read)), {"compose": ""})
        private(self.workspace / "compose.openbao.yml", "private" * 40000)
        self.assertIn("256 KiB", execute(json.dumps(read))["error"])
        for payload in ('{"name":"private",', '{"name":"private"}', json.dumps({**read, "name": "../private"})):
            with self.subTest(payload=payload):
                result = execute(payload)
                self.assertIn("error", result)
                self.assertNotIn("private", str(result))
        self.run.assert_not_called()

    def test_komodo_probe_error_or_late_mongodb_activation_prevents_deployment(self):
        with (patch.object(host, "komodo_backend", side_effect=ValueError("Invalid database")),
              self.assertRaisesRegex(ValueError, "Invalid database")):
            self.install("komodo")
        self.prepare.assert_not_called()
        self.output.side_effect = ["", "komodo-mongodb\n"]
        self.assertIn("MongoDB", self.install("komodo")["blockers"][0])
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.up)

    def test_digest_pinned_komodo_does_not_pass_a_digest_as_the_periphery_version(self):
        def pin_digest(model, *args):
            model["services"]["komodo"]["image"] = "registry.example/komodo@sha256:" + "a" * 64
            return {}

        self.images.side_effect = pin_digest
        self.assertNotIn("periphery_version", self.install("komodo", apply=False))
        self.prepare.assert_not_called()
        self.assertFalse(self.workspace.exists())

    def test_legacy_compose_honors_an_empty_override_in_the_last_cache_file(self):
        private(self.bao / "compose/cache/config.env", "TOKEN=fixture-secret\n")
        private(self.bao / "compose/cache/authentik.env", "TOKEN=''\n# project override\n")
        self.run.side_effect = [subprocess.CompletedProcess([], 1, "", "unsupported option")]
        request = {"name": "lab", "stack": "authentik", "apply": True, "compose": "fixture", "required": ["TOKEN"]}
        self.assertEqual(host.deploy(request)["blockers"], ["The OpenBao Compose environment needs: TOKEN."])
        self.assertFalse(self.workspace.exists())

    def test_existing_ferretdb_bind_and_core_watcher_survive_network_refresh(self):
        state = private(self.home / ".config/docker/komodo/db/ferretdb/state", "previous")
        rendered = private(self.bao / "komodo/rendered/core.config.toml", "fixture")
        result = self.install("komodo")
        self.assertEqual(result["periphery_version"], "2.1.3")
        self.assertEqual(result["database"], "ferretdb")
        model = yaml.safe_load((self.workspace / "compose.komodo.yml").read_text())
        self.assertIn("${HOME}/.config/docker/komodo/db/ferretdb:/state",
                      model["services"]["komodo-ferretdb"]["volumes"])
        self.assertNotIn("ferretdb_state", model["volumes"])
        settings = self.platform / "komodo.env"
        self.assertIn(str(rendered.parent), settings.read_text())
        watcher = self.bao / "komodo/watch-core.sh"
        self.assertTrue(watcher.stat().st_size)
        self.kuma["HOST_IP"] = "192.0.2.16"
        self.install("komodo")
        self.assertIn('HOST_IP="192.0.2.16"', settings.read_text())
        self.assertEqual(state.read_text(), "previous")
        customized = settings.read_text() + "OPERATOR=custom\n"
        settings.write_text(customized)
        with self.assertRaisesRegex(ValueError, "existing komodo local Compose environment"):
            self.install("komodo")
        self.assertEqual(settings.read_text(), customized)
        self.assertEqual(len(self.up), 2)

    def test_legacy_backend_blocks_before_agent_preparation_and_late_drift_blocks_before_up(self):
        self.output.return_value = "komodo-mongodb\n"
        self.assertIn("MongoDB", self.install("komodo")["blockers"][0])
        self.prepare.assert_not_called()
        self.output.return_value = ""
        self.prepare.side_effect = lambda: private(self.home / ".config/docker/komodo/db/ferretdb/state", "late")
        with self.assertRaisesRegex(ValueError, "database changed"):
            self.install("komodo")
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.up)

    def test_offline_bootstrap_retries_local_status_and_preserves_existing_server_on_reentry(self):
        for service in ("openbao", "openbao-postgres"):
            private(self.bao / f"bootstrap/{service}.env", "BOOTSTRAP=fixture\n")
        private(self.bao / "config/bao.hcl", "fixture")
        self.observations.side_effect = HttpTransportError("offline")
        self.statuses = [{}, {"initialized": False, "sealed": True}, {"initialized": True, "sealed": True},
                         {"initialized": True, "sealed": False}]
        first = self.install("openbao")
        self.assertIn("Initialize", first["next_action"])
        self.assertEqual(self.images.call_args.kwargs["observations"], [])
        self.assertEqual(self.up[0][-2:], ["openbao-postgres", "openbao"])
        agent = self.bao / "compose.env"
        self.assertIn("URL_BAO=http://openbao:8200", agent.read_text())
        agent.write_text("URL_BAO=https://operator.example\n")
        self.assertIn("Unseal", self.install("openbao")["next_action"])
        self.assertNotIn("next_action", self.install("openbao"))
        self.assertEqual(agent.read_text(), "URL_BAO=https://operator.example\n")
        self.images.assert_called_once()
        self.prepare.assert_not_called()

    def test_pangolin_preview_and_failed_start_leave_a_retryable_manifest_on_nas(self):
        self.device["profile"] = controller.NAS_PROFILE
        self.assertIn("config.yml", self.install("pangolin", apply=False)["blockers"][0])
        private(self.home / ".config/docker/pangolin/config/config.yml", "fixture")
        self.assertEqual(self.install("pangolin", apply=False)["mode"], "check")
        self.prepare.assert_not_called()
        self.assertFalse(self.workspace.exists())
        self.failed.add("up")
        with self.assertRaisesRegex(ValueError, "could not start") as caught:
            self.install("pangolin")
        self.assertNotIn("untrusted diagnostic", str(caught.exception))
        manifest = self.workspace / "compose.pangolin.yml"
        before = manifest.read_bytes()
        self.failed.clear()
        self.assertEqual(self.install("pangolin")["status"], "running")
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(self.up[0], self.up[1])

    def test_komodo_will_not_take_over_a_foreign_project_or_replace_a_conflicting_recovery_copy(self):
        target = private(self.workspace / "compose.komodo.yml", "name: operator\n")
        with self.assertRaisesRegex(ValueError, "different Compose project"):
            self.install("komodo")
        self.assertEqual(target.read_text(), "name: operator\n")
        agent = {"environment": {"PERIPHERY_CONNECT_AS": "lab"}}
        previous = json.dumps({"name": "komodo", "services": {"komodo-agent": agent}})
        target.write_text(previous)
        backup = private(self.workspace / ".compose.komodo.periphery.previous", "first deployment")
        with self.assertRaisesRegex(ValueError, "backup .* differs"):
            self.install("komodo")
        self.assertEqual(target.read_text(), previous)
        self.assertEqual(backup.read_text(), "first deployment")
        self.assertFalse(self.up)

    def test_komodo_rechecks_manifest_ownership_after_staging_and_keeps_recovery_copy(self):
        agent = {"environment": {"PERIPHERY_CONNECT_AS": "lab"}}
        previous = json.dumps({"name": "komodo", "services": {"komodo-agent": agent}})
        target = private(self.workspace / "compose.komodo.yml", previous)
        backup = private(self.workspace / ".compose.komodo.periphery.previous", previous)
        link = os.link

        def intervene(source, pending):
            link(source, pending)
            if pending.suffix == ".replacement":
                if symlink:
                    target.unlink()
                    target.symlink_to(backup)
                else:
                    target.write_text("edited")

        for symlink, message in ((False, "manifest changed"), (True, "private")):
            with self.subTest(symlink=symlink):
                target.write_text(previous)
                with patch.object(host.os, "link", side_effect=intervene), self.assertRaisesRegex(ValueError, message):
                    self.install("komodo")
                self.assertEqual(target.is_symlink(), symlink)
                self.assertEqual(target.read_text(), previous if symlink else "edited")
                self.assertEqual(backup.read_text(), previous)
                self.assertEqual(set(self.workspace.iterdir()), {backup, target})
                self.assertFalse(self.up)

    def test_protected_komodo_needs_a_complete_bridge_inventory_before_starting(self):
        request = {"name": "lab", "stack": "komodo", "apply": False, "compose": "fixture", "required": []}
        env = "KOMODO_CORE_NETWORK=isolated\nKOMODO_FENCE_RUNTIME_DIR=/run/onboardrr-komodo"
        network = {"Driver": "bridge", "Options": {"com.docker.network.bridge.name": "komodo-ha"}}

        def deploy(bridge):
            self.run.side_effect = [
                subprocess.CompletedProcess([], 0, env, ""),
                subprocess.CompletedProcess([], 0, json.dumps([bridge]), ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            return host.deploy(request)

        original = Path.is_file
        marker = Path("/run/onboardrr-komodo/fence-ready")
        with patch.object(Path, "is_file", lambda path: path == marker or original(path)):
            self.assertFalse(deploy({**network, "Containers": {}}).get("blockers"))
            for malformed in (network, {**network, "Containers": ["foreign"]}):
                with self.subTest(malformed=malformed):
                    self.assertIn("dedicated komodo-ha bridge", deploy(malformed)["blockers"][0])

    def test_legacy_compose_reads_private_cache_and_rejects_invalid_input_without_echoing_secrets(self):
        private(self.bao / "compose/cache/authentik.env", "TOKEN=fixture-secret\n")
        self.run.side_effect = [
            subprocess.CompletedProcess([], 1, "", "unsupported option"),
            subprocess.CompletedProcess([], 1, "", "invalid fixture-secret"),
        ]
        request = {"name": "lab", "stack": "authentik", "apply": True, "compose": "fixture", "required": ["TOKEN"]}
        with self.assertRaisesRegex(ValueError, "could not validate authentik") as caught:
            host.deploy(request)
        self.assertNotIn("fixture-secret", str(caught.exception))
        self.assertFalse(self.workspace.exists())

    def test_protected_komodo_refuses_missing_bridge_and_inactive_fence_before_writes(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, "KOMODO_CORE_NETWORK=isolated", ""),
            subprocess.CompletedProcess([], 1, "", ""),
        ]
        request = {"name": "lab", "stack": "komodo", "apply": True, "compose": "fixture", "required": []}
        result = host.deploy(request)
        self.assertTrue(any("dedicated komodo-ha bridge" in msg for msg in result["blockers"]))
        self.assertTrue(any("host fence" in msg for msg in result["blockers"]))
        self.assertFalse(self.workspace.exists())

    def test_unavailable_watcher_blocks_komodo_without_overwriting_operator_symlink(self):
        custom = private(self.home / "custom.sh", "operator file")
        watcher = self.bao / "komodo/watch-core.sh"
        watcher.parent.mkdir(parents=True)
        watcher.symlink_to(custom)
        with self.assertRaisesRegex(ValueError, "watcher is unavailable"):
            self.install("komodo")
        self.assertFalse(self.up)
        self.assertFalse((self.workspace / "compose.komodo.yml").exists())
        self.assertFalse((self.platform / "komodo.env").exists())
        self.assertTrue(watcher.is_symlink())
        self.assertEqual(custom.read_text(), "operator file")

    def test_nas_prefers_installed_wrapper_and_forces_local_socket(self):
        environment = {"DOCKER_HOST": "tcp://foreign.example:2375"}
        with patch.object(Path, "is_file", return_value=True):
            self.output.return_value = "relative/path"
            with self.assertRaisesRegex(ValueError, "Container Station"):
                host.compose_cli(self.home, environment)
            self.output.return_value = "/station\n"
            self.assertEqual(host.compose_cli(self.home, environment), ["/station/bin/docker", "compose"])
            wrapper = private(self.home / ".config/onboardrr/bin/docker", "fixture")
            wrapper.chmod(0o700)
            self.assertEqual(host.compose_cli(self.home, environment), [str(wrapper), "compose"])
        self.assertEqual(environment["DOCKER_HOST"], "unix:///var/run/docker.sock")
        self.assertEqual(environment["DOCKER_CONFIG"], str(self.home / ".docker"))

    def test_openbao_untrusted_status_never_reports_success_and_times_out_locally(self):
        self.statuses = [{"initialized": "true", "sealed": False}, {"initialized": 1, "sealed": False}]
        with (patch.object(host, "monotonic", side_effect=[0, 1, 2, 91]),
              self.assertRaisesRegex(ValueError, "local status request")):
            host.openbao_status(["docker", "compose"], {})
        self.assertFalse(self.statuses)

    def test_openbao_status_retries_container_startup_errors_within_the_readiness_deadline(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 1, "", "not yet running"),
            subprocess.TimeoutExpired(["docker", "exec"], 10),
            subprocess.CompletedProcess([], 2, '{"initialized":true,"sealed":true}', ""),
        ]
        with patch.object(host, "monotonic", side_effect=[0, 1, 13, 15]):
            self.assertEqual(host.openbao_status(["docker"], {}), {"initialized": True, "sealed": True})


class WatchdogPreparationTest(unittest.TestCase):
    def setUp(self):
        self.command = self.enterContext(patch.object(topologies.ssh, "command"))
        self.provider = Mock(return_value="fixture-sudo")
        self.client = object()

    def test_root_and_passwordless_sudo_do_not_prompt(self):
        for user, prefix in ((b"0\n", "python3"), (b"1000", "sudo -n -- python3")):
            with self.subTest(user=user):
                check = [(0, user)] if user.strip() == b"0" else [(0, user), (0, b"")]
                self.command.side_effect = [*check, (0, b'{"ready":true}')]
                self.assertTrue(topologies.prepare_watchdog(self.client, self.provider)["ready"])
                _, command, data = self.command.call_args.args
                self.assertTrue(command.startswith(prefix))
                self.assertEqual(data, b"")
        self.provider.assert_not_called()

    def test_password_only_reaches_stdin_and_watchdog_refusal_prevents_active_deployment(self):
        request = {"name": "lab", "stack": "authentik", "topology": "authentik-ha", "stage_only": False, "apply": True}
        preview = {"device": "lab", "stack": "authentik", "topology": "authentik-ha", "status": "preview", "blockers": []}
        unready = b'{"ready":false,"blockers":[]}'
        self.command.side_effect = [(0, b"1000"), (1, b""), (0, unready)]
        with patch.object(topologies.ssh, "script", side_effect=[unready, json.dumps(preview).encode()]) as script:
            result = topologies.run_topology(self.client, request, self.provider)
        self.assertFalse(json.loads(script.call_args.args[2])["apply"])
        self.assertEqual(result["status"], "blocked")
        self.assertIn("watchdog", result["blockers"][0])
        _, command, data = self.command.call_args.args
        self.assertEqual(data, b"fixture-sudo\n")
        self.assertNotIn("fixture-sudo", command)
        self.assertNotIn("fixture-sudo", str(result))

    def test_sudo_and_identity_failures_are_reported_without_echoing_remote_output(self):
        self.provider.return_value = None
        for responses, message in (([(1, b"")], "operator account"),
                                   ([(0, b"1000"), (1, b"")], "ask-become-pass"),
                                   ([(0, b"0"), (1, b"diagnostic")], "Verify sudo")):
            self.command.side_effect = responses
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message) as caught:
                topologies.prepare_watchdog(self.client, self.provider)
            self.assertNotIn("diagnostic", str(caught.exception))
