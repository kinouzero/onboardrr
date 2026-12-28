import json
import runpy
import subprocess
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr.http_json import HttpStatusError
from onboardrr.primary_storage import StorageEndpoint
from onboardrr.remote import storage_ip_sync as worker
from onboardrr.remote.storage_ip_sync import inspect_storage, repair_mounts
from onboardrr.secrets import OpenBao, publish_host_ipv4, stored_host_ipv4
from onboardrr.storage_ip_sync import sync_storage_ip, update_nfs_client


class HostAddressTest(unittest.TestCase):
    def setUp(self):
        self.bao = OpenBao("https://bao.example", "hosts", "fixture")
        self.request = self.enterContext(patch.object(self.bao.service, "request"))
        self.enterContext(patch("onboardrr.secrets.configured_openbao", return_value=self.bao))
        self.desired = {"value": "192.0.2.5", "nas_client_ipv4": "192.0.2.8"}

    @staticmethod
    def reply(version, **fields):
        return {"data": {"data": fields, "metadata": {"version": version}}}

    def test_create_conflict_rereads_before_patching_both_addresses(self):
        self.request.side_effect = [
            HttpStatusError("OpenBao", "read", 404), HttpStatusError("OpenBao", "create", 409),
            self.reply(3, value="192.0.2.1", unrelated="preserve"), {}, self.reply(4, **self.desired),
        ]
        publish_host_ipv4(self.bao, "lab", "192.0.2.5", nas_client="192.0.2.8")
        calls = self.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["GET", "POST", "GET", "PATCH", "GET"])
        self.assertEqual({call.args[1] for call in calls}, {"/v1/hosts/data/lab/IP"})
        self.assertEqual(calls[1].kwargs["data"], {"options": {"cas": 0}, "data": self.desired})
        self.assertEqual(calls[3].kwargs["data"], {"options": {"cas": 3}, "data": self.desired})

    def test_retry_limit_applies_to_conflicts_and_unconfirmed_writes(self):
        stale = self.reply(1, value="192.0.2.1")
        for update, message in [
            ([HttpStatusError("OpenBao", "patch", 409)], "409"),
            ([{}, stale], "did not confirm"),
        ]:
            with self.subTest(message=message):
                self.request.reset_mock()
                self.request.side_effect = [stale, *update] * 3
                with self.assertRaisesRegex(ValueError, message):
                    publish_host_ipv4(self.bao, "lab", "192.0.2.5")
                self.assertEqual(sum(call.args[0] == "PATCH" for call in self.request.call_args_list), 3)

    def test_unavailable_records_are_distinct_from_insufficient_access(self):
        self.request.side_effect = HttpStatusError("OpenBao", "read", 404)
        self.assertIsNone(stored_host_ipv4("lab"))
        self.request.side_effect = HttpStatusError("OpenBao", "read", 403)
        with self.assertRaisesRegex(HttpStatusError, "403"):
            stored_host_ipv4("lab")
        with self.assertRaisesRegex(ValueError, "hosts/data/lab/IP"):
            publish_host_ipv4(self.bao, "lab", "192.0.2.5")
        self.assertEqual({call.args[0] for call in self.request.call_args_list}, {"GET"})

    def test_invalid_kv_records_cannot_authorize_an_overwrite(self):
        for response in [
            {"data": {"data": []}}, self.reply(True), self.reply(0), {"data": {"data": {}}},
        ]:
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, "KV"):
                self.request.return_value = response
                publish_host_ipv4(self.bao, "lab", "192.0.2.5")
        self.assertEqual({call.args[0] for call in self.request.call_args_list}, {"GET"})
        self.request.return_value = self.reply(1, value="192.0.2.5", nas_client_ipv4=None)
        with self.assertRaisesRegex(ValueError, "IPv4"):
            stored_host_ipv4("lab", nas_client=True)

    def test_invalid_inputs_never_reach_openbao(self):
        for name, address, nas in [("bad/name", "192.0.2.1", None), ("lab", "::1", None), ("lab", "192.0.2.1", "bad")]:
            with self.subTest(name=name, address=address, nas=nas), self.assertRaises(ValueError):
                publish_host_ipv4(self.bao, name, address, nas_client=nas)
        self.request.assert_not_called()


