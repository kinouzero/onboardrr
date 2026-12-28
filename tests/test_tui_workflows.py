"""Exercise terminal form actions at the CLI boundary without running a terminal."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from onboardrr.cli import build_parser
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from onboardrr.tui import GUIDE, Execution, OnboardrrApp, auto_checklist, command_args
from onboardrr.tui_results import parse_report, summarize


class FormTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = build_parser()

    def setUp(self):
        self.controls = defaultdict(lambda: SimpleNamespace(value="", display=False, selected=[], focus=Mock()))
        self.app = Mock(active=None, devices={"lab": {"name": "lab", "profile": PROFILE}}, device_name="lab")
        self.app.query_one.side_effect = lambda name, widget: self.controls[name]
        self.app.selected_public_key.return_value = "/keys/operator key.pub"
        self.app.runs.latest.return_value = None
        self.controls["#portabase-purge"].value = False

    def submit(self, action, options="", *, apply=True):
        self.app.selected_action = action
        self.controls["#options"].value = options
        self.controls["#options"].display = bool(options)
        event = SimpleNamespace(button=SimpleNamespace(id="apply" if apply else "run"))
        OnboardrrApp.submit(self.app, event)

    def test_reserved_options_and_their_cli_abbreviations_cannot_change_selections(self):
        self.controls["#auto-components"].selected = ["zerobyte"]
        self.controls["#compose-files"].selected = ["compose.lab.yml"]
        self.app.compose_workspace = "/home/operator/.docker/compose"
        for action, options in (
            ("portabase-sync", "--purge-backups"), ("portabase-sync", "--purge"),
            ("auto-uninstall", "--select zerobyte-purge"), ("auto-uninstall", "--sel=zerobyte-purge"),
            ("compose", "--file=compose.other.yml"), ("compose", "--work=/other"), ("compose", "--refresh"),
            ("compose", "--deploy"), ("compose", "--dep"), ("format-usb", "--confirm=/dev/other"),
            ("unmount-usb", "--usb-dev=/dev/other"),
            ("docker", "--sel=openbao-server"), ("prepare", "--component goku-mounts"),
            ("monitoring-agents", "--kind network"), ("beszel", "--comp=wud"),
            ("openbao-raft", "--topology openbao-snapshot"), ("verify-mounts", "--through periphery"),
            ("wifi", "--dis"),
        ):
            with self.subTest(action=action, options=options):
                self.app.reset_mock()
                self.submit(action, options)
                self.app.launch.assert_not_called()
                self.app.push_screen.assert_not_called()
                self.assertTrue(self.app.set_form_error.call_args.args[0])

    def test_only_the_dedicated_unregister_action_can_delete_the_passkey(self):
        device = self.app.devices["lab"]
        for flag in ("--delete-passkey", "--delete", "--del"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "dedicated action"):
                command_args("unregister", device, flag, apply=True)
        for action, expected in (("unregister", False), ("unregister-passkey", True)):
            self.submit(action)
            modal, confirm = self.app.push_screen.call_args.args
            self.assertEqual("--delete-passkey" in modal.message, expected)
            confirm(True)
            parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
            self.assertEqual(parsed.delete_passkey, expected)
            self.assertTrue(parsed.apply)

    def test_compose_uses_the_picker_and_only_requests_deployment_on_apply(self):
        files = ["compose.one.yml", "compose.two.yml"]
        self.controls["#compose-files"].selected = files
        self.app.compose_workspace = "/home/ops user/.docker/compose"
        for apply in (False, True):
            self.submit("compose", "--wud-url https://wud.example.org", apply=apply)
            if apply:
                self.app.push_screen.call_args.args[1](True)
            parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
            self.assertEqual(parsed.file, files)
            self.assertEqual(parsed.workspace, self.app.compose_workspace)
            self.assertEqual(parsed.wud_url, "https://wud.example.org")
            self.assertEqual((parsed.apply, parsed.deploy), (apply, apply))

    def test_archive_deletion_is_confirmed_and_cancellation_does_not_change_the_selection(self):
        selected = ["zerobyte-purge"]
        self.controls["#auto-components"].selected = selected
        self.submit("auto-uninstall")
        self.assertIn("Zerobyte", self.app.set_form_error.call_args.args[0])
        self.app.push_screen.assert_not_called()
        selected.insert(0, "zerobyte")
        self.submit("auto-uninstall")
        modal, confirm = self.app.push_screen.call_args.args
        self.assertIn("Zerobyte", modal.message)
        confirm(False)
        self.app.launch.assert_not_called()
        self.assertEqual(selected, ["zerobyte", "zerobyte-purge"])
        self.submit("auto-uninstall")
        self.app.push_screen.call_args.args[1](True)
        parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
        self.assertEqual(parsed.select, selected)
        self.assertTrue(parsed.apply)

    def test_database_cleanup_is_opt_in_and_keeps_project_scope(self):
        self.submit("portabase-sync", apply=False)
        self.assertNotIn("--purge-backups", self.app.launch.call_args.args[0])
        self.app.reset_mock()
        self.controls["#portabase-purge"].value = True
        project = "01020304-0000-0000-0000-000000000001"
        self.submit("portabase-sync", f"--project {project}")
        modal, confirm = self.app.push_screen.call_args.args
        self.assertIn("backups", modal.message)
        self.app.launch.assert_not_called()
        confirm(True)
        parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
        self.assertTrue(parsed.purge_backups)
        self.assertEqual(parsed.project, project)

    def test_automatic_install_preserves_profiles_pickers_and_sudo_outside_arguments(self):
        self.controls["#auto-components"].selected = ["wifi", "docker", "usb-storage", "periphery"]
        self.controls["#argument"].value = "default"
        self.controls["#wifi-band"].value = "5G"
        self.controls["#usb-device"].value = "/dev/disk/by-id/fixture-part2"
        for field, value in (("usb-mount-point", "/home/lab/usb data"), ("sudo-password", "fixture-password")):
            self.controls["#" + field].display = True
            self.controls["#" + field].value = value
        self.submit("auto-install", "--organization alternate --ask-become-pass")
        arguments, interactive = self.app.launch.call_args.args
        self.assertFalse(interactive)
        self.assertNotIn("fixture-password", arguments)
        self.assertEqual(self.app.launch.call_args.kwargs["sudo_secret"], "fixture-password")
        self.assertEqual(arguments.count("--ask-become-pass"), 1)
        parsed = self.parser.parse_args(arguments)
        self.assertEqual(parsed.organization, "alternate")
        self.assertEqual(parsed.wifi_band, "5G")
        self.assertEqual(parsed.usb_device, self.controls["#usb-device"].value)
        self.assertEqual(parsed.mount_point, "/home/lab/usb data")
        self.assertEqual(parsed.select, ["wifi", "docker", "docker-auth", "usb-storage", "periphery"])
        self.assertTrue({"--nfs-source", "--cifs-source"}.isdisjoint(arguments))

    def test_incomplete_maintenance_forms_never_launch_a_command(self):
        for action, error in (
            ("storage-nas", "Select a NAS"), ("auto-install", "component"), ("compose", "Load the Compose files"),
            ("format-usb", "select a volume"),
        ):
            with self.subTest(action=action):
                self.controls["#usb-device"].value = None
                self.submit(action)
                self.assertIn(error, self.app.set_form_error.call_args.args[0])
                self.app.launch.assert_not_called()
                self.app.push_screen.assert_not_called()

    def test_running_command_blocks_extra_launches_host_changes_and_exit(self):
        self.app.active = Execution(1, "lab", 0)
        self.submit("auto-install")
        for action in (OnboardrrApp.edit_device_profile, OnboardrrApp.load_compose_files,
                       OnboardrrApp.load_usb_devices, OnboardrrApp.action_command_help, OnboardrrApp.action_leave):
            action(self.app)
        self.app.launch.assert_not_called()
        self.app.push_screen.assert_not_called()
        self.app.exit.assert_not_called()
        self.app.active = None
        OnboardrrApp.action_command_help(self.app)
        self.assertIn("--help", self.app.launch.call_args.args[0])
        OnboardrrApp.action_leave(self.app)
        self.app.exit.assert_called_once()

    def test_pick_lists_require_an_ssh_key_before_contacting_the_host(self):
        self.app.selected_public_key.return_value = ""
        for action in (OnboardrrApp.load_compose_files, OnboardrrApp.load_usb_devices):
            with self.subTest(action=action.__name__):
                self.app.reset_mock()
                action(self.app)
                self.assertIn("SSH public key", self.app.set_form_error.call_args.args[0])
                self.app.launch.assert_not_called()

    def test_packaged_launchers_keep_sudo_out_of_argv_and_clear_the_submitted_field(self):
        with tempfile.TemporaryDirectory() as root:
            launcher = Path(root) / "onboardrr"
            launcher.touch()
            for frozen, binary in ((False, str(launcher.resolve())), (True, sys.executable)):
                self.app.sequence = 0
                self.app.selected_action = "prepare"
                self.app.database = Path(root) / "db"
                args = ["prepare", "lab", "--apply", "--ask-become-pass"]
                self.controls["#sudo-password"].value = "fixture"
                with (self.subTest(frozen=frozen), patch.object(sys, "frozen", frozen, create=True),
                      patch.object(sys, "argv", [str(launcher)])):
                    OnboardrrApp.launch(self.app, args, False, sudo_secret="fixture")
                    job, argv, passed = self.app.execute.call_args.args
                    self.assertEqual(argv[0], binary)
                    self.assertEqual(passed, args)
                    self.assertNotIn("fixture", argv)
                    self.assertNotIn("fixture", job.title)
                    self.assertEqual(self.controls["#sudo-password"].value, "")
                    self.assertTrue(self.controls["#run"].disabled)

    def test_host_scoped_actions_are_constructed_with_the_selected_target(self):
        device = self.app.devices["lab"]
        for key, option in (("pangolin", "--site-only"), ("periphery-start", "--bootstrap"),
                            ("reconcile", "--only"), ("unmount-usb", "--unmount")):
            with self.subTest(action=key):
                args = command_args(key, device, "", argument="zero", public_key="key.pub")
                self.assertIn(option, args)
                self.assertIn("lab", args)
        self.assertEqual(command_args("router-pair", None, ""), ["router-pair"])

    def test_revoking_managed_credentials_requires_confirmation_even_with_a_public_key(self):
        self.submit("retire-agent-credentials")
        modal, confirm = self.app.push_screen.call_args.args
        self.assertIn("lab", modal.message)
        self.assertIn("SecretIDs", modal.message)
        confirm(False)
        self.app.launch.assert_not_called()

    def test_critical_retirement_confirms_stopped_containers_and_retains_data(self):
        self.controls["#auto-components"].selected = ["komodo-standby"]
        self.submit("auto-uninstall")
        modal, confirm = self.app.push_screen.call_args.args
        self.assertEqual((modal.title_text, modal.confirm_label), ("Retire critical services?", "Retire selection"))
        self.assertIn("stopped containers on lab", modal.message)
        self.assertIn("Data volumes will be kept", modal.message)
        confirm(False)
        self.app.launch.assert_not_called()
        self.submit("auto-uninstall")
        self.app.push_screen.call_args.args[1](True)
        parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
        self.assertEqual((parsed.command, parsed.device, parsed.select), ("auto-uninstall", "lab", ["komodo-standby"]))
        self.assertTrue(parsed.apply)

    def test_postgres_activation_prompts_for_isolation_in_both_maintenance_and_installation(self):
        self.app.devices["fly"] = {"name": "fly", "profile": PROFILE}
        self.app.device_name = "fly"
        self.controls["#auto-components"].selected = ["platform-replica"]
        for action, option in (("platform-sync", "--activate-pg18 fly"), ("auto-install", "--activate-pg18=fly")):
            with self.subTest(action=action):
                self.app.reset_mock()
                self.submit(action, option, apply=False)
                self.app.push_screen.assert_not_called()
                self.assertNotIn("--apply", self.app.launch.call_args.args[0])
                self.app.launch.reset_mock()
                self.submit(action, option)
                modal, confirm = self.app.push_screen.call_args.args
                self.assertEqual(modal.title_text, "Confirm database activation")
                self.assertEqual(modal.confirm_label, "Start databases")
                self.assertIn("PostgreSQL 18 databases on fly", modal.message)
                self.assertIn("previous writer is isolated", modal.message)
                self.assertIn("authority is verified", modal.message)
                confirm(False)
                self.app.launch.assert_not_called()
                self.submit(action, option)
                self.app.push_screen.call_args.args[1](True)
                parsed = self.parser.parse_args(self.app.launch.call_args.args[0])
                self.assertEqual((parsed.command, parsed.device, parsed.activate_pg18), (action, "fly", "fly"))
                self.assertTrue(parsed.apply)

    def test_docker_step_includes_authentication_and_uses_the_selected_nas_key(self):
        for profile in (PROFILE, SERVER_PROFILE, NAS_PROFILE):
            with self.subTest(profile=profile):
                args = command_args("docker", {"name": "lab", "profile": profile}, "",
                                    public_key="/keys/lab.pub", apply=True)
                parsed = self.parser.parse_args(args)
                self.assertEqual(parsed.command, "auto-install")
                self.assertEqual(parsed.select, ["docker", "docker-auth"])
                self.assertEqual(parsed.public_key, "/keys/lab.pub" if profile == NAS_PROFILE else None)

    def test_selection_is_unchanged_when_the_automatic_mode_needs_a_usb_volume(self):
        selected = ["usb-storage", "wifi"]
        self.controls["#auto-components"].selected = selected
        self.controls["#usb-device"].value = None
        self.submit("auto-install", apply=False)
        self.assertIn("select a volume", self.app.set_form_error.call_args.args[0])
        self.assertEqual(self.controls["#auto-components"].selected, ["usb-storage", "wifi"])
        self.app.launch.assert_not_called()

    def test_command_modes_match_cli_grammar_and_preserve_host_trust(self):
        for action, profile, expected in (
            ("wifi-disable", PROFILE, {"disable": True, "sync": False}),
            ("wifi-sync", PROFILE, {"sync": True, "disable": False}),
            ("unmount-usb", PROFILE, {"unmount": True, "format": False}),
            ("openbao-agent", NAS_PROFILE, {"component": "openbao-agent", "ensure_openbao_agent": True}),
            ("docker-proxy", SERVER_PROFILE, {"kind": ["docker"]}),
            ("monitoring-agents", PROFILE, {"kind": ["monitoring"]}),
            ("newt", NAS_PROFILE, {"kind": ["network"]}),
            ("verify-mounts", SERVER_PROFILE, {"through": "linux"}),
            ("reconcile", PROFILE, {"only": "goku-files"}),
            ("verify", PROFILE, {"skip_monitoring": True}),
            ("wud", NAS_PROFILE, {"component": "wud"}),
        ):
            with self.subTest(action=action):
                argv = command_args(action, {"profile": profile, "name": "lab"}, "", public_key="key.pub",
                                    known_hosts="/trusted hosts", apply=True)
                parsed = self.parser.parse_args(argv)
                self.assertTrue(parsed.apply)
                self.assertEqual(str(parsed.known_hosts), "/trusted hosts")
                for name, value in expected.items():
                    self.assertEqual(getattr(parsed, name), value)

    def test_guide_refuses_incompatible_modes_and_unconfirmed_changes(self):
        for action, options, apply, reason in (
            ("current", "", False, "No runs"), ("register", "", True, "registration"),
            ("prepare", "", False, "compatible host"), ("routes", "", False, "organization"),
            ("compose", "", False, "Compose file"), ("compose", "--file=compose.lab.yml --deploy", False, "Apply"),
            ("usb-storage", "--form", True, "dedicated USB"), ("history", "", True, "support Apply"),
            ("router-dns", "", True, "DNS servers"), ("router-pair", "--servers 192.0.2.1", False, "router"),
        ):
            device = None if action == "prepare" else self.app.devices["lab"]
            with self.subTest(action=action, options=options), self.assertRaisesRegex(ValueError, reason):
                command_args(action, device, options, apply=apply, public_key="key.pub")

    def test_failed_install_resumes_at_the_next_unfinished_prerequisite_without_changing_maintenance(self):
        self.app.devices["lab"]["profile"] = NAS_PROFILE
        self.app.section = "maintenance"
        self.app.selected_action = "compose"
        self.app.query_one.side_effect = None
        run = {"id": "run", "status": "failed", "next_step": "nas-prepare"}
        self.app.runs.latest.return_value = run
        completed = set()
        self.app.runs.component_completed.side_effect = lambda run_id, component: component in completed
        resources = []
        self.app.runs.show.return_value = {"resources": resources}

        def check(stage, recommendation):
            run["next_step"] = stage
            OnboardrrApp.refresh_checkpoint(self.app, follow=True)
            self.assertEqual(self.app.recommended, recommendation)

        check("nas-prepare", "prepare")
        completed.add("system")
        check("nas-prepare", "docker")
        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example.org"}):
            check("komodo-registration", "openbao-agent")
            completed.add("openbao-agent")
            check("komodo-registration", "register")
        check("goku-files", "verify-mounts")
        check("linux", "verify-mounts")
        check("periphery", "periphery-start")
        check("komodo-stacks", "pangolin")
        resources.append({"kind": "pangolin-site"})
        check("komodo-stacks", "docker-proxy")
        completed.add("docker-proxy")
        check("komodo-stacks", "monitoring-agents")
        completed.add("monitoring-agents")
        check("komodo-stacks", "newt")
        # A stopped run can record the final component before committing the step.
        completed.add("newt")
        check("komodo-stacks", "docker-proxy")
        check(None, "current")
        self.app.show_section.assert_not_called()
        self.assertEqual(self.app.selected_action, "compose")

    def test_install_checklist_only_offers_local_periphery_storage(self):
        for profile in (PROFILE, SERVER_PROFILE, NAS_PROFILE):
            with self.subTest(profile=profile):
                choices = auto_checklist("auto-install", {"name": "lab", "profile": profile})
                options = {key for _, key, _ in choices}
                self.assertIn("periphery", options)
                self.assertTrue({"goku", "goku-files", "goku-mounts"}.isdisjoint(options))

    def test_recovery_presets_are_opt_in_and_not_available_on_nas(self):
        def checklist(profile):
            return {key: selected for _, key, selected in auto_checklist("auto-install", {"name": "lab", "profile": profile})}

        for profile in (PROFILE, SERVER_PROFILE):
            options = checklist(profile)
            self.assertFalse(options["platform-recovery"])
            self.assertFalse(options["platform-replica"])
            self.assertNotIn("komodo-standby", options)
        self.assertNotIn("platform-recovery", checklist(NAS_PROFILE))

    def test_preset_keeps_the_organization_and_allows_keyless_preview(self):
        self.controls["#auto-components"].selected = ["platform-recovery"]
        self.controls["#argument"].value = "lab-org"
        self.app.selected_public_key.return_value = ""
        self.submit("auto-install", apply=False)
        argv = self.app.launch.call_args.args[0]
        parsed = self.parser.parse_args(argv)
        self.assertEqual((parsed.select, parsed.organization), (["platform-recovery"], "lab-org"))
        self.assertNotIn("--public-key", argv)

    def test_profile_incompatible_selection_never_falls_back_to_full_default_install(self):
        self.app.devices["lab"]["profile"] = NAS_PROFILE
        self.controls["#auto-components"].selected = ["platform-recovery"]
        self.submit("auto-install")
        self.app.launch.assert_not_called()
        self.assertIn("profile", self.app.set_form_error.call_args.args[0])

    def test_nas_key_enrollment_prepares_entware_before_ssh_install(self):
        args = command_args("bootstrap", {"name": "lab", "profile": NAS_PROFILE}, "", public_key="lab.pub")
        parsed = self.parser.parse_args(args)
        self.assertTrue(parsed.prepare_nas)
        self.assertEqual(str(parsed.public_key), "lab.pub")

    def test_preview_discovers_usb_disks_and_respects_an_explicit_wifi_band(self):
        self.controls["#usb-device"].value = None
        self.submit("usb-storage", apply=False)
        self.assertNotIn("--usb-device", self.app.launch.call_args.args[0])
        self.controls["#wifi-band"].value = "2G"
        self.submit("wifi", "--band 5G", apply=False)
        argv = self.app.launch.call_args.args[0]
        self.assertEqual(argv.count("--band"), 1)
        self.assertEqual(self.parser.parse_args(argv).band, "5G")

    def test_events_from_hidden_controls_do_not_reset_the_open_action(self):
        self.app.selected_action = "compose"
        OnboardrrApp.change_auto_components(self.app)
        self.app.update_controls.assert_not_called()
        self.controls["#detect-dns"].disabled = True
        OnboardrrApp.detect_dns(self.app)
        self.app.run_worker.assert_not_called()
        self.app.section = "maintenance"
        self.controls["#run"].disabled = True
        OnboardrrApp.focus_action(self.app)
        self.controls["#run"].focus.assert_not_called()


class ExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_late_dns_result_does_not_replace_an_edit_or_another_action_argument(self):
        controls = defaultdict(Mock)
        app = Mock()
        app.query_one.side_effect = lambda name, widget: controls[name]
        address = {"host": "lab", "address": "192.0.2.9"}
        with patch("onboardrr.tui.discover_dns", return_value={"servers": [address]}):
            for action, value in (("router-dns", "192.0.2.1"), ("pangolin", "")):
                app.selected_action = action
                controls["#argument"].value = value
                await OnboardrrApp.load_dns_servers(app, "")
                self.assertEqual(controls["#argument"].value, value)
                self.assertFalse(controls["#detect-dns"].disabled)

    async def test_manual_theme_choice_wins_over_pending_system_detection(self):
        app = Mock(theme="graphite", theme_override="graphite")

        def finish_after_choice(_):
            app.theme_override = "graphite"
            return "ivory"

        with patch("onboardrr.tui.asyncio.to_thread", new_callable=AsyncMock, side_effect=finish_after_choice) as detect:
            await OnboardrrApp.sync_system_theme(app)
            detect.assert_not_awaited()
            app.theme_override = None
            await OnboardrrApp.sync_system_theme(app)
            self.assertEqual(app.theme, "graphite")

    async def test_successful_key_install_advances_only_the_matching_guide(self):
        app = Mock(section="guide", device_name="lab", selected_action="bootstrap",
                   run_captured=AsyncMock(return_value=0))
        for name in ("other", "lab"):
            job = Execution(1, "key", 0, stdout='{"status":"installed"}')
            args = ["bootstrap-key", name]
            await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
            if name == "other":
                app.show_section.assert_not_called()
        app.show_section.assert_called_once_with(reset=True)

    async def test_same_name_new_address_during_scan_cannot_restore_an_old_usb_target(self):
        app = Mock(device_name="lab", selected_action="format-usb", devices={"lab": {"host": "192.0.2.1"}})

        def refresh(*args):
            app.devices["lab"] = {"host": "192.0.2.2"}
            return 0

        app.run_captured = AsyncMock(side_effect=refresh)
        report = {"device": "lab", "usb_devices": [{"path": "/dev/disk/by-id/usb-fixture", "size": "1T",
                  "label": "Lab", "filesystem": "ext4", "mountpoints": []}]}
        job = Execution(1, "scan", 0, stdout=json.dumps(report))
        args = ["usb-storage", "lab"]
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        self.assertFalse(job.step_done)
        self.assertIsNone(app.usb_source_host)
        app.query_one.return_value.set_options.assert_not_called()

    async def test_event_pipe_failure_closes_descriptors_before_any_command_runs(self):
        app = Mock(viewing=None)
        loop = asyncio.get_running_loop()
        read_fd, write_fd = os.pipe()
        with (patch("onboardrr.tui.os.pipe", return_value=(read_fd, write_fd)),
              patch.object(loop, "connect_read_pipe", side_effect=OSError("event pipe")),
              patch("asyncio.create_subprocess_exec") as spawn, self.assertRaisesRegex(OSError, "event pipe")):
            await OnboardrrApp.run_captured(app, Execution(1, "test", 0), ["onboardrr", "list"])
        spawn.assert_not_called()
        for fd in (read_fd, write_fd):
            with self.assertRaises(OSError):
                os.fstat(fd)

    async def test_exit_during_cleanup_does_not_mask_the_event_error(self):
        app = Mock(viewing=None, consume_events=AsyncMock(side_effect=ValueError("Invalid terminal event.")))
        child = Mock(returncode=None, stdin=None, stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader(),
                     wait=AsyncMock(return_value=1))
        child.terminate.side_effect = ProcessLookupError
        with (patch("asyncio.create_subprocess_exec", return_value=child),
              self.assertRaisesRegex(ValueError, "Invalid terminal event")):
            await OnboardrrApp.run_captured(app, Execution(1, "test", 0), ["onboardrr", "list"])
        child.wait.assert_awaited_once()

    async def test_dns_discovery_failure_leaves_the_manual_value_and_enables_retry(self):
        controls = defaultdict(Mock)
        app = Mock(selected_action="router-dns")
        app.query_one.side_effect = lambda name, widget: controls[name]
        argument = controls["#argument"]
        argument.value = "192.0.2.1"
        with patch("onboardrr.tui.discover_dns", side_effect=[OSError("offline"), {"servers": []}]):
            for reason in ("offline", "No DNS servers"):
                controls["#detect-dns"].disabled = True
                await OnboardrrApp.load_dns_servers(app, argument.value)
                self.assertIn(reason, controls["#dns-detection"].update.call_args.args[0])
                self.assertFalse(controls["#detect-dns"].disabled)
                self.assertEqual(argument.value, "192.0.2.1")

    async def test_usb_scan_for_the_wizard_can_clear_an_old_selection(self):
        app = Mock(device_name="lab", selected_action="auto-install", run_captured=AsyncMock(return_value=0))
        app.query_one.return_value.selected = ["usb-storage"]
        args = ["usb-storage", "lab"]
        job = Execution(1, "scan", 0, stdout='{"usb_devices":[]}')
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        app.query_one.return_value.set_options.assert_called_once_with([])
        self.assertIsNone(app.usb_source_host)
        self.assertTrue(job.step_done)
        app.action_close_results.assert_not_called()

    async def test_process_start_failure_releases_the_pipe_and_keeps_the_last_diagnostic(self):
        app = Mock(viewing=None, device_name="lab")
        app.run_captured.side_effect = lambda *a, **kw: OnboardrrApp.run_captured(app, *a, **kw)
        app.append_output.side_effect = lambda *a: OnboardrrApp.append_output(app, *a)
        job = Execution(1, "list", 0)
        with patch("asyncio.create_subprocess_exec", side_effect=OSError("cannot start")) as spawn:
            await OnboardrrApp.execute(app, job, ["onboardrr", "list"], ["list"])
        self.assertIn("cannot start", job.output)
        self.assertTrue(job.ended)
        self.assertTrue(job.status.startswith("Failed"))
        with self.assertRaises(OSError):
            os.fstat(spawn.call_args.kwargs["pass_fds"][-1])

    async def test_malformed_event_stops_the_child_and_releases_the_form(self):
        app = Mock(viewing=None, device_name="lab")
        app.run_captured.side_effect = lambda *a, **kw: OnboardrrApp.run_captured(app, *a, **kw)
        app.consume_events.side_effect = lambda *a: OnboardrrApp.consume_events(app, *a)
        app.append_output.side_effect = lambda *a: OnboardrrApp.append_output(app, *a)
        program = """
