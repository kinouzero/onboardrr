import io
import json
import os
import runpy
import subprocess
import sys
import unittest
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from onboardrr import ssh
from onboardrr.host_retirement import retire_host, retire_shell, retire_smb_credentials
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.periphery import COMPOSE, TEMPLATE
from onboardrr.remote.retire_host import (
    detach,
    fstab_plan,
    fstab_uses_smb_credentials,
    inspect_containers,
    network_status,
    retire_shell_aliases,
    retire_smb_file,
)
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore

MOUNT = "/share/docker/komodo/data/lab"
SOURCE = "nas:/onboardrr-lab"
KEEP = b"# existing settings\nUUID=root / ext4 defaults 0 1\n"
ENTRY = f"{SOURCE} {MOUNT} nfs4 _netdev,nofail,vers=4 0 0\n".encode()
OUTBOUND = "/home/operator/.config/onboardrr/periphery/compose.yaml"
ALIASES = b"""# BEGIN ONBOARDRR MANAGED BLOCK
alias cdcompose='cd "$HOME/.docker/compose/lab"'
# END ONBOARDRR MANAGED BLOCK
"""


class HostRetirementTest(unittest.TestCase):
    def test_smb_retirement_preserves_existing_fstab_alias_and_changed_credentials(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        credentials = root / "lab-goku.smb"
        alias = root / "alias.smb"
        fstab = root / "fstab"
        content = b"username=fixture\npassword=fixture\n"
        credentials.write_bytes(content)
        alias.symlink_to(credentials)
        fstab.write_bytes(f"//server/compose /mnt/compose cifs ro,cred={alias} 0 0\n".encode())
        provenance = json.dumps({"device_id": "fixture", "sha256": sha256(content).hexdigest()}).encode()
        self.assertTrue(fstab_uses_smb_credentials(fstab.read_bytes(), credentials))
        with (
            patch("onboardrr.remote.retire_host.private_smb_file",
                  side_effect=[(provenance, None), (content, None), (provenance, None), (b"edited", None)]),
            patch.object(Path, "lstat", return_value=type("Metadata", (), {"st_mode": 0o40700, "st_uid": 0})()),
            patch("onboardrr.remote.retire_host.fstab_uses_smb_credentials", return_value=True),
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            result = retire_smb_file(credentials, "fixture", fstab, set(), apply=True)
            self.assertEqual(result, {"status": "in-use"})
            result = retire_smb_file(credentials, "fixture", fstab, set(), apply=True)
            self.assertEqual(result, {"status": "changed"})
            run.assert_not_called()
        self.assertEqual(credentials.read_bytes(), content)

    def test_shell_retirement_preserves_other_bytes_and_private_backup(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / ".bashrc"
        before = b"alias personal='pwd'\r\n" + ALIASES + b"# trailing comment without newline"
        path.write_bytes(before)
        path.chmod(0o640)
        self.assertEqual(retire_shell_aliases(path, "lab", "raspberry-pi", apply=False), {"status": "eligible"})
        self.assertEqual(path.read_bytes(), before)
        result = retire_shell_aliases(path, "lab", "raspberry-pi", apply=True)
        self.assertEqual(result["status"], "removed")
        self.assertEqual(path.read_bytes(), b"alias personal='pwd'\r\n# trailing comment without newline")
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        backup = Path(result["backup"])
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(retire_shell_aliases(path, "lab", "raspberry-pi", apply=True), {"status": "absent"})

    def test_shell_retirement_recognizes_both_dcu_alias_versions(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = root / ".bashrc"
        for alias in (
            b"""alias dcu='bash "$HOME/scripts/docker-env-generate-and-up.sh" lab'""",
            b"alias dcu='/usr/local/bin/onboardrr-dcu'",
        ):
            with self.subTest(alias=alias):
                path.write_bytes(ALIASES.replace(b"# END", alias + b"\n# END"))
                self.assertEqual(retire_shell_aliases(path, "lab", "raspberry-pi", apply=False), {"status": "eligible"})

    def test_shell_retirement_protects_edited_ambiguous_or_linked_files(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / ".bashrc"
        for content in (ALIASES.replace(b"compose/lab", b"compose/other"), ALIASES * 2,
                        ALIASES.replace(b"# END ONBOARDRR MANAGED BLOCK\n", b"")):
            with self.subTest(content=content):
                path.write_bytes(content)
                self.assertEqual(retire_shell_aliases(path, "lab", "raspberry-pi", apply=True), {"status": "review"})
                self.assertEqual(path.read_bytes(), content)
        hardlink = root / "other"
        os.link(path, hardlink)
        with self.assertRaisesRegex(ValueError, "regular file owned"):
            retire_shell_aliases(path, "lab", "raspberry-pi", apply=True)

    def test_invalid_shell_device_is_rejected_before_touching_operator_files(self):
        shell = Path(self.enterContext(TemporaryDirectory())) / ".bashrc"
        shell.write_bytes(ALIASES)
        with self.assertRaisesRegex(ValueError, "device name"):
            retire_shell_aliases(shell, "not/a-device", "raspberry-pi", apply=True)
        self.assertEqual(shell.read_bytes(), ALIASES)

    def test_fstab_plan_preserves_unrelated_bytes_and_rejects_ambiguous_entries(self):
        self.assertEqual(fstab_plan(KEEP + ENTRY, {MOUNT: (SOURCE, "nfs4")}), KEEP)
        for raw in (ENTRY * 2, ENTRY.replace(b"/onboardrr-lab", b"/another-device")):
            with self.assertRaisesRegex(ValueError, "conflicting or duplicate fstab"):
                fstab_plan(KEEP + raw, {MOUNT: (SOURCE, "nfs4")})
        escaped = b"//nas/compose /home/Lab\\040User/.docker/compose cifs defaults 0 0\n"
        self.assertEqual(fstab_plan(KEEP + escaped, {
            "/home/Lab User/.docker/compose": ("//nas/compose", "cifs"),
        }), KEEP)

    def test_apply_unmounts_then_backs_up_and_is_safe_to_repeat(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        fstab.chmod(0o644)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": True, "apply": True}
        agent = {"id": "agent", "running": True, "auto_restart": True, "can_stop": True}
        stopped = {**agent, "running": False, "auto_restart": False}
        with (
            patch("onboardrr.remote.retire_host.inspect_mount", side_effect=[True, True, True, False, False, False]),
            patch("onboardrr.remote.retire_host.inspect_containers", side_effect=[
                (agent, False), (agent, False), (stopped, False), (None, False),
            ]),
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            preview = detach(fstab, {**request, "apply": False})
            run.assert_not_called()
            self.assertTrue(preview["fstab_change"])
            self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)
            applied = detach(fstab, request)
            self.assertEqual(applied["periphery_status"], "stopped")
            self.assertFalse(applied["periphery_running"])
            self.assertEqual(run.call_args_list[0].args, ("docker", "update", "--restart=no", "--", "agent"))
            self.assertEqual(run.call_args_list[1].args, ("docker", "stop", "--", "agent"))
            self.assertEqual(run.call_args_list[2].args, ("umount", "--", MOUNT))
            retry = detach(fstab, request)
            self.assertEqual(retry["periphery_status"], "absent")
            self.assertIsNone(retry["fstab_backup"])
        backup = Path(applied["fstab_backup"])
        self.assertEqual(backup.read_bytes(), KEEP + ENTRY)
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)
        self.assertEqual(fstab.read_bytes(), KEEP)
        self.assertEqual(os.stat(fstab).st_mode & 0o777, 0o644)

    def test_outbound_preview_identifies_running_agent_and_requires_matching_deployment(self):
        container = {
            "Id": "agent", "Name": "/komodo-agent", "State": {"Running": True},
            "Config": {
                "Labels": {"com.docker.compose.project": "komodo", "com.docker.compose.service": "komodo-agent",
                           "com.docker.compose.project.config_files": OUTBOUND},
                "Env": ["PERIPHERY_CONNECT_AS=lab", "PERIPHERY_SERVER_ENABLED=false",
                        "PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key"],
            },
            "HostConfig": {"PortBindings": {}, "RestartPolicy": {"Name": "unless-stopped"}},
            "Mounts": [{"Type": "bind", "Source": MOUNT, "Destination": MOUNT},
                       {"Type": "bind", "Source": str(Path(OUTBOUND).parent / "keys"),
                        "Destination": "/config/keys"}],
        }
        mounts = {MOUNT: (SOURCE, "nfs4")}
        with patch("onboardrr.remote.retire_host.run") as run:
            for owned, stop, expected_attached in ((True, False, True), (False, True, True), (True, True, False)):
                run.side_effect = [b"agent", json.dumps([container]).encode()]
                agent, attached = inspect_containers(mounts, None, stop, outbound_file=OUTBOUND,
                                                     device="lab", owns_outbound=owned)
                self.assertTrue(agent["running"])
                self.assertEqual(agent["can_stop"], owned)
                self.assertEqual(attached, expected_attached)
            container["Config"]["Env"][0] = "PERIPHERY_CONNECT_AS=another-device"
            run.side_effect = [b"agent", json.dumps([container]).encode()]
            self.assertEqual(inspect_containers(mounts, None, False, outbound_file=OUTBOUND,
                                                device="lab", owns_outbound=True), (None, True))
            run.side_effect = [b"agent", json.dumps([container]).encode()]
            with self.assertRaisesRegex(ValueError, "recorded deployment"):
                inspect_containers(mounts, None, True, outbound_file=OUTBOUND, device="lab", owns_outbound=True)

    def test_unconfirmed_stop_preserves_network_mount_and_fstab(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": True,
                   "apply": True, "network": {"name": "lab"}}
        agent = {"id": "agent", "running": True, "auto_restart": True, "can_stop": True}
        stopped = {**agent, "running": False, "auto_restart": False}
        for changed in ({"running": True}, {"auto_restart": True}, {"id": "replacement"}):
            with (
                self.subTest(changed=changed),
                patch("onboardrr.remote.retire_host.inspect_mount", return_value=True),
                patch("onboardrr.remote.retire_host.inspect_containers",
                      side_effect=[(agent, False), ({**stopped, **changed}, False)]),
                patch("onboardrr.remote.retire_host.network_status", return_value=("eligible", "id")),
                patch("onboardrr.remote.retire_host.run") as run,
            ):
                report = detach(fstab, request)
                self.assertIn("periphery-stop-unconfirmed", report["blockers"])
                self.assertNotIn("periphery_status", report)
                self.assertEqual([call.args[:2] for call in run.call_args_list], [("docker", "update"), ("docker", "stop")])
                self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_reused_outbound_agent_is_never_stopped(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        agent = {"id": "agent", "running": True, "auto_restart": True, "can_stop": False}
        with (
            patch("onboardrr.remote.retire_host.inspect_mount", return_value=True),
            patch("onboardrr.remote.retire_host.inspect_containers", return_value=(agent, True)),
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            report = detach(fstab, {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": True, "apply": True})
        self.assertTrue(report["periphery_running"])
        self.assertIn("periphery-not-owned", report["blockers"])
        self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)
        run.assert_not_called()

    def test_network_eligibility_requires_a_recorded_id_owner_and_no_other_endpoint(self):
        identifier = "a" * 64
        request = {"name": "lab", "ids": ["b" * 64, identifier], "device_id": "fixture"}
        details = {"Name": "lab", "Id": identifier, "Driver": "bridge", "Scope": "local",
                   "Labels": {"onboardrr.device-id": "fixture"}, "Containers": {"active": {}}}
        with patch("onboardrr.remote.retire_host.run") as run:
            for owner, agent, expected in (("other", "active", "identity-mismatch"), ("fixture", None, "in-use"),
                                           ("fixture", "active", "eligible")):
                details["Labels"]["onboardrr.device-id"] = owner
                run.side_effect = [identifier.encode(), json.dumps([details]).encode()]
                self.assertEqual(network_status(request, agent)[0], expected)

    def test_network_removal_rechecks_the_original_id_before_removing_it(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP)
        recorded, replacement = "a" * 64, "b" * 64
        request = {"mounts": {}, "stop_periphery": False, "apply": True,
                   "network": {"name": "lab", "ids": [recorded, replacement], "device_id": "fixture"}}
        with (
            patch("onboardrr.remote.retire_host.inspect_containers", return_value=(None, False)),
            patch("onboardrr.remote.retire_host.network_status",
                  side_effect=[("eligible", recorded), ("eligible", replacement)]) as inspect,
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            self.assertIn("docker-network-identity-mismatch", detach(fstab, request)["blockers"])
            run.assert_not_called()
            inspect.side_effect = [("eligible", recorded), ("eligible", recorded), ("absent", None)]
            self.assertEqual(detach(fstab, request)["network"], "removed")
            run.assert_called_once_with("docker", "network", "rm", "--", recorded)
        self.assertEqual(fstab.read_bytes(), KEEP)

    def test_network_must_report_its_endpoints_before_it_is_eligible_for_removal(self):
        identifier = "a" * 64
        network = {"name": "lab", "ids": [identifier], "device_id": "fixture"}
        details = {"Name": "lab", "Id": identifier, "Driver": "bridge", "Scope": "local",
                   "Labels": {"onboardrr.device-id": "fixture"}}
        with patch("onboardrr.remote.retire_host.run") as run:
            for fields in ({}, {"Containers": []}):
                run.side_effect = [identifier.encode(), json.dumps([{**details, **fields}]).encode()]
                with self.subTest(fields=fields):
                    self.assertNotEqual(network_status(network)[0], "eligible")

    def test_network_becoming_busy_does_not_report_detached_and_retry_is_safe(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP)
        network = {"name": "lab", "ids": ["a" * 64], "device_id": "fixture"}
        request = {"mounts": {}, "stop_periphery": False, "apply": True, "network": network}
        with (patch("onboardrr.remote.retire_host.inspect_containers", return_value=(None, False)),
              patch("onboardrr.remote.retire_host.run", return_value=b"") as run):
            with patch("onboardrr.remote.retire_host.network_status",
                       side_effect=[("eligible", "owned"), ("in-use", "owned")]):
                report = detach(fstab, request)
                self.assertEqual(report["blockers"], ["docker-network-in-use"])
                self.assertNotEqual(report.get("status"), "detached")
            run.assert_not_called()
            retry = detach(fstab, request)
            self.assertEqual((retry["status"], retry["network"]), ("detached", "absent"))
            self.assertEqual(run.call_count, 1)

    def test_periphery_stop_rejects_an_unowned_compose_overlay(self):
        owned = f"/home/operator/.docker/compose/lab/{COMPOSE}"
        labels = {"com.docker.compose.project": "komodo", "com.docker.compose.service": "komodo-agent",
                  "com.docker.compose.project.config_files": f"{owned},/srv/other.yml"}
        agent = {"Id": "agent", "Name": "/komodo-agent", "Config": {"Labels": labels}, "State": {"Running": True},
                 "HostConfig": {"RestartPolicy": {"Name": "always"}}, "Mounts": []}
        with (patch("onboardrr.remote.retire_host.run", side_effect=[b"agent", json.dumps([agent]).encode()]),
              self.assertRaisesRegex(ValueError, "recorded deployment")):
            inspect_containers({}, owned, True, outbound_file=OUTBOUND, device="lab")

    def test_retirement_request_survives_sudo_that_does_not_consume_the_password(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        sudo = root / "sudo"
        sudo.write_text('#!/bin/sh\nshift 4\nexec "$@"\n')
        sudo.chmod(0o700)
        (root / "python3").symlink_to(sys.executable)
        (root / "retire_host.py").write_text("import json, sys\nprint(json.dumps(json.loads(sys.argv[1])))\n")
        identifier = "a" * 64
        device = {"name": "lab", "id": "fixture", "profile": "raspberry-pi", "ssh_user": "operator"}
        plan = {"actions": [{"kind": "docker-network", "reference": f"lab/{identifier}", "action": "remove"}]}

        def remote(client, command, request, *, timeout):
            result = subprocess.run(["/bin/sh", "-c", command], input=request, capture_output=True, timeout=10, check=False,
                                    env={**os.environ, "PATH": f"{root}{os.pathsep}{os.environ['PATH']}"})
            return result.returncode, result.stdout

        with (
            patch("onboardrr.host_retirement.retirement_plan", return_value=plan),
            patch("onboardrr.host_retirement.ensure_stacks_detached"),
            patch("onboardrr.ssh.REMOTE", root),
            patch("onboardrr.ssh.load_public_key"),
            patch("onboardrr.ssh.agent_identity", return_value=nullcontext()),
            patch("onboardrr.ssh.connect", return_value=nullcontext()),
            patch("onboardrr.ssh.command", side_effect=remote),
        ):
            report = retire_host(root / "inventory.sqlite3", device, None, None, None, cifs_source=None,
                                 nfs_source=None, stop_periphery=False, apply=True, password="fixture-password",
                                 remove_network=True)
        self.assertEqual(report["network"]["ids"], [identifier])
        self.assertNotIn("fixture-password", json.dumps(report))

    def test_interrupted_unmount_leaves_fstab_available_for_retry(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}
        with (
            patch("onboardrr.remote.retire_host.inspect_mount", return_value=True),
            patch("onboardrr.remote.retire_host.inspect_containers", return_value=(None, False)),
            patch("onboardrr.remote.retire_host.run", side_effect=ValueError("mount busy")),
            self.assertRaisesRegex(ValueError, "mount busy"),
        ):
            detach(fstab, request)
        self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_detachment_rechecks_the_mount_after_stopping_periphery_before_unmounting(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        agent = {"id": "owned", "running": True, "auto_restart": False, "can_stop": True}
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": True, "apply": True}
        with (
            patch("onboardrr.remote.retire_host.inspect_containers",
                  side_effect=[(agent, False), ({**agent, "running": False}, False)]),
            patch("onboardrr.remote.retire_host.inspect_mount",
                  side_effect=[True, ValueError("foreign mount")]),
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "foreign mount"):
                detach(fstab, request)
            self.assertEqual([op.args for op in run.call_args_list], [("docker", "stop", "--", "owned")])
        self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_incomplete_container_inventory_does_not_authorize_detachment(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}
        stopped = {"Id": "other", "Config": {}, "State": {"Running": False}}
        for rows in ([], [stopped], [stopped, stopped]):
            with (self.subTest(rows=rows), patch("onboardrr.remote.retire_host.inspect_mount", return_value=False),
                  patch("onboardrr.remote.retire_host.run", side_effect=[b"first second", json.dumps(rows).encode()])):
                with self.assertRaisesRegex(ValueError, "inventory"):
                    detach(fstab, request)
                self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_detachment_entrypoint_retries_daemon_reload_and_only_uses_the_local_docker_engine(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        locations = {"/etc/fstab": fstab, "/run/systemd/system": root}
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}
        command = self.enterContext(patch("subprocess.run"))
        inherited = {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "tcp://other.invalid:2375"}
        self.enterContext(patch.dict(os.environ, inherited))

        def sandbox_path(value):
            if value in locations:
                return locations[value]
            local = type(root)(value)
            self.assertEqual(local.parent, root)
            return local

        def invoke(reload_status):
            output = io.StringIO()
            absent = subprocess.CompletedProcess([], 1, b"", b"")
            command.side_effect = [
                absent, subprocess.CompletedProcess([], 0, b"", b""), absent,
                subprocess.CompletedProcess([], reload_status, b"", b"private diagnostic"),
            ]
            with (patch.object(sys, "argv", ["python3"]), patch.object(sys, "stdin", io.StringIO(json.dumps(request))),
                  patch("pathlib.Path", side_effect=sandbox_path), redirect_stdout(output)):
                runpy.run_path(str(ssh.REMOTE / "retire_host.py"), run_name="__main__")
            return json.loads(output.getvalue())

        self.assertEqual(invoke(1), {"error": "systemctl failed during host detachment."})
        self.assertEqual(fstab.read_bytes(), KEEP)
        self.assertEqual(invoke(0)["status"], "detached")
        backup, = root.glob("onboardrr-fstab-backup-*")
        self.assertEqual(backup.read_bytes(), KEEP + ENTRY)
        self.assertEqual([op.args[0][0] for op in command.call_args_list], ["findmnt", "docker", "findmnt", "systemctl"] * 2)
        for op in command.call_args_list:
            if op.args[0][0] == "docker":
                env = op.kwargs.get("env") or os.environ
                self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
                self.assertNotIn("DOCKER_CONTEXT", env)

    def test_new_container_or_mount_during_stop_preserves_mount_and_fstab(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": True, "apply": True}
        agent = {"id": "owned", "running": True, "auto_restart": False, "can_stop": True}
        with (
            patch("onboardrr.remote.retire_host.inspect_containers", side_effect=[
                (agent, False), (None, True), (agent, False), (None, False),
            ]),
            patch("onboardrr.remote.retire_host.inspect_mount", side_effect=[True, False, True]),
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            self.assertEqual(detach(fstab, request)["blockers"], ["container-uses-mount"])
            with self.assertRaisesRegex(ValueError, "became active"):
                detach(fstab, request)
            self.assertEqual([op.args for op in run.call_args_list], [("docker", "stop", "--", "owned")] * 2)
        self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_fstab_edit_during_unmount_is_preserved_without_creating_a_stale_backup(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        fstab = folder / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        edited = KEEP + ENTRY + b"# added while the volume was being detached\n"
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}
        with (patch("onboardrr.remote.retire_host.inspect_mount", side_effect=[True, True, False]),
              patch("onboardrr.remote.retire_host.inspect_containers", return_value=(None, False)),
              patch("onboardrr.remote.retire_host.run", side_effect=lambda *args: fstab.write_bytes(edited)),
              self.assertRaisesRegex(ValueError, "fstab file changed")):
            detach(fstab, request)
        self.assertEqual(fstab.read_bytes(), edited)
        self.assertEqual(list(folder.iterdir()), [fstab])

    def test_mount_probes_distinguish_absence_from_errors_and_recheck_after_unmount(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}

        def result(source=None, *, status=0, error=b""):
            data = {"filesystems": [{"source": source, "fstype": "nfs4"}]}
            return subprocess.CompletedProcess([], status, json.dumps(data).encode() if source else b"", error)

        for responses, message in (
            ([result(status=1, error=b"denied")], "findmnt failed"),
            ([result("nas:/other")], "does not match"),
            ([result(SOURCE), result(), result(SOURCE), result(), result(SOURCE)], "still active"),
        ):
            with self.subTest(message=message), patch("subprocess.run", side_effect=responses):
                with self.assertRaisesRegex(ValueError, message):
                    detach(fstab, request)
                self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

        with patch("subprocess.run", side_effect=[result(status=1), result(), result(status=1), result()]) as run:
            report = detach(fstab, request)
            self.assertEqual(report["active_mounts"], [])
            self.assertFalse(any(call.args[0][0] == "umount" for call in run.call_args_list))
            self.assertEqual(fstab.read_bytes(), KEEP)

    def test_unrecognized_or_ambiguous_network_blocks_the_entire_detachment(self):
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        network = {"name": "lab", "ids": ["a" * 64], "device_id": "fixture"}
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True, "network": network}
        with patch("onboardrr.remote.retire_host.inspect_mount", return_value=True):
            for ids in (b"b" * 64, b"a" * 64 + b"\n" + b"b" * 64):
                with self.subTest(ids=ids), patch("onboardrr.remote.retire_host.run", side_effect=[b"", ids]) as run:
                    self.assertEqual(detach(fstab, request)["blockers"], ["docker-network-identity-mismatch"])
                    self.assertEqual([call.args[:2] for call in run.call_args_list],
                                     [("docker", "ps"), ("docker", "network")])
                    self.assertEqual(fstab.read_bytes(), KEEP + ENTRY)

    def test_local_baseline_requires_unique_agent_and_operator_paths_even_when_stopped(self):
        labels = {"com.docker.compose.project": "baseline", "com.docker.compose.service": "komodo-agent",
                  "com.docker.compose.project.config_files": "/home/operator/.docker/compose/compose.baseline.yml"}
        agent = {
            "Id": "agent", "Name": "/komodo-agent", "State": {"Running": False},
            "Config": {"Labels": labels, "Env": [
                "PERIPHERY_CONNECT_AS=lab", "PERIPHERY_SERVER_ENABLED=false",
                "PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key",
            ]},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": [{"Type": "volume", "Name": "lab_periphery_data", "Destination": MOUNT},
                       {"Type": "bind", "Source": str(Path(OUTBOUND).parent / "keys"), "Destination": "/config/keys"}],
        }
        request = {"device": "lab", "outbound_operator": "operator", "owns_outbound": True, "mounts": {},
                   "stop_periphery": True, "apply": True}
        fstab = Path(self.enterContext(TemporaryDirectory())) / "fstab"
        fstab.write_bytes(KEEP)
        with (
            patch("pwd.getpwnam", return_value=SimpleNamespace(pw_dir="/home/operator")) as user,
            patch("onboardrr.remote.retire_host.run") as run,
        ):
            inspection = [b"agent", json.dumps([agent]).encode()]
            run.side_effect = inspection
            self.assertEqual(detach(fstab, {**request, "stop_periphery": False})["blockers"], ["periphery-running"])
            user.assert_called_once_with("operator")
            run.side_effect = [b"agent duplicate", json.dumps([agent, {**agent, "Id": "duplicate"}]).encode()]
            with self.assertRaisesRegex(ValueError, "Several"):
                detach(fstab, request)
            labels["com.docker.compose.project.config_files"] = "/home/other/.docker/compose/compose.baseline.yml"
            run.side_effect = [b"agent", json.dumps([agent]).encode()]
            with self.assertRaisesRegex(ValueError, "recorded deployment"):
                detach(fstab, request)
            self.assertTrue(all(call.args[1] in {"ps", "inspect"} for call in run.call_args_list))
            agent["HostConfig"]["RestartPolicy"]["Name"] = "no"
            labels["com.docker.compose.project.config_files"] = "/home/operator/.docker/compose/compose.baseline.yml"
            run.side_effect = [*inspection, b"", b"agent", json.dumps([agent]).encode()]
            self.assertEqual(detach(fstab, request)["periphery_status"], "stopped")
            writes = [call.args for call in run.call_args_list if call.args[1] not in {"ps", "inspect"}]
            self.assertEqual(writes, [("docker", "update", "--restart=no", "--", "agent")])

    def test_retirement_rejects_replaced_fstab_and_preserves_a_concurrent_edit(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fstab = root / "fstab"
        fstab.write_bytes(KEEP + ENTRY)
        alias = root / "alias"
        alias.symlink_to(fstab)
        request = {"mounts": {MOUNT: (SOURCE, "nfs4")}, "stop_periphery": False, "apply": True}
        with self.assertRaisesRegex(ValueError, "regular file"):
            detach(alias, request)
        edited = KEEP + ENTRY + b"# new operator setting\n"
        with (
            patch("onboardrr.remote.retire_host.inspect_mount", return_value=False),
            patch("onboardrr.remote.retire_host.run", return_value=b""),
            patch("shutil.copystat", side_effect=lambda *args: fstab.write_bytes(edited)),
            self.assertRaisesRegex(ValueError, "changed during retirement"),
        ):
            detach(fstab, request)
        self.assertEqual(fstab.read_bytes(), edited)
        self.assertEqual(list(root.glob(".onboardrr-fstab-*")), [])


class SmbCredentialRetirementTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = root / "private" / "lab-goku.smb"
        self.path.parent.mkdir(mode=0o700)
        self.marker = self.path.with_name(self.path.name + ".onboardrr")
        self.fstab = root / "fstab"
        self.fstab.write_bytes(KEEP)
        self.path.write_bytes(b"fixture")
        self.marker.write_text(json.dumps({"device_id": "device", "sha256": sha256(b"fixture").hexdigest()}))
        for path in (self.path, self.marker):
            path.chmod(0o600)
        # Simulate root ownership only, keeping real file identities, modes and timestamps.
        lstat, fstat = Path.lstat, os.fstat

        def root_owned(info):
            fields = ("st_ctime_ns", "st_dev", "st_ino", "st_mode", "st_nlink", "st_size")
            return SimpleNamespace(st_uid=0, **{key: getattr(info, key) for key in fields})

        self.enterContext(patch.object(Path, "lstat", lambda path: root_owned(lstat(path))))
        self.enterContext(patch("os.fstat", lambda fd: root_owned(fstat(fd))))
        self.probe = self.enterContext(patch("onboardrr.remote.retire_host.run", return_value=None))

    def retire(self, apply=True):
        return retire_smb_file(self.path, "device", self.fstab, {"/home/operator/scripts"}, apply=apply)["status"]

    def test_replaced_ownership_marker_during_mount_probe_preserves_both_files(self):
        def replace_marker(*args, **kwargs):
            self.marker.write_text('{"device_id":"other"}')

        self.probe.side_effect = replace_marker
        with self.assertRaisesRegex(ValueError, "changed during retirement"):
            self.retire()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.marker.read_text(), '{"device_id":"other"}')

    def test_new_fstab_reference_during_mount_probe_preserves_both_files(self):
        def update_fstab(*args, **kwargs):
            self.fstab.write_text(f"//nas/another /mnt/storage cifs credentials={self.path} 0 0\n")

        self.probe.side_effect = update_fstab
        self.assertEqual(self.retire(), "in-use")
        self.assertTrue(self.path.exists() and self.marker.exists())

    def test_smb_credential_appearing_while_cleaning_an_orphan_marker_is_preserved(self):
        self.path.unlink()

        def reappear(*args, **kwargs):
            self.path.write_bytes(b"replacement")

        self.probe.side_effect = reappear
        with self.assertRaisesRegex(ValueError, "changed during retirement"):
            self.retire()
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.path.read_bytes(), b"replacement")

    def test_smb_file_growing_after_stat_is_not_read_as_an_ownership_record(self):
        fstat = os.fstat

        def grow(fd):
            initial = fstat(fd)
            self.marker.write_bytes(b"x" * 1025)
            return initial

        with patch("os.fstat", side_effect=grow), self.assertRaisesRegex(ValueError, "expected size"):
            self.retire()
        self.assertTrue(self.path.exists() and self.marker.exists())
        self.probe.assert_not_called()

    def test_smb_entrypoint_checks_operator_home_and_root_and_redacts_probe_errors(self):
        home = self.fstab.parent / "operator"
        locations = {"/etc/onboardrr": self.path.parent, "/etc/fstab": self.fstab, str(home): home}
        request = {"operation": "smb", "device": "lab", "operator": "operator", "device_id": "device", "apply": True}
        self.fstab.write_text(f"//nas/other /mnt/other cifs cred={home}/other.smb 0 0\n")
        command = self.enterContext(patch("subprocess.run"))
        user = self.enterContext(patch("pwd.getpwnam", return_value=SimpleNamespace(pw_dir=str(home))))

        def invoke(uid):
            output = io.StringIO()
            with (patch.object(sys, "argv", ["python3", json.dumps(request)]), redirect_stdout(output),
                  patch("os.geteuid", return_value=uid), patch("pathlib.Path", side_effect=locations.__getitem__)):
                runpy.run_path(str(ssh.REMOTE / "retire_host.py"), run_name="__main__")
            return json.loads(output.getvalue())

        self.assertIn("sudo", invoke(1000)["error"])
        user.assert_not_called()
        command.assert_not_called()
        locations[str(home / "other.smb")] = home / "other.smb"
        command.side_effect = OSError("private diagnostic")
        result = invoke(0)
        self.assertIn("error", result)
        self.assertNotIn("private diagnostic", str(result))
        command.side_effect = None
        active = json.dumps({"filesystems": [{"target": str(home / ".docker/compose")}]}).encode()
        command.return_value = subprocess.CompletedProcess([], 0, active, b"")
        self.assertEqual(invoke(0), {"status": "in-use"})
        self.assertTrue(self.path.exists() and self.marker.exists())
        command.return_value = subprocess.CompletedProcess([], 1, active, b"")
        self.assertEqual(invoke(0), {"error": "findmnt failed during host detachment."})
        self.assertTrue(self.path.exists() and self.marker.exists())

    def test_refuses_unverified_files_and_an_unexpected_access_mode(self):
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.retire()
        for marker in ("broken", '{"device_id":"device","sha256":"bad"}', '{"device_id":"other"}'):
            self.marker.write_text(marker)
            self.assertEqual(self.retire(), "unverified")
        self.marker.unlink()
        self.assertEqual(self.retire(), "unverified")
        self.path.parent.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "directory must be private"):
            self.retire()
        self.assertEqual(self.path.read_bytes(), b"fixture")
        self.probe.assert_not_called()

    def test_unmounted_verified_credential_is_removed_once_and_never_while_in_use(self):
        self.probe.return_value = b'{"filesystems":[{"target":"/home/operator/scripts"}]}'
        self.assertEqual(self.retire(), "in-use")
        self.probe.return_value = b'{"filesystems":[{"target":"/other"}]}'
        self.assertEqual(self.retire(apply=False), "eligible")
        self.assertTrue(self.path.exists() and self.marker.exists())
        self.assertEqual(self.retire(), "removed")
        self.assertFalse(self.path.exists() or self.marker.exists())
        self.assertEqual(self.retire(), "absent")
        self.path.parent.rmdir()
        self.assertEqual(self.retire(), "absent")

    def test_replacement_during_mount_check_is_preserved_and_orphan_marker_is_recoverable(self):
        def replace(*args, **kwargs):
            self.fstab.replace(self.path)

        self.probe.side_effect = replace
        with self.assertRaisesRegex(ValueError, "changed during retirement"):
            self.retire()
        self.assertEqual(self.path.read_bytes(), KEEP)
        self.assertTrue(self.marker.exists())
        self.path.replace(self.fstab)
        self.probe.side_effect = None
        self.assertEqual(self.retire(), "absent")
        self.assertFalse(self.marker.exists())


class HostRetirementControllerTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.home / "inventory.sqlite3"
        self.device = Inventory(self.db).add("lab", "lab.local", "operator", 22, PROFILE)
        self.runs = RunStore(self.db)
        self.run_id = self.runs.open("lab")["id"]
        self.runs.complete_step(self.run_id, "ssh")
        self.komodo = Mock()
        self.komodo._request.return_value = []
        self.enterContext(patch.object(ssh, "load_public_key"))
        self.enterContext(patch.object(ssh, "agent_identity", return_value=nullcontext()))
        self.connection = self.enterContext(patch.object(ssh, "connect", return_value=nullcontext()))
        self.command = self.enterContext(patch.object(ssh, "command", return_value=(0, b"{}")))

    def retire(self, **options):
        inputs = {"cifs_source": None, "nfs_source": None, "apply": True, "password": None, "stop_periphery": False}
        return retire_host(self.db, self.device, self.komodo, None, None, **(inputs | options))

    def test_refuses_unowned_mount_network_and_periphery_without_opening_ssh(self):
        for options, message in (
            ({"nfs_source": SOURCE}, "ownership"), ({"cifs_source": "//nas/compose"}, "single owned"),
            ({"nfs_source": SOURCE + "\n"}, "control characters"), ({"remove_network": True}, "verified ID"),
            ({"stop_periphery": True}, "deployment"), ({}, "expected source"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.retire(**options)
        self.komodo._request.assert_not_called()
        self.connection.assert_not_called()

    def test_nas_rejects_all_linux_retirement_operations_before_ssh(self):
        self.device = {**self.device, "profile": NAS_PROFILE}
        with self.assertRaisesRegex(ValueError, "Linux"):
            self.retire(stop_periphery=True)
        with self.assertRaisesRegex(ValueError, "Linux"):
            retire_shell(self.db, self.device, None, None, apply=True)
        with self.assertRaisesRegex(ValueError, "Linux"):
            retire_smb_credentials(self.db, self.device, None, None, apply=True, password=None)
        self.connection.assert_not_called()

    def test_owned_staging_selects_exact_paths_and_checks_live_stacks_only_on_apply(self):
        self.runs.record_resource(self.run_id, "komodo-registration",
                                  Resource(ResourceKind.KOMODO_SERVER, "a" * 24, Ownership.CREATED))
        self.runs.complete_step(self.run_id, "komodo-registration")
        for filename in (COMPOSE, TEMPLATE):
            self.runs.record_resource(self.run_id, "goku-files", Resource(
                ResourceKind.GOKU_FILE, f"/share/compose/lab/{filename}", Ownership.CREATED))
        self.runs.complete_step(self.run_id, "goku-files")
        cifs = "/home/operator/.docker/compose"
        for path in (cifs, MOUNT):
            self.runs.record_resource(self.run_id, "linux", Resource(ResourceKind.MOUNT, path, Ownership.CREATED))
        options = {"cifs_source": "//nas/compose", "nfs_source": SOURCE, "stop_periphery": True}
        self.assertEqual(self.retire(**options, apply=False)["mode"], "preview")
        self.komodo._request.assert_not_called()
        _, command, payload = self.command.call_args.args
        self.assertFalse(command.startswith("sudo"))
        request = json.loads(payload)
        self.assertEqual(request["mounts"], {cifs: ["//nas/compose", "cifs"], MOUNT: [SOURCE, "nfs4"]})
        self.assertEqual(request["compose_file"], f"{cifs}/lab/{COMPOSE}")
        self.assertEqual(request["outbound_file"], OUTBOUND)
        self.assertTrue(request["owns_outbound"])
        self.komodo._request.side_effect = [[], [{"id": "stack", "info": {"server_id": "a" * 24}}]]
        with self.assertRaisesRegex(ValueError, "Komodo stacks"):
            self.retire(**options)
        self.command.assert_called_once()

    def test_recorded_mount_alone_does_not_authorize_retiring_a_staged_agent(self):
        self.runs.record_resource(self.run_id, "komodo-registration",
                                  Resource(ResourceKind.KOMODO_SERVER, "a" * 24, Ownership.CREATED))
        self.runs.complete_step(self.run_id, "komodo-registration")
        self.runs.complete_step(self.run_id, "goku-files")
        self.runs.record_resource(self.run_id, "linux",
                                  Resource(ResourceKind.MOUNT, "/home/other/.docker/compose", Ownership.REUSED))
        self.retire(stop_periphery=True, apply=False)
        request = json.loads(self.command.call_args.args[2])
        self.assertEqual(request["mounts"], {})
        self.assertIsNone(request["compose_file"])
        self.assertIsNone(request["outbound_file"])
        self.assertEqual(request["outbound_operator"], self.device["ssh_user"])
        self.komodo._request.assert_not_called()

    def test_credential_preview_requires_privilege_and_propagates_only_safe_errors(self):
        def retire():
            return retire_smb_credentials(self.db, self.device, None, None, apply=False, password=None)

        self.command.side_effect = [(1, b"sensitive error"), (0, b'{"error":"File changed"}'),
                                    (0, b'{"status":"eligible"}')]
        with self.assertRaisesRegex(ValueError, "sudo") as error:
            retire()
        self.assertNotIn("sensitive", str(error.exception))
        with self.assertRaisesRegex(ValueError, "File changed"):
            retire()
        self.assertEqual(retire(), {"device": "lab", "mode": "preview", "status": "eligible"})
        _, command, payload = self.command.call_args.args
        self.assertTrue(command.startswith("sudo -n -- "))
        self.assertEqual(json.loads(payload), {"operation": "smb", "device": "lab", "device_id": self.device["id"],
                                               "operator": "operator", "apply": False})

    def test_shell_retirement_uses_operator_account_and_retries_the_remote_entrypoint(self):
        def remote(client, command, payload, **kwargs):
            self.assertFalse(command.startswith("sudo"))
            output = io.StringIO()
            with (patch.object(Path, "home", return_value=self.home), patch.object(sys, "argv", ["python3"]),
                  patch.object(sys, "stdin", io.StringIO(payload.decode())), redirect_stdout(output)):
                runpy.run_path(str(ssh.REMOTE / "retire_host.py"), run_name="__main__")
            return 0, output.getvalue().encode()

        self.command.side_effect = remote
        device = {**self.device, "profile": "server"}
        shell = self.home / ".bashrc"
        shell.write_bytes(ALIASES.replace(b"# END", b"""alias cdconfig='cd "$HOME/.config/docker"'\n# END"""))
        for apply, status in ((False, "eligible"), (True, "removed"), (True, "absent")):
            report = retire_shell(self.db, device, None, None, apply=apply)
            self.assertEqual(report["status"], status)
        self.assertEqual(shell.read_bytes(), b"")
        shell.unlink()
        self.assertEqual(retire_shell(self.db, device, None, None, apply=True)["status"], "absent")
        shell.symlink_to(self.db)
        with self.assertRaisesRegex(ValueError, "regular file"):
            retire_shell(self.db, device, None, None, apply=True)