class StorageIpSyncTest(unittest.TestCase):
    def setUp(self):
        self.device = {"name": "lab", "ssh_user": "kinou"}
        self.known_hosts = Path("known_hosts")
        self.storage = StorageEndpoint("goku.local", "192.0.2.2")
        self.report = {"mounts_pending": True, "nfs_exports": ["/docker/komodo/data/lab"],
                       "start_periphery": True, "nfs_client": "192.0.2.15"}

    def test_nfs_authorization_retries_with_sudo_only_when_requested_by_the_selected_nas(self):
        storage = StorageEndpoint("backup.local", "192.0.2.2", "backup", "operator", 2222)
        with (
            patch("onboardrr.storage_ip_sync.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 77), subprocess.CompletedProcess([], 0, stdout="updated\n"),
                subprocess.CompletedProcess([], 0, stdout="ready\n"),
            ]) as execute,
            patch("onboardrr.goku_export.configured_openbao") as bao,
        ):
            bao.return_value.read.return_value = ("operator", "fixture-password")
            args = (storage, "lab", "dedicated", "192.0.2.1", "192.0.2.15")
            self.assertTrue(update_nfs_client(*args))
            self.assertFalse(update_nfs_client(*args))
        bao.return_value.read.assert_called_once()
        self.assertEqual([attempt.kwargs["input"] for attempt in execute.call_args_list],
                         ["", "fixture-password\n", ""])
        for attempt in execute.call_args_list:
            argv = attempt.args[0]
            self.assertEqual(argv[-6:-1], ["-p", "2222", "-l", "operator", "backup.local"])
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertNotIn("fixture-password", str(argv))

    def test_nfs_failures_are_distinguished_without_replaying_the_update(self):
        for failure, message in [
            (subprocess.CompletedProcess([], 13), "recorded client"),
            (subprocess.CompletedProcess([], 14), "roll back"),
            (subprocess.CompletedProcess([], 0, stdout="unexpected"), "verify"),
            (subprocess.TimeoutExpired("ssh", 55), "over SSH"),
        ]:
            with (
                self.subTest(message=message),
                patch("onboardrr.storage_ip_sync.subprocess.run", side_effect=[failure]) as execute,
                self.assertRaisesRegex(ValueError, message),
            ):
                update_nfs_client(self.storage, "lab", "dedicated", None, "192.0.2.15")
            execute.assert_called_once()

    def test_bad_device_name_or_unresolved_nas_never_reaches_a_remote_host(self):
        with (patch("onboardrr.storage_ip_sync.subprocess.run") as execute,
              patch("onboardrr.storage_ip_sync.run_ssh_probe") as probe,
              patch("onboardrr.storage_ip_sync.storage_endpoint", return_value=StorageEndpoint("nas.local", "nas.local"))):
            with self.assertRaisesRegex(ValueError, "valid Periphery device name"):
                update_nfs_client(self.storage, "../lab", "dedicated", None, "192.0.2.15")
            self.assertEqual(sync_storage_ip(Path("inventory"), self.device, self.known_hosts, "192.0.2.20", apply=True), {})
            execute.assert_not_called()
            probe.assert_not_called()

    def test_confirmed_dedicated_export_is_recorded_without_remounting_or_restarting_periphery(self):
        report = {**self.report, "nfs_exports": ["/onboardrr-lab"], "mounts_pending": False, "start_periphery": False}
        with (patch("onboardrr.storage_ip_sync.storage_endpoint", return_value=self.storage),
              patch("onboardrr.storage_ip_sync.run_ssh_probe", return_value=report) as probe,
              patch("onboardrr.storage_ip_sync.stored_host_ipv4", return_value="192.0.2.15"),
              patch("onboardrr.storage_ip_sync.update_nfs_client", return_value=False) as update):
            result = sync_storage_ip(Path("inventory"), self.device, self.known_hosts, "192.0.2.20", apply=True)
        update.assert_called_once_with(self.storage, "lab", "dedicated", "192.0.2.15", "192.0.2.15")
        probe.assert_called_once()
        self.assertEqual(result["storage_ip_sync"]["nfs_exports_updated"], [])
        self.assertEqual(result["storage_ip_sync"]["nfs_client"], "192.0.2.15")

    def test_storage_probe_noop_and_failures_never_trigger_periphery_startup(self):
        with (
            patch("onboardrr.storage_ip_sync.storage_endpoint", return_value=self.storage),
            patch("onboardrr.storage_ip_sync.run_ssh_probe") as probe,
            patch("onboardrr.storage_ip_sync.update_nfs_client") as update,
        ):
            args = (Path("inventory"), self.device, self.known_hosts, "192.0.2.20")
            probe.return_value = {"mounts_pending": False, "nfs_exports": [], "start_periphery": False}
            self.assertEqual(sync_storage_ip(*args, apply=True), {})
            for replies, message in [
                ([ValueError("SSH failed")], "SSH failed"),
                ([{"error": "ambiguous mount"}], "ambiguous mount"),
                ([{**self.report, "nfs_exports": []}, ValueError("sudo")], "passwordless sudo"),
            ]:
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    probe.side_effect = replies
                    sync_storage_ip(*args, apply=True)
            self.assertNotIn("start", [call.kwargs["payload"]["action"] for call in probe.call_args_list])
            update.assert_not_called()

    def test_apply_reauthorizes_the_nas_route_then_repairs_mounts_and_starts_periphery(self):
        operations = []

        def probe(*args, payload, **kwargs):
            operations.append((payload["action"], kwargs["privileged"]))
            return self.report

        def authorize(*args):
            operations.append(args)
            return True

        with (patch("onboardrr.storage_ip_sync.storage_endpoint", return_value=self.storage),
              patch("onboardrr.storage_ip_sync.run_ssh_probe", side_effect=probe),
              patch("onboardrr.storage_ip_sync.stored_host_ipv4", return_value="192.0.2.10"),
              patch("onboardrr.storage_ip_sync.update_nfs_client", side_effect=authorize)):
            result = sync_storage_ip(Path("inventory"), self.device, self.known_hosts, "192.0.2.20", apply=True)

        self.assertEqual(operations, [("inspect", False), (self.storage, "lab", "legacy", "192.0.2.10", "192.0.2.15"),
                                      ("repair", True), ("start", False)])
        self.assertTrue(result["storage_ip_sync"]["mounts_repaired"])
        self.assertEqual(result["storage_ip_sync"]["nfs_exports_updated"], ["/docker/komodo/data/lab"])

    def test_preview_never_mounts_starts_or_writes_the_nas(self):
        with (patch("onboardrr.storage_ip_sync.storage_endpoint", return_value=self.storage),
              patch("onboardrr.storage_ip_sync.run_ssh_probe", return_value=self.report) as probe,
              patch("onboardrr.storage_ip_sync.update_nfs_client") as update):
            result = sync_storage_ip(Path("inventory"), self.device, self.known_hosts, "192.0.2.20", apply=False)
        self.assertEqual(result["storage_ip_sync"], self.report)
        self.assertEqual(probe.call_args.kwargs["payload"]["action"], "inspect")
        probe.assert_called_once()
        update.assert_not_called()

    def test_failed_second_mount_rolls_back_first_and_preserves_fstab(self):
        with TemporaryDirectory() as directory:
            fstab, compose, periphery = (Path(directory) / name for name in ("fstab", "compose", "periphery"))
            fstab.write_text("original\n")
            compose.mkdir()
            periphery.mkdir()
            with (patch.object(worker, "run", side_effect=[response(""), response("", 1), response("")]) as command,
                  self.assertRaisesRegex(ValueError, "Could not mount")):
                repair_mounts(fstab, "original\n", "replacement\n", {compose: False, periphery: False}, "lab")
            command.assert_called_with("umount", str(compose))
            self.assertEqual(fstab.read_text(), "original\n")

    def test_storage_sync_does_not_revive_the_retired_smb_mounts(self):
        shares = ("//goku.local/scripts /home/kinou/scripts cifs _netdev 0 0\n"
                  "//goku.local/compose /home/kinou/.docker/compose cifs _netdev 0 0\n")
        probe = {"storage_ip": "192.0.2.2", "storage_names": ["goku.local"], "device": "lab",
                 "user": "kinou", "action": "repair"}
        with (patch("onboardrr.remote.storage_ip_sync.Path.read_text", return_value=shares),
              patch("onboardrr.remote.storage_ip_sync.shutil.which", return_value=None),
              patch("onboardrr.remote.storage_ip_sync.run") as command):
            self.assertFalse(inspect_storage(probe)["mounts_pending"])
        command.assert_not_called()

    def test_nas_client_is_remembered_independently_of_the_published_ip(self):
        bao = Mock()
        bao.fields_with_version.return_value = ({"value": "192.0.2.20"}, 3)
        bao.read.return_value = ("192.0.2.20", "192.0.2.15")
        publish_host_ipv4(bao, "lab", "192.0.2.20", nas_client="192.0.2.15")
        fields = {"value": "192.0.2.20", "nas_client_ipv4": "192.0.2.15"}
        bao.patch.assert_called_once_with("lab/IP", fields, version=3)
        bao.fields_with_version.return_value = (fields, 4)
        with patch("onboardrr.secrets.configured_openbao", return_value=bao):
            self.assertEqual(stored_host_ipv4("lab", nas_client=True), "192.0.2.15")


