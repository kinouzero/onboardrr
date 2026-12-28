import io
import json
import runpy
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from onboardrr import platform_topologies
from onboardrr.remote import patroni_watchdog as host


class WatchdogCommandTest(unittest.TestCase):
    @patch.object(host.subprocess, "run")
    def test_commands_strip_output_and_report_failures_without_host_details(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 0, "0us\n"),
                           subprocess.CompletedProcess([], 1, "private output", "private error")]
        self.assertEqual(host.command("systemctl", "show"), "0us")
        with self.assertRaisesRegex(ValueError, "udevadm") as error:
            host.command("udevadm", "control", "--reload")
        self.assertNotIn("private", str(error.exception))


class WatchdogHostTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.sysfs = self.root / "sys"
        self.sysfs.mkdir()
        (self.sysfs / "identity").write_text("Broadcom BCM2835 Watchdog timer\n")
        (self.sysfs / "state").write_text("inactive\n")
        (self.sysfs / "nowayout").write_text("0\n")
        device = Mock()
        device.is_symlink.return_value = False
        device.stat.return_value = Mock(st_mode=stat.S_IFCHR | 0o660, st_uid=0, st_gid=1000, st_rdev=1234)
        self.device = self.enterContext(patch.object(host, "DEVICE", device))
        self.enterContext(patch.object(host, "SYSFS", self.sysfs))
        self.command = self.enterContext(patch.object(host, "command", return_value="0"))
        self.rule = self.root / "watchdog.rules"
        self.enterContext(patch.object(host, "OVERRIDES", {self.rule: "rule"}))

    def test_preview_identifies_missing_configuration(self):
        report = host.inspect()
        self.assertEqual(report["driver"], "Broadcom BCM2835 Watchdog timer")
        self.assertFalse(report["ready"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["pending"], [f"Install {self.rule}."])
        self.assertFalse(self.rule.exists())

    def test_remote_preview_and_failed_apply_return_json_without_system_details(self):
        paths = {"/dev/watchdog0": self.device, "/sys/class/watchdog/watchdog0": self.sysfs,
                 str(host.SYSTEMD): self.root / "system.conf", str(host.UDEV): self.rule}
        for options in ([], ["--apply"]):
            output = io.StringIO()
            with (self.subTest(options=options), patch("sys.argv", ["watchdog", *options]),
                  patch("sys.stdout", output), patch("pathlib.Path", side_effect=paths.__getitem__),
                  patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "0", "")),
                  patch("os.geteuid", side_effect=OSError("private details"))):
                runpy.run_path(host.__file__, run_name="__main__")
                report = json.loads(output.getvalue())
                self.assertFalse(report["ready"])
                if options:
                    self.assertEqual(report["blockers"], ["Could not verify watchdog ownership."])
                else:
                    self.assertEqual(report["blockers"], [])
                    self.assertEqual(len(report["pending"]), 2)
        self.assertFalse(self.rule.exists())

    @patch.object(host.os, "geteuid", return_value=0)
    def test_concurrent_override_change_preserves_existing_and_operator_files(self, _):
        system = self.root / "system.conf"
        system.write_text("system")
        initial = host.inspect()
        self.rule.write_text("operator settings")
        with (patch.object(host, "OVERRIDES", {system: "system", self.rule: "rule"}),
              patch.object(host, "inspect", side_effect=[initial, initial]),
              patch.object(host, "override_status", side_effect=["installed", "conflicting"]),
              patch.object(host, "install_override") as install,
              patch.object(host.os, "chown"), patch.object(host.os, "chmod"),
              self.assertRaisesRegex(ValueError, "previous host settings were restored")):
            host.prepare()
        install.assert_not_called()
        self.assertEqual(system.read_text(), "system")
        self.assertEqual(self.rule.read_text(), "operator settings")

    def test_prepare_stops_before_writes_when_the_device_is_unusable(self):
        for field in ("symlink", "regular", "missing", "unknown-state", "missing-runtime", "timeout"):
            with self.subTest(field=field):
                device = self.device.stat.return_value
                device.st_mode = stat.S_IFREG if field == "regular" else stat.S_IFCHR | 0o660
                self.device.is_symlink.return_value = field == "symlink"
                self.device.stat.side_effect = FileNotFoundError() if field == "missing" else None
                (self.sysfs / "state").write_text("unknown" if field == "unknown-state" else "inactive")
                self.command.return_value = "" if field == "missing-runtime" else "0us"
                self.command.side_effect = subprocess.TimeoutExpired("systemctl", 20) if field == "timeout" else None
                report = host.prepare()
                self.assertFalse(report["ready"])
                self.assertTrue(report["blockers"])
                self.assertFalse(self.rule.exists())

    def test_existing_untrusted_override_blocks_installation_without_overwriting_it(self):
        self.rule.symlink_to(self.sysfs / "identity")
        report = host.prepare()
        self.assertIn(str(self.rule), report["blockers"][0])
        self.assertTrue(self.rule.is_symlink())
        self.assertIn("Broadcom", self.rule.read_text())

    def test_missing_permissions_are_reported_before_sudo_is_required(self):
        device = self.device.stat.return_value
        device.st_gid = 0
        device.st_mode = stat.S_IFCHR | 0o600
        report = host.inspect()
        self.assertEqual((report["group"], report["mode"]), (0, "0600"))
        self.assertTrue(any("Patroni group" in action for action in report["pending"]))
        with patch.object(host.os, "geteuid", return_value=1000), self.assertRaisesRegex(ValueError, "sudo"):
            host.prepare()
        self.assertFalse(self.rule.exists())

    def test_installed_root_override_is_preserved_and_requires_safe_permissions(self):
        self.rule.write_text("rule\n")
        for mode, ready in ((0o644, True), (0o664, False)):
            with self.subTest(mode=mode), patch.object(
                Path, "lstat", return_value=Mock(st_mode=stat.S_IFREG | mode, st_uid=0)
            ):
                report = host.prepare()
                self.assertIs(report["ready"], ready)
                self.assertEqual(bool(report["blockers"]), not ready)
                self.assertNotIn("changed", report)
                self.assertEqual(self.rule.read_text(), "rule\n")

    def test_pid_one_must_hold_the_matching_character_device_even_when_fds_disappear(self):
        device = self.device.stat.return_value
        vanished, regular, other, matching = Mock(), Mock(), Mock(), Mock()
        vanished.stat.side_effect = FileNotFoundError()
        regular.stat.return_value = Mock(st_mode=stat.S_IFREG, st_rdev=device.st_rdev)
        other.stat.return_value = Mock(st_mode=stat.S_IFCHR, st_rdev=3456)
        matching.stat.return_value = device
        entries = [vanished, regular, other]
        with patch.object(Path, "iterdir", return_value=entries):
            self.assertFalse(host.pid_one_owns(device))
            entries.append(matching)
            self.assertTrue(host.pid_one_owns(device))

    def test_installation_preserves_a_file_created_after_preview_and_cleans_staging(self):
        self.rule.write_text("operator settings")
        with self.assertRaises(FileExistsError):
            host.install_override(self.rule, "rule")
        self.assertEqual(self.rule.read_text(), "operator settings")
        self.assertEqual(set(self.root.iterdir()), {self.rule, self.sysfs})

    def test_preview_rejects_an_armed_non_disarmable_or_software_device(self):
        (self.sysfs / "nowayout").write_text("1")
        self.assertIn("disarming", host.inspect()["blockers"][0])
        (self.sysfs / "nowayout").write_text("0")
        (self.sysfs / "identity").write_text("Software Watchdog")
        self.assertIn("hardware watchdog", host.inspect()["blockers"][0])

    @patch.object(host.os, "geteuid", return_value=0)
    def test_non_systemd_ownership_blocks_changes(self, _):
        (self.sysfs / "state").write_text("active")
        with self.assertRaisesRegex(ValueError, "existing service holds"):
            host.prepare()
        self.assertFalse(self.rule.exists())

    @patch.object(host.os, "geteuid", return_value=0)
    @patch.object(host, "pid_one_owns", return_value=False)
    def test_retains_systemd_watchdog_on_another_device(self, *_):
        self.command.return_value = "1min"
        with self.assertRaisesRegex(ValueError, "ownership does not match"):
            host.prepare()
        self.assertFalse(self.rule.exists())

    @patch.object(host.os, "geteuid", return_value=0)
    @patch.object(host, "pid_one_owns", return_value=True)
    def test_handoff_reexecutes_systemd_and_verifies_release(self, *_):
        initial = {"ready": False, "blockers": [], "state": "active", "systemd_runtime": "1min"}
        ready = {"ready": True, "blockers": [], "state": "inactive"}
        with patch.object(host, "inspect", side_effect=[initial, ready]):
            self.assertTrue(host.prepare()["changed"])
        self.assertEqual(self.rule.read_text(), "rule")
        self.command.assert_any_call("systemctl", "daemon-reexec")
        self.command.assert_any_call("udevadm", "control", "--reload")

    @patch.object(host.os, "geteuid", return_value=0)
    def test_waits_for_udev_then_skips_an_already_prepared_device(self, _):
        pending = host.inspect()
        ready = {**pending, "ready": True, "pending": []}
        with (patch.object(host, "inspect", side_effect=[pending, pending, ready, ready]),
              patch.object(host.time, "sleep") as sleep):
            self.command.reset_mock()
            self.assertTrue(host.prepare()["changed"])
            sleep.assert_called_once_with(0.5)
            self.command.reset_mock()
            self.assertEqual(host.prepare(), ready)
            self.command.assert_not_called()
        self.assertEqual(stat.S_IMODE(self.rule.stat().st_mode), 0o644)

    @patch.object(host.os, "geteuid", return_value=0)
    @patch.object(host, "pid_one_owns", return_value=True)
    def test_timeout_restores_systemd_and_reports_an_unverified_rollback(self, *_):
        initial = {**host.inspect(), "state": "active", "systemd_runtime": "1min"}
        after = {**initial, "systemd_runtime": "0"}
        with (patch.object(host, "inspect", side_effect=[initial, after, after]),
              patch.object(host, "override_status", side_effect=["missing", "installed"]),
              patch.object(host.time, "monotonic", side_effect=[0, 9]),
              patch.object(host.os, "chown"), patch.object(host.os, "chmod"),
              self.assertRaisesRegex(ValueError, "rollback could not be verified")):
            host.prepare()
        self.assertFalse(self.rule.exists())
        self.assertEqual(self.command.call_args_list.count(call("systemctl", "daemon-reexec")), 2)

    @patch.object(host.os, "geteuid", return_value=0)
    def test_rollback_leaves_an_override_edited_during_reload_untouched(self, _):
        def edit_rule():
            self.rule.write_text("operator settings")
            raise ValueError("udev")

        with (patch.object(host, "reload_device", side_effect=edit_rule),
              self.assertRaisesRegex(ValueError, "rollback could not be verified")):
            host.prepare()
        self.assertEqual(self.rule.read_text(), "operator settings")

    @patch.object(host.os, "geteuid", return_value=0)
    def test_rollback_does_not_change_permissions_on_a_replaced_device(self, _):
        initial = host.inspect()
        original = self.device.stat.return_value
        self.device.stat.side_effect = [original, Mock(st_rdev=9876)]
        with (patch.object(host, "inspect", return_value=initial),
              patch.object(host, "override_status", side_effect=["missing", "installed"]),
              patch.object(host, "reload_device", side_effect=[ValueError("udev"), None]),
              patch.object(host.os, "chown") as chown, patch.object(host.os, "chmod") as chmod,
              self.assertRaisesRegex(ValueError, "rollback could not be verified")):
            host.prepare()
        chown.assert_not_called()
        chmod.assert_not_called()

    @patch.object(host.os, "geteuid", return_value=0)
    @patch.object(host.os, "chown")
    @patch.object(host.os, "chmod")
    def test_failed_handoff_removes_only_new_configuration(self, chmod, chown, _):
        initial = {"ready": False, "blockers": [], "state": "inactive", "systemd_runtime": "0",
                   "group": 1000, "mode": "0660"}
        with (patch.object(host, "inspect", side_effect=[initial, initial]),
              patch.object(host, "reload_device", side_effect=[ValueError("udev"), None]),
              patch.object(host, "override_status", side_effect=["missing", "installed"]),
              self.assertRaisesRegex(ValueError, "previous host settings were restored")):
            host.prepare()
        self.assertFalse(self.rule.exists())
        chmod.assert_called_once_with(self.device, 0o660)
        chown.assert_called_once_with(self.device, 0, 1000)


