import hashlib
import json
import os
import runpy
import shlex
import subprocess
import tempfile
import unittest
from base64 import b64encode
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr import nas, ssh
from onboardrr.compose_templates import nas_openbao_template
from onboardrr.inventory import NAS_PROFILE, Inventory
from onboardrr.primary_storage import StorageEndpoint
from onboardrr.remote import nas_mount, nas_openbao, reconcile
from onboardrr.runs import RunStore


class NasControllerTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = directory / "inventory.sqlite3"
        self.device = Inventory(self.database).add("luffy", "192.168.1.30", "operator", 22, NAS_PROFILE)
        self.endpoint = StorageEndpoint("goku.local", "192.168.1.20", "goku", "operator")
        self.facts = {"entware_state": "missing", "python": "no", "container_station": "TRUE",
                      "docker": "27.1.2", "compose": "2.29.1", "uid": "1000"}
        self.client = Mock()
        self.key = self.enterContext(patch("onboardrr.nas.ssh.load_public_key")).return_value
        self.key.get_name.return_value = "ssh-ed25519"
        self.key.asbytes.return_value = b"fixture"
        self.enterContext(patch("onboardrr.nas.ssh.agent_identity", return_value=nullcontext("agent")))
        self.enterContext(patch("onboardrr.nas.ssh.connect", return_value=nullcontext(self.client)))
        self.storage_password = Mock(return_value="fixture-sudo")

    def test_prepare_checks_before_installing_dependencies_and_advancing_the_run(self):
        runs = RunStore(self.database)
        run_id = runs.open("luffy")["id"]
        runs.complete_step(run_id, "ssh")
        replies = [self.facts.copy(), self.facts.copy(), {"changed": "yes"},
                   {"changed": "yes"}, {"changed": "no"}, {}]
        with (patch("onboardrr.nas.run", side_effect=replies) as call,
              patch("onboardrr.nas.ssh.sudo_access", return_value="passwordless")):
            preview = nas.prepare(self.database, self.device, None, None, None, False)
            self.assertEqual(preview["mode"], "check")
            self.assertEqual(runs.show(run_id)["next_step"], "nas-prepare")
            self.assertEqual([item.args[1] for item in call.call_args_list], ["inspect"])
            result = nas.prepare(self.database, self.device, None, None, None, True,
                                 docker_auth={"username": "operator", "token": "fixture-token"})
        self.assertTrue(result["changed"])
        self.assertEqual(runs.show(run_id)["next_step"], "komodo-registration")
        self.assertEqual([item.args[1] for item in call.call_args_list],
                         ["inspect", "inspect", "install-entware", "install-python", "apply", "docker-login"])
        self.assertEqual(call.call_args.kwargs["payload"], b"fixture-token\n")

    def test_unconfirmed_apply_preserves_progress_and_retries_without_extra_changes(self):
        runs = RunStore(self.database)
        run_id = runs.open("luffy")["id"]
        runs.complete_step(run_id, "ssh")
        facts = b"container_station=TRUE\ndocker=27.1.2\ncompose=2.29.1\n"
        for reply in (b"", b"changed=unknown\n"):
            with (
                self.subTest(reply=reply),
                patch.object(ssh, "command", side_effect=[(0, facts), (0, reply)]),
                self.assertRaisesRegex(ValueError, "apply"),
            ):
                nas.prepare(self.database, self.device, None, None, None, True, component="docker")
            self.assertEqual(runs.show(run_id)["next_step"], "nas-prepare")
        with patch.object(ssh, "command", side_effect=[(0, facts), (0, b"changed=no\n")] * 2):
            for _ in range(2):
                result = nas.prepare(self.database, self.device, None, None, None, True, component="docker")
                self.assertFalse(result["changed"])
                self.assertEqual(runs.show(run_id)["next_step"], "komodo-registration")

    def test_successful_entware_install_does_not_mask_an_unconfirmed_python_install(self):
        with (
            patch.object(nas, "run", side_effect=[self.facts, {"changed": "yes"}, {}]),
            patch.object(ssh, "sudo_access", return_value="passwordless"),
            self.assertRaisesRegex(ValueError, "install-python"),
        ):
            nas.prepare(self.database, self.device, None, None, None, True, component="system")
        self.assertEqual(self.facts["python"], "no")

    def test_openbao_preview_and_privileged_only_docker_never_request_credentials(self):
        with (
            patch.object(nas, "run", side_effect=[self.facts, {**self.facts, "docker": ""}, self.facts]),
            patch.object(ssh, "sudo_access", return_value="passwordless"),
            patch("onboardrr.compose_agent.configured_compose_agent") as credentials,
            patch.object(ssh, "script") as deploy,
        ):
            preview = nas.prepare_openbao(self.database, self.device, None, None, apply=False, ensure=True)
            self.assertEqual(preview["mode"], "check")
            self.assertFalse(preview["blockers"])
            blocked = nas.prepare_openbao(self.database, self.device, None, None, apply=True, ensure=True)
            self.assertEqual(blocked["mode"], "check")
            self.assertIn("Docker socket directly", blocked["blockers"][0])
            credentials.assert_not_called()
            deploy.assert_not_called()

    def test_openbao_uses_the_host_network_and_deploys_only_configured_agents(self):
        for core in (False, True):
            agent = {"url": "https://bao.example", "host_ip": None, "docker_api_port": None, "secret_id": "fixture"}
            if core:
                agent.update(host_ip="192.168.1.31", docker_api_port=2382, komodo={"secret_id": "other"})
            with (
                self.subTest(core=core),
                patch.object(nas, "run", return_value=self.facts),
                patch("onboardrr.compose_agent.configured_compose_agent", return_value=agent) as credentials,
                patch("onboardrr.deployment_images.target_architecture", return_value="arm64"),
                patch("onboardrr.deployment_images.resolve_deployment_images") as images,
                patch.object(ssh, "script", return_value=b'{"status":"ready"}') as deploy,
            ):
                report = nas.prepare_openbao(self.database, self.device, None, None, apply=True, ensure=True,
                                             require_core=core, render_project="backup")
                credentials.assert_called_once_with("luffy", ensure=True, require_core=core, render_project="backup")
                self.assertEqual(report["openbao"], {"status": "ready"})
                self.assertNotIn("secret_id", json.dumps(report))
                payload = json.loads(deploy.call_args.args[2])
                self.assertEqual(payload["address"], agent["host_ip"] or self.device["host"])
                self.assertEqual(payload["port"], 2382 if core else 2380)
                services = payload["compose"]["services"]
                self.assertIn("openbao-agent-compose", services)
                self.assertEqual("openbao-agent-komodo" in services, core)
                images.assert_called_once_with(payload["compose"], "arm64", "luffy")

    def test_openbao_requires_credentials_and_a_ready_remote_agent(self):
        agent = {"url": "https://bao.example", "host_ip": None, "docker_api_port": None}
        with (
            patch.object(nas, "run", return_value=self.facts),
            patch("onboardrr.compose_agent.configured_compose_agent", side_effect=[None, agent]),
            patch("onboardrr.deployment_images.target_architecture", return_value="amd64"),
            patch("onboardrr.deployment_images.resolve_deployment_images"),
            patch.object(ssh, "script", return_value=b'{"status":"failed","error":"cache unavailable"}') as deploy,
        ):
            with self.assertRaisesRegex(ValueError, "credentials"):
                nas.prepare_openbao(self.database, self.device, None, None, apply=True, ensure=False)
            deploy.assert_not_called()
            with self.assertRaisesRegex(ValueError, "cache unavailable"):
                nas.prepare_openbao(self.database, self.device, None, None, apply=True, ensure=True)

    def test_docker_login_alone_does_not_prepare_entware_or_complete_the_run(self):
        runs = RunStore(self.database)
        run_id = runs.open("luffy")["id"]
        runs.complete_step(run_id, "ssh")
        with patch.object(nas, "run", side_effect=[self.facts, {}]) as execute:
            nas.prepare(self.database, self.device, None, None, None, True, component="docker-auth",
                        docker_auth={"username": "operator", "token": "fixture"})
        self.assertEqual([call.args[1] for call in execute.call_args_list], ["inspect", "docker-login"])
        self.assertEqual(runs.show(run_id)["next_step"], "nas-prepare")

    def test_ready_system_needs_no_privileges_and_docker_blockers_stay_scoped(self):
        facts = {"entware_state": "ready", "python": "yes", "container_station": "FALSE"}
        with (
            patch.object(nas, "run", return_value=facts) as execute,
            patch.object(ssh, "sudo_access") as sudo,
        ):
            nas.prepare_bootstrap(self.client, self.device, None, self.key)
            report = nas.prepare(self.database, self.device, None, None, None, True, component="system")
            self.assertFalse(report["changed"] or report["blockers"])
            with self.assertRaisesRegex(ValueError, "Container Station"):
                nas.prepare(self.database, self.device, None, None, None, True, component="docker")
            self.assertEqual([call.args[1] for call in execute.call_args_list], ["inspect"] * 3)
            sudo.assert_not_called()

    def test_unavailable_dependencies_stop_bootstrap_before_installation(self):
        for facts, message in [
            ({"entware_state": "conflict"}, "occupied /opt"),
            ({"entware_state": "unknown"}, "whether Entware"),
            ({"entware_state": "ready"}, "install Python"),
            ({"compose": "1.29.2"}, "Compose V2"),
        ]:
            with (
                self.subTest(facts=facts),
                patch.object(nas, "run", return_value={**self.facts, **facts}) as execute,
                patch.object(ssh, "sudo_access", return_value="unavailable"),
                self.assertRaisesRegex(ValueError, message),
            ):
                nas.prepare_bootstrap(self.client, self.device, None, self.key)
            execute.assert_called_once()

    def test_qts_failure_reports_the_action_without_echoing_registry_credentials(self):
        for action, status, message in [
            ("inspect", 2, "QTS"), ("install-entware", 4, "administrator"),
            ("install-entware", 5, "prerequisites"), ("install-entware", 6, "SHA-256"),
            ("install-entware", 7, "opkg"), ("apply", 8, "Compose"),
            ("docker-login", 9, "Docker Hub"), ("docker-login", 10, "Docker Hub"),
            ("install-python", 11, "Python"), ("apply", 1, "NAS apply"),
        ]:
            with (
                self.subTest(status=status),
                patch.object(ssh, "command", return_value=(status, b"fixture-token")),
                self.assertRaisesRegex(ValueError, message) as error,
            ):
                nas.run(self.client, action, sudo="passwordless", payload=b"fixture-token")
            self.assertNotIn("fixture-token", str(error.exception))

    def test_secondary_mount_checks_sudo_and_configures_nfs_without_smb_credentials(self):
        cifs, nfs = self.endpoint.mount_sources("luffy")
        with (patch("onboardrr.nas.run", side_effect=[
                  {"uid": "1000", "gid": "100", "home": "/homes/operator"}, {"ready": "yes"},
              ]) as call,
              patch("onboardrr.nas.ssh.sudo_access", side_effect=["unavailable", "password"]) as sudo,
              patch("onboardrr.secrets.configured_openbao") as bao,
              patch("onboardrr.goku_export.ensure_goku_export") as export):
            result = nas.prepare_storage(self.database, self.device, None, None, self.endpoint, cifs, nfs,
                                         apply=True, password_provider=self.storage_password)
        self.assertEqual((result["compose"], result["periphery"]), ("local", nfs))
        self.assertEqual([item.args[2] for item in sudo.call_args_list], [None, "fixture-sudo"])
        export.assert_called_once_with(self.endpoint, "luffy", "192.168.1.30")
        self.assertEqual(call.call_args.args, (self.client, "compose-mount"))
        payload = json.loads(call.call_args.kwargs["payload"])
        self.assertEqual(payload["config"]["nfs"], nfs)
        self.assertFalse(payload["config"].keys() & {"cifs", "username", "password"})
        bao.assert_not_called()

    def test_primary_and_storage_preview_require_no_smb_access(self):
        for name, apply, expected in (("luffy", False, None), ("goku", True, "compose-local")):
            with self.subTest(name=name, apply=apply):
                device = {**self.device, "name": name}
                with (patch("onboardrr.nas.run", return_value={"ready": "yes"}) as call,
                      patch("onboardrr.secrets.configured_openbao") as bao):
                    report = nas.prepare_storage(self.database, device, None, None, self.endpoint, "//host/compose",
                                                 "host:/data", apply=apply, password_provider=self.storage_password)
                    if expected:
                        call.assert_called_once_with(self.client, expected)
                        self.assertEqual(report["compose"], "local")
                    else:
                        call.assert_not_called()
                    bao.assert_not_called()
        self.storage_password.assert_not_called()

    def test_primary_storage_needs_a_confirmed_local_workspace(self):
        device = {**self.device, "name": self.endpoint.name}
        for reply in (b"", b"ready=no\n"):
            with (
                self.subTest(reply=reply),
                patch.object(ssh, "command", return_value=(0, reply)),
                self.assertRaisesRegex(ValueError, "local Compose"),
            ):
                nas.prepare_storage(self.database, device, None, None, self.endpoint, None, None,
                                    apply=True, password_provider=self.storage_password)
        self.storage_password.assert_not_called()

    def test_preexisting_nfs_export_reports_mount_failure_without_recreating_it(self):
        operator = {"uid": "1000", "gid": "100", "home": "/homes/operator"}
        with (
            patch.object(nas, "run", side_effect=[operator, {"error": "mount unavailable"}]),
            patch.object(ssh, "sudo_access", return_value="passwordless"),
            patch("onboardrr.goku_export.ensure_goku_export") as export,
            self.assertRaisesRegex(ValueError, "mount unavailable"),
        ):
            nas.prepare_storage(self.database, self.device, None, None, self.endpoint, None, "host:/data",
                                apply=True, password_provider=self.storage_password)
        export.assert_not_called()
        self.storage_password.assert_not_called()

    def test_secondary_stops_before_reading_secrets_when_the_operator_cannot_use_sudo(self):
        with (patch("onboardrr.nas.run", return_value={"uid": "1000", "gid": "100", "home": "/homes/operator"}),
              patch("onboardrr.nas.ssh.sudo_access", return_value="unavailable"),
              patch("onboardrr.secrets.configured_openbao") as bao,
              self.assertRaisesRegex(ValueError, "requires QTS sudo")):
            nas.prepare_storage(self.database, self.device, None, None, self.endpoint, "//host/compose",
                                "host:/data", apply=True, password_provider=self.storage_password)
        bao.assert_not_called()

    def test_qts_wire_command_keeps_sudo_password_and_credentials_in_stdin(self):
        with patch("onboardrr.nas.ssh.command", return_value=(0, b"ready=yes\nstatus=mounted\n")) as send:
            result = nas.run(self.client, "compose-mount", sudo="password", password="fixture-sudo",
                             payload=b"fixture-smb", arguments=("runner",))
        self.assertEqual(result["ready"], "yes")
        self.assertTrue(send.call_args.args[1].startswith("sudo -S"))
        self.assertNotIn("fixture-", send.call_args.args[1])
        self.assertEqual(send.call_args.args[2], b"fixture-sudo\nfixture-smb")