def response(data, status=0):
    output = data if isinstance(data, str) else json.dumps(data)
    return subprocess.CompletedProcess([], status, stdout=output, stderr="")


class RemoteStorageSyncTest(unittest.TestCase):
    def setUp(self):
        self.payload = {"storage_ip": "192.0.2.2", "storage_names": ["goku.local"], "device": "lab"}
        self.target = "/share/docker/komodo/data/lab"
        self.entry = f"goku.local:/onboardrr-lab {self.target} nfs4 _netdev 0 0\n"
        self.enterContext(patch.object(worker.shutil, "which", return_value="/usr/bin/docker"))
        self.shell = self.enterContext(patch.object(worker.subprocess, "run"))

    def test_worker_reports_docker_errors_and_timeouts_without_leaking_command_output(self):
        local = response([{"Mounts": [{"Type": "volume", "Name": "lab_periphery_data"}]}])
        failed = subprocess.CompletedProcess([], 1, stderr="private diagnostic")
        request = json.dumps({**self.payload, "action": "inspect"})
        for replies, expected in (
            ([failed], "existing Docker Periphery container"),
            ([local, failed], "local Periphery volume"),
            ([local, subprocess.TimeoutExpired("private diagnostic", 12)], "timed out"),
            ([local, response([{"Driver": "local"}])], None),
        ):
            self.shell.side_effect = replies
            with (self.subTest(expected=expected), patch("sys.stdin", StringIO(request)),
                  patch("sys.stdout", new_callable=StringIO) as output, patch.object(Path, "read_text") as read):
                runpy.run_path(worker.__file__, run_name="__main__")
                report = json.loads(output.getvalue())
                read.assert_not_called()
                if expected:
                    self.assertIn(expected, report["error"])
                    self.assertNotIn("private diagnostic", report["error"])
                else:
                    self.assertFalse(report["mounts_pending"])

    def test_local_volume_skips_nas_checks_and_rejects_an_nfs_volume_using_the_local_name(self):
        agent = response([{"Mounts": [{"Type": "volume", "Name": "lab_periphery_data"}]}])
        for options in (None, {"type": "nfs"}):
            self.shell.side_effect = [agent, response([{"Driver": "local", "Options": options}])]
            with self.subTest(options=options), patch.object(Path, "read_text") as read:
                if options:
                    with self.assertRaisesRegex(ValueError, "local Docker storage"):
                        inspect_storage({**self.payload, "action": "start"})
                else:
                    self.assertFalse(any(inspect_storage({**self.payload, "action": "start"}).values()))
                read.assert_not_called()

    def test_repairs_only_the_dedicated_share_and_preserves_every_other_fstab_field(self):
        old = "# operator shares\nother:/data /media/data nfs4 defaults 0 0\n  " + self.entry
        agent = response([{"Mounts": [{"Type": "bind", "Source": self.target}], "State": {"Running": False}}])
        self.shell.side_effect = [agent, response("", 1), response([{"prefsrc": "192.0.2.35"}])]
        with patch.object(Path, "read_text", return_value=old), patch.object(worker, "repair_mounts") as repair:
            result = inspect_storage({**self.payload, "action": "repair"})
        repair.assert_called_once_with(Path("/etc/fstab"), old, old.replace("goku.local", self.payload["storage_ip"]),
                                       {Path(self.target): False}, "lab")
        self.assertEqual(result, {"mounts_pending": True, "nfs_exports": ["/onboardrr-lab"],
                                  "start_periphery": True, "nfs_client": "192.0.2.35"})

    def test_duplicate_entries_or_foreign_active_mount_prevent_fstab_changes(self):
        for text, active, reason in (
            (self.entry * 2, response("", 1), "Multiple fstab"),
            (self.entry.replace("goku.local", "foreign.local") + self.entry, response("", 1), "Multiple fstab"),
            (self.entry + self.entry.replace("goku.local", "foreign.local"), response("", 1), "Multiple fstab"),
            (self.entry, response("other:/onboardrr-lab nfs4"), "Unexpected mount"),
        ):
            self.shell.side_effect = [response([{}]), active, response([{"prefsrc": "192.0.2.15"}])]
            with (self.subTest(text=text, reason=reason), patch.object(Path, "read_text", return_value=text),
                  patch.object(worker, "repair_mounts") as repair):
                with self.assertRaisesRegex(ValueError, reason):
                    inspect_storage({**self.payload, "action": "repair"})
                repair.assert_not_called()

    def test_legacy_volume_restarts_only_the_stopped_agent_using_the_expected_nas(self):
        for running, nas, expected in ((False, "192.0.2.2", True), (True, "192.0.2.2", False),
                                       (False, "192.0.2.20", False)):
            agent = {"Mounts": [{"Type": "volume", "Name": "existing"}], "State": {"Running": running}}
            volume = {"Options": {"type": "nfs", "device": ":/docker/komodo/data/lab", "o": f"rw,addr={nas}"}}
            self.shell.side_effect = [response([agent]), response([volume]),
                                      response([{"prefsrc": "192.0.2.10"}]), response("")]
            with self.subTest(running=running, nas=nas), patch.object(Path, "read_text", return_value=""):
                result = inspect_storage({**self.payload, "action": "start"})
                self.assertEqual(result["start_periphery"], expected)
                self.assertEqual(self.shell.call_args.args[0] == ("docker", "start", "komodo-agent"), expected)

    def test_unverified_volume_or_local_route_prevents_start_and_start_failure_is_reported(self):
        agent = response([{"Mounts": [{"Type": "volume", "Name": "existing"}], "State": {"Running": False}}])
        volume = response([{"Options": {"type": "nfs4", "device": ":/onboardrr-lab", "o": "addr=192.0.2.2"}}])
        for replies, reason in (
            ([response("", 1)], "inspect the Periphery volume"),
            ([volume, response([{}])], "local IPv4"),
            ([volume, response([{"prefsrc": "192.0.2.20"}]), response("", 1)], "start Periphery"),
        ):
            self.shell.side_effect = [agent, *replies]
            with (self.subTest(reason=reason), patch.object(Path, "read_text", return_value=""),
                  self.assertRaisesRegex(ValueError, reason)):
                inspect_storage({**self.payload, "action": "start"})

    def test_already_normalized_share_needs_no_fstab_rewrite_or_service_reload(self):
        entry = self.entry.replace("goku.local", self.payload["storage_ip"])
        self.shell.side_effect = [response([{}]), response("", 1), response([{"prefsrc": "192.0.2.15"}])]
        with patch.object(Path, "read_text", return_value=entry):
            self.assertTrue(inspect_storage({**self.payload, "action": "inspect"})["mounts_pending"])
        folder = Path(self.enterContext(TemporaryDirectory()))
        fstab, target = folder / "fstab", folder / "lab"
        fstab.write_text(entry)
        with self.assertRaisesRegex(ValueError, "invalid mount"):
            repair_mounts(fstab, entry, entry, {target: False}, "lab")
        target.mkdir()
        self.shell.reset_mock()
        self.shell.side_effect = [response("")]
        repair_mounts(fstab, entry, entry, {target: False}, "lab")
        self.shell.assert_called_once()
        self.assertEqual(self.shell.call_args.args[0][0], "mount")

    def test_daemon_reload_failure_keeps_the_new_fstab_and_working_mount(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        fstab, target = folder / "fstab", folder / "lab"
        fstab.write_text("before")
        target.mkdir()
        self.shell.side_effect = [response(""), response("", 1)]
        with self.assertRaisesRegex(ValueError, "Mounts are active"):
            repair_mounts(fstab, "before", "after", {target: False}, "lab")
        self.assertEqual(fstab.read_text(), "after")
        self.assertEqual([call.args[0][0] for call in self.shell.call_args_list], ["mount", "systemctl"])

    def test_repair_keeps_concurrent_edits_and_rolls_back_only_fresh_mounts(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        fstab, active, new = folder / "fstab", folder / "existing", folder / "new"
        fstab.write_text("external edit\n")
        new.mkdir()
        self.shell.return_value = response("")
        with self.assertRaisesRegex(ValueError, "fstab changed"):
            repair_mounts(fstab, "old\n", "desired\n", {active: True, new: False}, "lab")
        self.assertEqual(fstab.read_text(), "external edit\n")
        self.assertEqual([call.args[0][0] for call in self.shell.call_args_list], ["mount", "umount"])
        self.assertEqual(self.shell.call_args.args[0], ("umount", str(new)))

    def test_repair_preserves_permissions_and_never_hides_local_data(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        fstab, target = folder / "fstab", folder / "lab"
        fstab.write_text("old\n")
        fstab.chmod(0o640)
        target.mkdir()
        (target / "existing").touch()
        with self.assertRaisesRegex(ValueError, "Local data"):
            repair_mounts(fstab, "old\n", "desired\n", {target: False}, "lab")
        self.shell.assert_not_called()
        self.assertEqual(fstab.read_text(), "old\n")
        (target / "existing").unlink()
        self.shell.return_value = response("")
        repair_mounts(fstab, "old\n", "desired\n", {target: False}, "lab")
        self.assertEqual(fstab.read_text(), "desired\n")
        self.assertEqual(fstab.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.shell.call_args.args[0], ("systemctl", "daemon-reload"))