class WatchdogTopologyTest(unittest.TestCase):
    def setUp(self):
        self.request = {"name": "lab", "stack": "authentik", "topology": "authentik-ha",
                        "stage_only": False, "apply": True}

    def receipt(self, status, *blockers):
        return json.dumps({"device": "lab", "stack": "authentik", "topology": "authentik-ha",
                           "status": status, "blockers": blockers})

    @patch.object(platform_topologies, "prepare_watchdog")
    @patch.object(platform_topologies.ssh, "script")
    def test_inconsistent_preview_never_prepares_watchdog(self, script, prepare):
        for response in (self.receipt("running"), '{"status":"preview","blockers":[]}'):
            script.side_effect = ['{"ready":false,"blockers":[]}', response]
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, "invalid.*topology"):
                platform_topologies.run_topology(Mock(), self.request, Mock())
            prepare.assert_not_called()

    @patch.object(platform_topologies.ssh, "script")
    def test_invalid_watchdog_reports_never_trigger_an_active_deployment(self, script):
        for report in ([], {"ready": "false", "blockers": []}, {"ready": True, "blockers": ["busy"]}):
            with self.subTest(report=report):
                script.reset_mock()
                script.side_effect = [json.dumps(report), '{"status":"running"}']
                with self.assertRaises(ValueError):
                    platform_topologies.run_topology(Mock(), self.request, Mock())
                script.assert_called_once()

    @patch.object(platform_topologies.ssh, "command")
    @patch.object(platform_topologies.ssh, "script")
    def test_inconsistent_preparation_confirmation_stops_after_the_preview(self, script, command):
        script.side_effect = ['{"ready":false,"blockers":[]}', self.receipt("preview")]
        command.side_effect = [(0, b"0"), (0, b'{"ready":true,"pending":["handoff"],"blockers":[]}')]
        with self.assertRaisesRegex(ValueError, "invalid hardware watchdog report"):
            platform_topologies.run_topology(Mock(), self.request, Mock())
        self.assertFalse(json.loads(script.call_args.args[2])["apply"])

    @patch.object(platform_topologies, "prepare_watchdog")
    @patch.object(platform_topologies.ssh, "script")
    def test_active_install_checks_preview_then_prepares_and_applies(self, script, prepare):
        watchdog_pending = {"ready": False, "blockers": [], "pending": ["handoff"]}
        ready = {"ready": True, "blockers": [], "changed": True}
        script.side_effect = [json.dumps(watchdog_pending), self.receipt("preview"), self.receipt("running")]
        prepare.return_value = ready
        result = platform_topologies.run_topology(Mock(), self.request, Mock())
        self.assertEqual(result["watchdog"], ready)
        self.assertFalse(json.loads(script.call_args_list[1].args[2])["apply"])
        self.assertTrue(json.loads(script.call_args_list[2].args[2])["apply"])
        prepare.assert_called_once()

    @patch.object(platform_topologies, "prepare_watchdog")
    @patch.object(platform_topologies.ssh, "script")
    def test_existing_ready_watchdog_and_stage_never_request_sudo(self, script, prepare):
        for staged, ready in ((False, True), (True, False)):
            with self.subTest(staged=staged):
                status = "staged" if staged else "running"
                script.side_effect = [json.dumps({"ready": ready, "blockers": []}), self.receipt(status)]
                result = platform_topologies.run_topology(
                    Mock(), {**self.request, "stage_only": staged}, Mock())
                self.assertEqual(result["status"], status)
        prepare.assert_not_called()

    @patch.object(platform_topologies, "prepare_watchdog")
    @patch.object(platform_topologies.ssh, "script")
    def test_missing_hardware_and_unrelated_blockers_never_run_compose_up(self, script, prepare):
        for device_errors in (["No hardware"], []):
            with self.subTest(device_errors=device_errors):
                script.side_effect = [json.dumps({"ready": False, "blockers": device_errors}),
                                      self.receipt("preview", "Missing runtime file")]
                result = platform_topologies.run_topology(Mock(), self.request, Mock())
                self.assertIn("Missing runtime file", result["blockers"])
                self.assertFalse(json.loads(script.call_args.args[2])["apply"])
        prepare.assert_not_called()