class NasTest(unittest.TestCase):
    def test_qts_mount_configuration_persists_with_one_cron_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cron = root / "crontab"
            cron.write_text("0 4 * * * qnap-maintenance\n")
            runner, config = root / "restore-mounts.py", root / "mounts.json"
            schedule = f"* * * * * python3 {runner} --restore"
            result = subprocess.CompletedProcess([], 0, stdout=schedule + "\n")
            with (patch.object(nas_mount, "CRONTAB", cron), patch.object(nas_mount, "RUNNER", runner),
                  patch.object(nas_mount, "CONFIG", config), patch.object(nas_mount, "SCHEDULE", schedule),
                  patch.object(nas_mount.shutil, "which", return_value="/usr/bin/crontab"),
                  patch.object(nas_mount, "mount_shares"),
                  patch.object(nas_mount.subprocess, "run", return_value=result)):
                nas_mount.configure({"device": "luffy"}, "# mount fixture\n")
                initial = {path: path.stat().st_ino for path in (config, runner, cron)}
                nas_mount.configure({"device": "luffy"}, "# mount fixture\n")
            self.assertEqual({path: path.stat().st_ino for path in (config, runner, cron)}, initial)
            self.assertEqual(cron.read_text().splitlines(), ["0 4 * * * qnap-maintenance", schedule])
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(config.read_text()), {"device": "luffy"})

    def test_qts_reload_uses_the_vendor_crontab_and_checks_activation(self):
        for active_after_reload in (True, False):
            with self.subTest(active_after_reload=active_after_reload), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                cron = root / "crontab"
                runner = root / "restore-mounts.py"
                schedule = nas_mount.SCHEDULE.replace(str(nas_mount.RUNNER), str(runner))
                original = "0 4 * * * qnap-maintenance\n"
                cron.write_text(original + schedule + "\n")
                inactive = subprocess.CompletedProcess([], 1, stdout="")
                active = subprocess.CompletedProcess([], 0, stdout=schedule + "\n")
                with (patch.object(nas_mount, "CRONTAB", cron),
                      patch.object(nas_mount, "RUNNER", runner),
                      patch.object(nas_mount, "SCHEDULE", schedule),
                      patch.object(nas_mount, "CONFIG", root / "mounts.json"),
                      patch.object(nas_mount.shutil, "which", return_value="/usr/bin/crontab"),
                      patch.object(nas_mount, "mount_shares"),
                      patch.object(nas_mount, "run") as reload,
                      patch.object(nas_mount.subprocess, "run",
                                   side_effect=[inactive, active if active_after_reload else inactive]) as list_cron):
                    if active_after_reload:
                        nas_mount.configure({"device": "luffy"}, "# mount fixture\n")
                    else:
                        with self.assertRaisesRegex(ValueError, "did not load"):
                            nas_mount.configure({"device": "luffy"}, "# mount fixture\n")
                self.assertEqual([call.args[0] for call in reload.call_args_list],
                                 [["/usr/bin/crontab", str(cron)], ["/etc/init.d/crond.sh", "restart"]])
                self.assertEqual([call.args[0] for call in list_cron.call_args_list], [["/usr/bin/crontab", "-l"]] * 2)
                self.assertEqual(cron.read_text(), original + schedule + "\n")

    def test_secondary_mounts_the_two_primary_shares_without_hiding_existing_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            docker = root / "docker"
            docker.mkdir()
            storage = {"device": "luffy", "home": str(home), "uid": os.getuid(), "gid": os.getgid(),
                       "cifs": "//192.168.1.20/compose", "nfs": "192.168.1.20:/onboardrr-luffy",
                       "username": "fixture", "password": "fixture-password"}
            compose = home / ".docker/compose"
            data = docker / "komodo/data/luffy"
            data.mkdir(parents=True)
            existing_file = data / "state"
            existing_file.touch()
            mounts, calls, credential_paths = {}, [], []

            def run(command):
                calls.append(command[0])
                if command[0] == "mount.cifs":
                    credential = Path(command[-1].partition(",")[0].split("=", 1)[1])
                    credential_paths.append(credential)
                    self.assertEqual(credential.stat().st_mode & 0o777, 0o600)
                    self.assertIn("password=fixture-password", credential.read_text())
                    self.assertFalse(any("fixture-password" in argument for argument in command))
                    mounts[compose.resolve()] = ("cifs", storage["cifs"])
                elif command[0] == "mount":
                    mounts[data.resolve()] = ("nfs4", storage["nfs"])

            with (patch.object(nas_mount, "ROOT", root),
                  patch.object(nas_mount, "mount_table", return_value=mounts),
                  patch.object(nas_mount, "run", side_effect=run)):
                with self.assertRaisesRegex(ValueError, "hide existing content"):
                    nas_mount.mount_shares(storage, docker=docker)
                self.assertEqual(calls, [])
                existing_file.unlink()
                nas_mount.mount_shares(storage, docker=docker)
                nas_mount.mount_shares(storage, docker=docker)
            self.assertEqual(calls, ["mount.cifs", "mount"])
            self.assertEqual(len(credential_paths), 1)
            self.assertFalse(credential_paths[0].exists())

    def test_restore_rejects_credentials_without_private_permissions_and_logs_state_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "mounts.json"
            config.write_text('{"password":"fixture-secret"}')
            config.chmod(0o644)
            state = config.with_name("restore-status")
            with (patch.object(nas_mount, "CONFIG", config), patch.object(nas_mount, "RESTORE_STATE", state),
                  patch.object(nas_mount.shutil, "which", return_value="/usr/bin/logger"),
                  patch.object(nas_mount, "mount_shares") as mount,
                  patch.object(nas_mount.subprocess, "run") as logger):
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "permissions 0600"):
                        nas_mount.restore()
                mount.assert_not_called()
                self.assertEqual(logger.call_count, 1)
                self.assertNotIn("fixture-secret", str(logger.call_args))
                config.chmod(0o600)
                nas_mount.restore()
                self.assertEqual(logger.call_count, 2)
                self.assertIn("Primary NAS mounts verified.", state.read_text())

    def test_openbao_uses_container_station_project_and_renders_private_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / ".config/docker/openbao"
            calls = []

            def docker(*arguments):
                calls.append(arguments)
                if "up" in arguments:
                    cache = root / "compose/cache/config.env"
                    cache.write_text("VALUE=fixture\n")
                    cache.chmod(0o600)
                if "--services" in arguments:
                    return "openbao-agent-compose"
                return ""

            request = {"device": "nas", "address": "192.0.2.12", "port": 2380,
                       "compose": nas_openbao_template("nas", "https://bao.example", "192.0.2.12"),
                       "agent": {
                           "projects": ["config"], "url": "https://bao.example",
                           "role_id": "fixture-role", "secret_id": "fixture-secret",
                           "config_b64": b64encode(b"{}").decode(),
                       }}
            with (patch.object(Path, "home", return_value=home),
                  patch.object(nas_openbao, "docker", side_effect=docker)):
                self.assertEqual(nas_openbao.install(request)["status"], "ready")
                compose = json.loads((home / ".docker/compose/compose.openbao.yml").read_text())
                self.assertEqual(compose["name"], "secrets")
                service = compose["services"]["openbao-agent-compose"]
                self.assertEqual(service["labels"]["docker.stack"], "baseline")
                self.assertEqual(service["labels"]["homepage.href"], "https://bao.example")
                self.assertEqual(service["labels"]["homepage.group"], "Docker nas")
                self.assertEqual(service["labels"]["kuma.__docker"], '"nas", "192.0.2.12"')
                self.assertEqual(service["volumes"][1]["source"], str(root / "compose/cache"))
                self.assertIn("DOCKER_API_PORT=2380", (root / "compose.env").read_text())
                self.assertEqual((root / "compose/agent/secret-id").stat().st_mode & 0o777, 0o600)
                self.assertIn("--force-recreate", next(args for args in calls if "up" in args))
                calls.clear()
                self.assertEqual(nas_openbao.install(request)["status"], "ready")
                self.assertNotIn("--force-recreate", next(args for args in calls if "up" in args))

    def test_openbao_migrates_only_the_recognized_legacy_agent_and_restores_it_on_failure(self):
        name = "openbao-agent-compose"
        request = {
            "device": "luffy", "address": "192.0.2.12", "port": 2380,
            "compose": nas_openbao_template("luffy", "https://bao.example", "192.0.2.12"),
            "agent": {"projects": ["periphery"], "url": "https://bao.example", "role_id": "fixture-role",
                      "secret_id": "fixture-secret", "config_b64": b64encode(b"{}").decode()},
        }

        def verify_migration(scenario):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                root = home / ".config/docker/openbao"
                legacy = root.with_name("compose-openbao")
                legacy.mkdir(parents=True)
                old_compose = legacy / "compose.yaml"
                old_env = legacy / "agent-compose.env"
                for file in (old_compose, old_env):
                    file.write_text("original\n")
                    file.chmod(0o600)
                details = {
                    "labels": {"com.docker.compose.project": "secrets", "com.docker.compose.service": name,
                               "com.docker.compose.project.config_files": str(old_compose),
                               "com.docker.compose.project.environment_file": str(old_env),
                               "docker.stack": "secrets"},
                    "mounts": [
                        {"Source": str(legacy / "agent"), "Destination": "/agent", "Type": "bind", "RW": False},
                        {"Source": str(legacy / "cache"), "Destination": "/cache", "Type": "bind", "RW": True},
                    ],
                    "running": True,
                }
                if scenario == "different-mount":
                    details["mounts"][1]["Source"] = "/share/unrelated"
                if scenario == "different-env":
                    details["labels"]["com.docker.compose.project.environment_file"] = str(legacy / "unrelated.env")
                if scenario == "migration-no-env":
                    del details["labels"]["com.docker.compose.project.environment_file"]
                cache = root / "compose/cache/periphery.env"
                if scenario in {"failed-render", "failed-restore"}:
                    cache.parent.mkdir(parents=True)
                    cache.write_text("VALUE=stale\n")
                    cache.chmod(0o600)
                starts = []

                def docker(*arguments):
                    if arguments[:2] == ("ps", "-aq"):
                        return "" if "label=com.docker.compose.project=baseline" in arguments else "fixture-id"
                    if arguments[0] == "inspect":
                        return json.dumps(details)
                    if "config" in arguments:
                        self.assertEqual("--env-file" in arguments, scenario != "migration-no-env")
                        return f"{name}\nunrelated" if scenario == "additional-service" else name
                    if "up" in arguments:
                        starts.append(arguments)
                        if scenario in {"migration", "migration-no-env"}:
                            cache.write_text("VALUE=fresh\n")
                            cache.chmod(0o600)
                    if "--status" in arguments:
                        if scenario == "failed-restore" and str(old_compose) in arguments:
                            return ""
                        return name
                    return ""

                with (patch.object(Path, "home", return_value=home),
                      patch.object(nas_openbao, "docker", side_effect=docker),
                      patch.object(nas_openbao.time, "sleep")):
                    if scenario in {"migration", "migration-no-env"}:
                        self.assertTrue(nas_openbao.install(request)["migrated"])
                        self.assertEqual(len(starts), 1)
                        manifest = home / ".docker/compose/compose.openbao.yml"
                        service = json.loads(manifest.read_text())["services"][name]
                        self.assertEqual(service["volumes"][1]["source"], str(cache.parent))
                        self.assertIn(str(manifest), starts[0])
                        self.assertEqual(starts[0][-1], name)
                    elif scenario in {"failed-render", "failed-restore"}:
                        expected = "previous agent was restored" if scenario == "failed-render" else "could not be restored"
                        with self.assertRaisesRegex(ValueError, expected):
                            nas_openbao.install(request)
                        self.assertEqual(len(starts), 2)
                        self.assertIn(str(old_compose), starts[1])
                        self.assertIn(str(old_env), starts[1])
                    else:
                        with self.assertRaisesRegex(ValueError, "Cannot migrate"):
                            nas_openbao.install(request)
                        self.assertEqual(starts, [])
                        self.assertFalse(root.exists())
                self.assertEqual(old_compose.read_text(), "original\n")
                self.assertEqual(old_env.read_text(), "original\n")

        for scenario in ("migration", "migration-no-env", "failed-render", "failed-restore", "different-mount",
                         "different-env", "additional-service"):
            verify_migration(scenario)

    def test_nas_storage_is_local_and_preview_leaves_the_share_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            share = Path(directory)
            for name in ("goku", "luffy"):
                expected = share / "komodo" / "data" / name
                self.assertEqual(reconcile.nas_storage({"device": name}, share=share), expected)
                self.assertFalse(expected.exists())
                self.assertEqual(reconcile.nas_storage({"device": name}, share=share, create=True), expected)
                self.assertTrue(expected.is_dir())
            (share / "komodo/data/other").symlink_to(share)
            with self.assertRaisesRegex(ValueError, "not a real directory"):
                reconcile.nas_storage({"device": "other"}, share=share, create=True)

    def test_nas_shell_probes_native_docker_and_prepares_the_home_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            (root / "qpkg.conf").touch()
            profile = home / ".profile"
            profile.write_text("export EDITOR=vi\n")

            def executable(path, shell):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\n" + shell)
                path.chmod(0o700)

            executable(root / "getcfg", f"""
if [ "$1" = Entware ]; then
    if [ -x {shlex.quote(str(root / 'bin' / 'opkg'))} ]; then
        case "$2" in
            Enable) echo TRUE ;;
            Install_Path) echo {shlex.quote(str(root / 'entware'))} ;;
        esac
    fi
    exit 0
fi
case "$2" in
    Version) echo 5.2.11 ;;
esac
if [ "$1" = container-station ]; then
    case "$2" in
        Enable) echo TRUE ;;
        Install_Path) echo {shlex.quote(str(root / 'station'))} ;;
    esac
fi
""")
            executable(root / "station" / "bin" / "docker", """
case "$1" in
    --host) echo 27.1.2-qnap8 ;;
    compose) echo 2.29.1-qnap2 ;;
esac
""")
            source = root / "fixture.qpkg"
            expected = b"disposable QPKG fixture"
            tools = root / "tools"
            executable(tools / "curl", """
while [ "$1" != --output ]; do shift; done
cp "$FIXTURE_PACKAGE" "$2"
""")
            executable(root / "qpkg_cli", """
[ "$1" = --manually ] && [ -f "$2" ] || exit 1
echo queued >> "$FIXTURE_ROOT/qpkg-calls"
mkdir -p "$FIXTURE_ROOT/bin"
printf '#!/bin/sh\nexit 0\n' > "$FIXTURE_ROOT/bin/opkg"
chmod 700 "$FIXTURE_ROOT/bin/opkg"
""")
            script = (ssh.REMOTE / "nas.sh").read_text()
            for original, fixture in (
                ("/sbin/getcfg", "getcfg"),
                ("/sbin/qpkg_cli", "qpkg_cli"),
                ("/etc/config/qpkg.conf", "qpkg.conf"),
                ("/tmp/onboardrr-entware.", "onboardrr-entware."),
            ):
                script = script.replace(original, str(root / fixture))
            script = script.replace("/opt/bin", str(root / "bin")).replace("/opt", str(root / "opt"))
            script = script.replace("$(uname -m)", "x86_64").replace("$(id -u)", "0")
            script = script.replace(
                "c6361eeb0d23d77bf35fa190901c3477b1451a1ae290ef06dec518b894c38ba8",
                hashlib.sha256(expected).hexdigest(),
            )

            def invoke(action, *arguments, check=True):
                shell = ["/bin/sh", "-c", script, "onboardrr-nas", action]
                if action == "apply":
                    shell.append("lab-nas")
                shell.extend(arguments)
                return subprocess.run(
                    shell, input="# test launcher\n" if action == "apply" else "",
                    env={**os.environ, "HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}",
                         "FIXTURE_PACKAGE": str(source), "FIXTURE_ROOT": str(root)},
                    text=True, capture_output=True, check=check,
                )

            preview = invoke("inspect").stdout
            self.assertIn("docker=27.1.2-qnap8\ncompose=2.29.1-qnap2", preview)
            self.assertIn("entware_state=missing", preview)
            self.assertNotIn("docker=", invoke("inspect", "system").stdout)
            selected = invoke("inspect", "docker").stdout
            self.assertIn("docker=27.1.2-qnap8", selected)
            self.assertNotIn("entware_state=", selected)
            self.assertFalse((home / ".docker").exists())
            with self.subTest("preserve occupied opt"):
                opt = root / "opt"
                opt.symlink_to(home)
                self.assertIn("entware_state=conflict", invoke("inspect").stdout)
                self.assertEqual(invoke("install-entware", check=False).returncode, 5)
                self.assertTrue(opt.is_symlink())
                opt.unlink()
            source.write_bytes(b"incorrect digest")
            self.assertEqual(invoke("install-entware", check=False).returncode, 6)
            self.assertFalse((root / "qpkg-calls").exists())
            source.write_bytes(expected)
            self.assertEqual(invoke("install-entware").stdout, "changed=yes\n")
            self.assertEqual(invoke("install-entware").stdout, "changed=no\n")
            self.assertEqual((root / "qpkg-calls").read_text(), "queued\n")
            self.assertFalse(list(root.glob("onboardrr-entware.*")))
            self.assertIn("entware_state=ready", invoke("inspect").stdout)
            self.assertEqual(invoke("apply").stdout, "changed=yes\n")
            self.assertEqual(invoke("apply").stdout, "changed=no\n")
            self.assertTrue((home / ".docker" / "compose").is_dir())
            text = profile.read_text()
            self.assertTrue(text.startswith(f"export EDITOR=vi\n\nalias opkg={root}/bin/opkg\n"))
            self.assertEqual(text.count("alias dcu="), 1)
            self.assertEqual(text.count("alias cdcompose="), 1)
            executable(root / "station" / "bin" / "docker", """
if [ "$1" = compose ] && [ -e "$HOME/standalone" ]; then exit 1; fi
printf 'plugin %s %s\n' "$DOCKER_HOST" "$*"
""")
            executable(root / "station" / "bin" / "docker-compose", """
printf 'standalone %s %s\n' "$DOCKER_HOST" "$*"
""")
            env = {**os.environ, "HOME": str(home), "DOCKER_HOST": "tcp://example.invalid:2375"}

            def cli(command):
                return subprocess.check_output(
                    ["/bin/sh", "-c", '. "$HOME/.profile" && ' + command], env=env, text=True,
                )

            self.assertEqual(cli("docker ps"), "plugin unix:///var/run/docker.sock ps\n")
            self.assertEqual(cli("docker compose ps"), "plugin unix:///var/run/docker.sock compose ps\n")
            (home / "standalone").touch()
            self.assertEqual(cli("docker compose ps"), "standalone unix:///var/run/docker.sock ps\n")

    def test_ssh_bootstrap_installs_python_even_when_entware_is_already_ready(self):
        facts = {"entware_state": "ready", "python": "no"}
        with (
            patch.object(nas, "inspect", return_value={"facts": facts, "blockers": [], "sudo": "password"}),
            patch.object(nas, "run", return_value={"changed": "yes"}) as run,
        ):
            nas.prepare_bootstrap(None, {}, "fixture", None)
            run.assert_called_once_with(None, "install-python", sudo="password", password="fixture")
        self.assertEqual(facts["python"], "yes")

    def test_disabled_container_station_has_an_actionable_blocker(self):
        device = {"name": "goku", "profile": "nas", "ssh_user": "operator"}
        with patch.object(nas, "run", return_value={"container_station": "FALSE"}):
            result = nas.inspect(None, device, None, None)
        self.assertEqual(result["blockers"], ["Install and enable Container Station through QNAP App Center."])

    def test_working_docker_still_requires_admin_when_entware_is_missing(self):
        device = {"name": "goku", "profile": "nas", "ssh_user": "operator"}
        facts = {"container_station": "TRUE", "docker": "27.1.2", "compose": "2.29.1",
                 "entware_state": "missing", "uid": "1000"}
        with (
            patch.object(nas, "run", return_value=facts) as run,
            patch.object(ssh, "sudo_access", return_value="unavailable") as sudo,
        ):
            preview = nas.inspect(None, device, None, None)
        sudo.assert_called_once_with(None, 1000, None)
        run.assert_called_once_with(None, "inspect")
        self.assertEqual(preview["blockers"], ["Use --ask-become-pass with a QTS administrator to install Entware."])


class NasOpenBaoAgentTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(nas_openbao.time, "sleep"))
        self.root = self.home / ".config/docker/openbao"
        self.manifest = self.home / ".docker/compose/compose.openbao.yml"
        self.cache = self.root / "compose/cache/config.env"
        self.credentials = {"role_id": "fixture-role", "secret_id": "fixture-secret",
                            "config_b64": b64encode(b"{}").decode()}
        url = "https://bao.example"
        self.request = {"device": "nas", "address": "192.0.2.12", "port": 2380,
                        "compose": nas_openbao_template("nas", url, "192.0.2.12"),
                        "agent": {**self.credentials, "projects": ["config"], "url": url}}

    def standalone(self, *args):
        if "up" in args:
            self.cache.write_text("READY=1\n")
            self.cache.chmod(0o600)
        return "openbao-agent-compose" if "--services" in args else ""

    def test_refreshing_only_the_compose_agent_keeps_the_komodo_agent_and_volumes(self):
        existing = {"name": "secrets", "services": {"openbao-agent-komodo": {"image": "agent:1"}},
                    "volumes": {"data": {"external": True}}}
        self.manifest.parent.mkdir(parents=True)
        nas_openbao.write_private(self.manifest, json.dumps(existing).encode())
        with patch.object(nas_openbao, "docker", side_effect=self.standalone) as docker:
            self.assertEqual(nas_openbao.install(self.request)["status"], "ready")
        model = json.loads(self.manifest.read_text())
        del model["services"]["openbao-agent-compose"]
        self.assertEqual(model, existing)
        up, = [call.args for call in docker.call_args_list if "up" in call.args]
        self.assertNotIn("openbao-agent-komodo", up)

    def test_foreign_compose_project_is_never_replaced_on_first_install(self):
        self.manifest.parent.mkdir(parents=True)
        for original in (b'{"name":"unrelated","services":{"database":{"image":"example:1"}}}',
                         b'{"services":{"database":{"image":"example:1"}}}', b'{"services":[]}', b"malformed"):
            with self.subTest(manifest=original), patch.object(nas_openbao, "docker", side_effect=self.standalone) as docker:
                nas_openbao.write_private(self.manifest, original)
                with self.assertRaisesRegex(ValueError, "Compose"):
                    nas_openbao.install(self.request)
                self.assertEqual(self.manifest.read_bytes(), original)
                self.assertFalse((self.root / "compose/agent/secret-id").exists())
                self.assertTrue(all(call.args[0] == "ps" for call in docker.call_args_list))

    def test_invalid_second_agent_output_does_not_partially_rotate_first_agent_credentials(self):
        with patch.object(nas_openbao, "docker", side_effect=self.standalone):
            nas_openbao.install(self.request)
            self.request["agent"]["secret_id"] = "replacement"
            self.request["agent"]["komodo"] = self.credentials
            rendered = self.root / "komodo/rendered/core.config.toml"
            rendered.parent.mkdir(parents=True)
            rendered.symlink_to(self.cache)
            with self.assertRaisesRegex(ValueError, "private"):
                nas_openbao.install(self.request)
        self.assertEqual((self.root / "compose/agent/secret-id").read_text(), "fixture-secret\n")
        self.assertFalse((self.root / "komodo/agent/secret-id").exists())

    def test_short_agent_bind_uses_the_same_escaped_nas_path_as_the_long_form(self):
        root = self.home / "volume$1"
        model = self.request["compose"]
        service = model["services"]["openbao-agent-compose"]
        service["volumes"][0] = "${OPENBAO_AGENT_DIR}/agent:/agent:ro"
        service["volumes"].append({"type": "tmpfs", "target": "/tmp"})
        resolved = nas_openbao.agent_service("compose", model, root)
        expected = str(root / "compose").replace("$", "$$")
        self.assertEqual(resolved["volumes"][0], f"{expected}/agent:/agent:ro")
        self.assertEqual(resolved["volumes"][1]["source"], f"{expected}/cache")
        self.assertEqual(resolved["volumes"][2], {"type": "tmpfs", "target": "/tmp"})

    def test_remote_protocol_hides_private_inputs_on_invalid_requests(self):
        for malformed in ({"agent": self.credentials}, {"compose": {}, "agent": None}):
            with (self.subTest(fields=sorted(malformed)), patch("sys.stdin", StringIO(json.dumps(malformed))),
                  patch("sys.stdout", new_callable=StringIO) as output, patch("subprocess.check_output") as docker):
                runpy.run_path(nas_openbao.__file__, run_name="__main__")
                self.assertEqual(json.loads(output.getvalue()), {"error": "NAS OpenBao setup failed."})
                docker.assert_not_called()

    def test_baseline_agent_restarts_on_rotation_and_resumes_without_a_duplicate_stack(self):
        name = "openbao-agent-compose"
        actions = []
        running = set()

        def docker(*args):
            if args[0] == "ps":
                self.assertIn("label=com.docker.compose.project=baseline", args)
                self.assertIn(f"label=com.docker.compose.service={name}", args)
                return "agent-id"
            if args[0] == "inspect":
                return "true" if args[-1] in running else "false"
            if args[0] in {"start", "restart"}:
                actions.append(args)
                running.add(args[1])
                self.cache.write_text("READY=1\n")
                self.cache.chmod(0o600)
                return ""
            self.fail(f"Unexpected Docker operation: {args[0]}")

        with patch.object(nas_openbao, "docker", side_effect=docker):
            self.assertEqual(nas_openbao.install(self.request)["status"], "ready")
            nas_openbao.install(self.request)
            running.clear()
            nas_openbao.install(self.request)
            self.request["agent"]["secret_id"] = "rotated-fixture"
            nas_openbao.install(self.request)
        self.assertEqual(actions, [("restart", name), ("start", name), ("restart", name)])
        self.assertFalse(self.manifest.exists())
        self.assertEqual((self.root / "compose/agent/secret-id").read_text(), "rotated-fixture\n")

    def test_adding_komodo_to_a_mixed_installation_preserves_the_server_and_checks_both_renders(self):
        self.request["agent"]["komodo"] = {**self.credentials, "role_id": "komodo-fixture"}
        self.manifest.parent.mkdir(parents=True)
        existing = {"services": {"openbao": {"image": "fixture"}}, "volumes": {"data": {}}}
        self.manifest.write_text(json.dumps(existing))
        self.manifest.chmod(0o600)
        komodo = "openbao-agent-komodo"
        rendered = self.root / "komodo/rendered/core.config.toml"

        def docker(*args):
            if args[0] == "ps":
                return "id" if "label=com.docker.compose.service=openbao-agent-compose" in args else ""
            if args[0] == "inspect":
                return "true"
            if args[0] == "restart":
                self.cache.write_text("READY=1\n")
                self.cache.chmod(0o600)
            if args[0] == "compose" and "up" in args:
                self.assertEqual(args[-1], komodo)
                self.assertNotIn("openbao-agent-compose", args)
            return komodo if "--services" in args else ""

        with patch.object(nas_openbao, "docker", side_effect=docker):
            with self.assertRaisesRegex(ValueError, "could not verify"):
                nas_openbao.install(self.request)
            rendered.write_text("ready=true\n")
            rendered.chmod(0o600)
            self.assertEqual(nas_openbao.install(self.request)["status"], "ready")
        result = json.loads(self.manifest.read_text())
        self.assertIn(komodo, result["services"])
        del result["services"][komodo]
        self.assertEqual(result, existing)

    def test_unsafe_cache_or_credential_paths_block_before_starting_any_agent(self):
        base = self.root / "compose"
        folder = base / "agent"
        folder.mkdir(parents=True)
        external = self.home / "unrelated"
        external.write_text("unchanged")
        external.chmod(0o600)
        secret = folder / "secret-id"
        secret.symlink_to(external)
        with patch.object(nas_openbao, "docker", return_value="") as docker:
            with self.assertRaisesRegex(ValueError, "private"):
                nas_openbao.install(self.request)
            secret.unlink()
            self.cache.write_text("EXISTING=1\n")
            self.cache.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private"):
                nas_openbao.install(self.request)
            folder.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "protected"):
                nas_openbao.install(self.request)
            folder.chmod(0o700)
            self.request["agent"]["projects"] = ["../other"]
            with self.assertRaisesRegex(ValueError, "render name"):
                nas_openbao.install(self.request)
        self.assertTrue(all(call.args[0] == "ps" for call in docker.call_args_list))
        self.assertEqual(external.read_text(), "unchanged")
        self.assertEqual(self.cache.read_text(), "EXISTING=1\n")

    def test_existing_agent_must_be_unique_and_belong_to_the_expected_secrets_manifest(self):
        labels = {"com.docker.compose.project": "secrets", "com.docker.compose.service": "openbao-agent-compose",
                  "com.docker.compose.project.config_files": str(self.manifest)}

        def existing():
            return nas_openbao.legacy_deployment(self.root, "compose", self.manifest)

        with patch.object(nas_openbao, "docker") as docker:
            docker.side_effect = ["first second"]
            with self.assertRaisesRegex(ValueError, "Multiple containers"):
                existing()
            for key, value in (("project", "unrelated"), ("service", "other"), ("project.config_files", "/other.yml")):
                details = {"labels": {**labels, f"com.docker.compose.{key}": value}}
                docker.side_effect = ["first", json.dumps(details)]
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Cannot migrate"):
                    existing()
            docker.side_effect = ["first", json.dumps({"labels": labels})]
            self.assertIsNone(existing())
        self.assertTrue(all(call.args[0] in {"ps", "inspect"} for call in docker.call_args_list))

    def test_local_docker_excludes_controller_overrides_and_redacts_process_errors(self):
        overrides = dict.fromkeys(("DOCKER_CONTEXT", "DOCKER_HOST", "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "HOSTNAME"),
                                  "foreign")
        with (
            patch.dict(os.environ, overrides, clear=True),
            patch.object(subprocess, "check_output", side_effect=["agent\n", OSError("private-fixture")]) as run,
        ):
            self.assertEqual(nas_openbao.docker("ps"), "agent")
            environment = run.call_args.kwargs["env"]
            self.assertFalse(overrides.keys() & environment.keys())
            self.assertEqual(environment["DOCKER_CONFIG"], str(self.home / ".docker"))
            self.assertEqual(environment["COMPOSE_REMOVE_ORPHANS"], "false")
            with self.assertRaisesRegex(ValueError, "Container Station") as error:
                nas_openbao.docker("ps")
            self.assertNotIn("private-fixture", str(error.exception))