import os
import time
os.write(int(os.environ["ONBOARDRR_TUI_EVENT_FD"]), b"not-json-private\\n")
time.sleep(10)
"""
        job = Execution(1, "list", 0)
        await asyncio.wait_for(OnboardrrApp.execute(app, job, [sys.executable, "-c", program], ["list"]), 5)
        self.assertTrue(job.ended)
        self.assertIn("Invalid terminal event", job.output)
        self.assertNotIn("not-json-private", job.output)
        self.assertIsNone(app.active)
        self.assertFalse(app.query_one.return_value.disabled)

    async def test_failed_inventory_refresh_does_not_offer_the_previous_compose_files(self):
        app = Mock(device_name="lab", selected_action="compose", run_captured=AsyncMock(return_value=1),
                   compose_source_host="lab", compose_workspace="/old")
        args = ["compose-update", "lab", "--list-files"]
        job = Execution(1, "list", 0, stdout="", stderr="onboardrr: Host unavailable")
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        self.assertIsNone(app.compose_workspace)
        self.assertIsNone(app.compose_source_host)
        self.assertEqual(job.detail, "Host unavailable")
        app.update_controls.assert_called_once_with("compose")

    async def test_profile_change_refreshes_the_inventory_and_installation_defaults(self):
        app = Mock(device_name="lab", run_captured=AsyncMock(return_value=0), auto_selection=("lab", "auto-install"))
        args = ["set-profile", "lab", "server"]
        job = Execution(1, "profile", 0, stdout='{"name":"lab"}')
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        app.refresh_hosts.assert_called_once_with("lab")
        self.assertIsNone(app.auto_selection)

    async def test_storage_preview_keeps_the_form_and_only_successful_apply_refreshes_hosts(self):
        app = Mock(device_name="lab", run_captured=AsyncMock(side_effect=[0, 1, 0]))
        for apply, success in ((False, True), (True, False), (True, True)):
            args = ["set-storage-nas", "storage"] + (["--apply"] if apply else [])
            job = Execution(1, "storage", 0, stdout='{"status":"ready"}')
            await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
            self.assertEqual(job.step_done, success)
            if not (apply and success):
                app.refresh_hosts.assert_not_called()
        app.refresh_hosts.assert_called_once_with("lab")

    async def test_invalid_or_truncated_cli_result_is_not_a_completed_action(self):
        app = Mock(device_name="lab", run_captured=AsyncMock(return_value=0))
        for data in ('{"status":"blocked"', "", "null", "true"):
            with self.subTest(data=data):
                job = Execution(1, "apply", 0, stdout=data, output='{"status":"ready"}')
                await OnboardrrApp.execute(app, job, ["onboardrr", "verify", "lab"], ["verify", "lab"])
                self.assertTrue(job.ended)
                self.assertFalse(job.step_done)
                self.assertTrue(job.status.startswith("Action required"))
                self.assertTrue(job.detail)

    async def test_help_and_empty_inventory_are_valid_cli_results(self):
        app = Mock(device_name=None, run_captured=AsyncMock(return_value=0))
        for args, data in ((["list"], "[]"), (["list", "--help"], "usage: onboardrr list"), (["-h"], "usage")):
            with self.subTest(args=args):
                job = Execution(1, "help", 0, stdout=data)
                await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
                self.assertTrue(job.step_done)
                self.assertEqual(job.detail, "")

    async def test_oversized_result_preserves_the_log_and_does_not_confirm_success(self):
        app = Mock(device_name="lab", viewing=None)
        app.run_captured.side_effect = lambda *a, **kw: OnboardrrApp.run_captured(app, *a, **kw)
        app.consume_events.side_effect = lambda *a: OnboardrrApp.consume_events(app, *a)
        app.append_output.side_effect = lambda *a: OnboardrrApp.append_output(app, *a)
        job = Execution(1, "apply", 0)
        program = """print('{"status":"blocked","reason":"review the deployment"}')"""
        with patch("onboardrr.tui.RESULT_LIMIT", 24):
            await OnboardrrApp.execute(app, job, [sys.executable, "-c", program], ["verify", "lab"])
        self.assertIn("review the deployment", job.output)
        self.assertIn("too large", job.detail)
        self.assertTrue(job.status.startswith("Action required"))
        self.assertFalse(job.step_done)

    async def test_late_usb_result_does_not_reset_another_host_or_reopen_a_closed_picker(self):
        app = Mock(device_name="lab", usb_source_host="lab", selected_action="compose",
                   run_captured=AsyncMock(return_value=0))
        args = ["usb-storage", "other", "--unmount", "--apply"]
        job = Execution(1, "unmount", 0, stdout='{"status":"unmounted"}')
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        self.assertEqual(app.usb_source_host, "lab")
        args = ["usb-storage", "lab"]
        job = Execution(2, "scan", 0, stdout=json.dumps({"usb_devices": [
            {"path": "/dev/disk/by-id/usb-fixture", "size": "1T", "label": "Lab",
             "filesystem": "ext4", "mountpoints": []},
        ]}))
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        app.action_close_results.assert_not_called()
        app.query_one.return_value.focus.assert_not_called()

    async def test_invalid_picker_responses_end_the_job_without_offering_a_stale_target(self):
        for command, action, report in (
            (["usb-storage", "lab"], "format-usb", {"device": "other", "usb_devices": []}),
            (["compose-update", "lab", "--list-files"], "compose",
             {"device": "other", "files": ["compose.yml"], "workspace": "/srv"}),
            (["usb-storage", "lab"], "format-usb", {"usb_devices": [{"path": "missing metadata"}]}),
            (["usb-storage", "lab"], "usb-storage", {"usb_devices": [None]}),
            (["usb-storage", "lab"], "usb-storage", {"usb_devices": None}),
            (["compose-update", "lab", "--list-files"], "compose", {"files": [None], "workspace": "/srv"}),
        ):
            with self.subTest(command=command):
                app = Mock(device_name="lab", selected_action=action, usb_source_host="lab",
                           compose_workspace="/old", compose_source_host="lab", run_captured=AsyncMock(return_value=0))
                app.query_one.return_value.selected = ["compose.old.yml"]
                job = Execution(1, "load", 0, stdout=json.dumps(report))
                await OnboardrrApp.execute(app, job, ["onboardrr", *command], command)
                self.assertTrue(job.ended)
                self.assertTrue(job.status.startswith("Action required"))
                self.assertFalse(job.step_done)
                if action == "compose":
                    self.assertIsNone(app.compose_workspace)
                else:
                    self.assertIsNone(app.usb_source_host)
                app.action_close_results.assert_not_called()

    async def test_broken_progress_event_fails_cleanly_without_repeating_the_payload(self):
        for data in ([], {}, {"event": None}, {"event": "overall"}, {"event": "step", "label": 17},
                     {"event": "input", "field": ["private"]}):
            reader = asyncio.StreamReader()
            reader.feed_data((json.dumps(data) + "\n").encode())
            reader.feed_eof()
            app = Mock(viewing=None)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "event|prompt"):
                await OnboardrrApp.consume_events(app, Execution(1, "lab", 0), reader, None)
            app.push_screen_wait.assert_not_called()

    async def test_compose_refresh_keeps_only_existing_selections_and_ignores_another_hosts_response(self):
        app = Mock(device_name="lab", selected_action="compose", compose_workspace="/srv/compose",
                   run_captured=AsyncMock(return_value=0))
        picker = app.query_one.return_value
        picker.selected = ["compose.one.yml", "compose.removed.yml"]
        response = json.dumps({"workspace": "/srv/compose", "files": ["compose.one.yml", "compose.new.yml"]})
        for name in ("other", "lab"):
            job = Execution(1, "list", 0, stdout=response)
            args = ["compose-update", name, "--list-files"]
            await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
            if name == "other":
                picker.clear_options.assert_not_called()
        entries = [(name, selected) for _, name, selected in picker.add_options.call_args.args[0]]
        self.assertEqual(entries, [("compose.one.yml", True), ("compose.new.yml", False)])
        self.assertEqual((app.compose_source_host, app.compose_workspace), ("lab", "/srv/compose"))

    async def test_workspace_change_clears_previous_compose_choices_even_for_matching_file_names(self):
        app = Mock(device_name="lab", selected_action="compose", compose_workspace="/old",
                   run_captured=AsyncMock(return_value=0))
        picker = app.query_one.return_value
        picker.selected = ["compose.one.yml"]
        args = ["compose-update", "lab", "--list-files"]
        for files in (["compose.one.yml"], []):
            picker.reset_mock()
            job = Execution(1, "list", 0, stdout=json.dumps({"workspace": "/new", "files": files}))
            picker.option_count = len(files)
            await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
            self.assertEqual([chosen for _, _, chosen in picker.add_options.call_args.args[0]], [False] * len(files))
            self.assertEqual(picker.focus.called, bool(files))
            self.assertTrue(job.step_done)

    async def test_credential_pipe_is_private_and_a_failed_subprocess_releases_controls(self):
        app = Mock(device_name="lab")
        args = ["prepare", "lab", "--ask-become-pass", "--apply"]

        async def fail(job, argv, *, pass_fds):
            descriptor, = pass_fds
            self.assertEqual(argv, ["onboardrr", "--sudo-password-fd", str(descriptor), *args])
            self.assertEqual(os.read(descriptor, 512), b"temporary")
            raise OSError("command unavailable")

        app.run_captured.side_effect = fail
        job = Execution(1, "prepare", 0, stderr="onboardrr: No command available")
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args, sudo_secret="temporary")
        self.assertEqual(job.detail, "No command available")
        self.assertEqual(job.stderr, "")
        self.assertTrue(job.ended)
        self.assertFalse(job.step_done)
        self.assertIsNone(app.active)
        self.assertFalse(app.query_one.return_value.disabled)

    async def test_incomplete_format_invalidates_previous_usb_selection(self):
        app = Mock(device_name="lab", usb_source_host="lab", selected_action="format-usb",
                   run_captured=AsyncMock(return_value=1))
        args = ["usb-storage", "lab", "--format", "--apply"]
        job = Execution(1, "format", 0, stdout='{"status":"format-incomplete"}')
        await OnboardrrApp.execute(app, job, ["onboardrr", *args], args)
        self.assertIsNone(app.usb_source_host)
        app.update_controls.assert_called_once_with("format-usb")
        self.assertFalse(job.step_done)

    async def test_cancelled_prompt_closes_input_after_valid_progress_and_ignores_out_of_range_data(self):
        reader = asyncio.StreamReader()
        for event in (
            {"event": "overall", "total": 5, "completed": 2},
            {"event": "overall", "total": 1, "completed": 8},
            {"event": "step", "label": "\x1b[32mPrepare\x1b[0m", "done": False},
            {"event": "unknown", "label": "Ignored"},
            {"event": "input", "field": "sudo-password"},
        ):
            reader.feed_data((json.dumps(event) + "\n").encode())
        reader.feed_eof()
        app = Mock(viewing=None, push_screen_wait=AsyncMock(return_value=None))
        job = Execution(1, "Prepare", 0)
        pipe = Mock()
        pipe.is_closing.return_value = False
        await OnboardrrApp.consume_events(app, job, reader, pipe)
        self.assertEqual((job.completed, job.total, job.step), (2, 5, "Prepare"))
        pipe.close.assert_called_once()
        pipe.write.assert_not_called()

    async def test_unsupported_credential_prompt_fails_without_reading_user_input(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"event":"input","field":"unsupported"}\n')
        reader.feed_eof()
        app = Mock()
        with self.assertRaisesRegex(ValueError, "credential prompt"):
            await OnboardrrApp.consume_events(app, Execution(1, "Prepare", 0), reader, None)
        app.push_screen_wait.assert_not_called()


class ReportTest(unittest.TestCase):
    def test_structured_results_take_precedence_and_truncated_json_cannot_report_success(self):
        log = 'progress\n{\n  "status": "ready"\n}'
        self.assertEqual(parse_report(None, log), {"status": "ready"})
        self.assertIsNone(parse_report(None, log[:-1]))
        self.assertIsNone(parse_report("invalid", log))
        self.assertEqual(parse_report('{"status":"blocked"}', log), {"status": "blocked"})

    def test_failed_checks_backup_alerts_and_verification_have_distinct_outcomes(self):
        failure = {"status": "incomplete", "checks": {"ssh": True, "linux": False, "verify": False}}
        self.assertIn(GUIDE["linux"][0], summarize(1, failure, GUIDE)[1])
        failure["checks"]["linux"] = failure["checks"]["verify"] = True
        self.assertEqual(summarize(1, failure, GUIDE), ("Action required", "incomplete"))
        self.assertEqual(summarize(0, {"status": "repository-unavailable", "reason": "Offline"}, GUIDE),
                         ("Action required", "Offline"))
        message, detail = summarize(0, {"status": "applied", "selected": ["verify"], "warnings": ["Backup", "SSH"]}, GUIDE)
        self.assertIn("Verified", message)
        self.assertIn("2 warnings", message)
        self.assertEqual(detail, "Backup")
