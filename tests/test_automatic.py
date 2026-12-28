import io
import json
import os
import tempfile
import unittest
from argparse import ArgumentParser
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr.__main__ import main, sudo_password
from onboardrr.automatic import (
    MONITORING,
    add_parsers,
    choices,
    defaults,
    run,
)
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, Inventory
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore
from onboardrr.sudo_input import password_pipe


class AutomaticTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = root / "inventory.sqlite3"
        self.inventory = Inventory(self.database)
        self.runs = RunStore(self.database)
        self.device = self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        self.run_id = self.runs.open("lab")["id"]
        self.runs.complete_step(self.run_id, "ssh")
        self.parser = ArgumentParser()
        add_parsers(self.parser.add_subparsers(dest="command"))
        self.calls = []
        self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.komodo = Mock()
        self.komodo._request.side_effect = [
            HttpStatusError("Komodo", "ListSecrets", 503),
            ["LAB_NEWT_ID", "LAB_NEWT_SECRET"],
            [{"name": "lab", "info": {"state": "Ok"}}],
        ]
        self.fail_stage = False
        self.online_checks = 0

    def execute(self, *argv, device=None, dispatch=None):
        device = device or self.device
        args = self.parser.parse_args([argv[0], device["name"], *argv[1:]])
        return run(args, device, self.runs, dispatch or self.dispatch, lambda: self.komodo)

    def dispatch(self, arguments):
        self.assertEqual(arguments[:2], ["--database", str(self.database)])
        command = arguments[2:]
        self.calls.append(command)
        action = command[0]
        report = {}
        if action == "komodo" and command[1] == "register":
            if "--apply" in command:
                self.runs.complete_step(self.run_id, "komodo-registration")
            else:
                report = {"core_version": "2.3.4"}
        if action == "reconcile":
            scope = "--only" if "--only" in command else "--through"
            step = command[command.index(scope) + 1]
            if step == "linux" and scope == "--through":
                self.assertTrue({"--nfs-source", "--cifs-source"}.isdisjoint(command))
                if self.fail_stage:
                    return {"status": "failed"}
                if self.runs.show(self.run_id)["next_step"] == "goku-files":
                    self.runs.complete_step(self.run_id, "goku-files")
            if "--apply" not in command:
                self.assertEqual(step, "periphery")
                return {"status": "incomplete", "checks": {"periphery": False}, "periphery_absent": True}
            self.runs.complete_step(self.run_id, step)
        if action == "periphery-recover":
            self.runs.complete_step(self.run_id, "periphery")
        if action == "baseline":
            for kind, component in (("docker", "docker-proxy"), ("monitoring", "monitoring-agents"), ("network", "newt")):
                if kind in command:
                    self.runs.complete_component(self.run_id, component)
            if "network" in command:
                self.runs.complete_step(self.run_id, "komodo-stacks")
        if action == "pangolin-enroll" and "--site-only" in command:
            step = self.runs.show(self.run_id)["next_step"]
            self.runs.record_resource(self.run_id, step, Resource(ResourceKind.PANGOLIN_SITE, "1", Ownership.REUSED))
        if action == "pangolin-enroll" and "--site-only" not in command and self.runs.show(self.run_id)["next_step"] == "pangolin":
            self.online_checks += 1
            if self.online_checks == 2:
                self.runs.complete_step(self.run_id, "pangolin")
        if action == "verify":
            if self.runs.show(self.run_id)["next_step"] == "verify":
                self.runs.complete_step(self.run_id, "verify")
            report["status"] = "ready"
        if action == "reconcile":
            report["status"] = "ready"
        return report

    def test_new_platform_presets_use_pg18_and_keep_recovery_roles_separate(self):
        def preview(preset):
            return self.execute("auto-install", "--select", preset, "--public-key", "lab.pub")

        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example.net"}):
            primary = preview("platform-primary")
        replica = preview("platform-replica")
        recovery = preview("platform-recovery")
        for result in (primary, replica, recovery):
            self.assertEqual(result["status"], "preview")
            self.assertNotIn("enrolled_projects", result)
        self.assertIn("komodo-server", primary["selected"])
        self.assertEqual(set(primary["platform_projects"]), {
            "openbao-raft", "authentik-quorum", "authentik-logical-primary-pg18", "authentik-logical-publisher",
            "authentik-writer", "komodo-recovery-publish", "pangolin-primary-pg18", "failover-quorum",
        })
        self.assertEqual(set(replica["selected"]), {
            "openbao-raft", "openbao-snapshot", "authentik-logical-replica-pg18", "authentik-logical-standby-pg18",
            "komodo-recovery-receive", "pangolin-replica-pg18", "pangolin-standby", "platform-handoff",
        })
        self.assertEqual(replica["platform_projects"]["pangolin-replica-pg18"], ["lab-pangolin-ha-pg18"])
        self.assertEqual(set(recovery["selected"]), set(replica["selected"]) | {"komodo-standby", "failover-quorum"})
        self.assertEqual(self.calls, [])
        applied = self.execute("auto-install", "--select", "platform-recovery", "--apply", "--public-key", "lab.pub")
        self.assertEqual(applied["status"], "applied")
        roles = [call[call.index("--topology") + 1] for call in self.calls if call[0] == "install-stack"]
        self.assertEqual(roles[0], "openbao-raft")
        self.assertCountEqual(roles, recovery["selected"])

    def test_enrolled_presets_reconcile_existing_project_names_without_reinstalling_the_stack(self):
        cases = (
            ("zero", SERVER_PROFILE, "platform-primary", {"authentik", "komodo", "zero-pangolin-recovery-pg18"}),
            ("fly", PROFILE, "platform-replica", {"fly-authentik-replica-pg18", "fly-pangolin-ha", "fly-pangolin-ha-pg18"}),
            ("naruto", PROFILE, "platform-recovery", {"komodo-standby", "naruto-failover-quorum", "naruto-pangolin-ha-pg18"}),
            ("goku", NAS_PROFILE, "platform-quorum", {"goku-failover-quorum"}),
        )
        for name, profile, preset, projects in cases:
            with self.subTest(name=name):
                device = self.inventory.add(name, None, "operator", 22, profile)
                self.runs.complete_step(self.runs.open(name)["id"], "ssh")
                flags = ("auto-install", "--select", preset, "--public-key", "lab.pub")
                preview = self.execute(*flags, device=device)
                self.assertEqual(preview["status"], "preview")
                self.assertEqual(preview["selected"], ["platform-sync"])
                self.assertTrue(projects <= preview["enrolled_projects"].keys())
                self.assertNotIn("platform_projects", preview)
                self.assertFalse(self.calls)
                report = self.execute(*flags, "--apply", device=device)
                self.assertEqual(report["status"], "applied")
                call, = self.calls
                self.assertEqual(call[:2], ["platform-sync", name])
                self.assertIn("--apply", call)
                self.assertNotIn("--activate-pg18", call)
                self.calls.clear()

    def test_platform_sync_refuses_wrong_profiles_presets_and_new_installations_before_dispatch(self):
        fly = self.inventory.add("fly", None, "operator", 22, PROFILE)
        self.runs.complete_step(self.runs.open("fly")["id"], "ssh")
        for device, components, message in (
            (fly, ("platform-primary",), "preset"),
            (fly, ("platform-replica", "openbao-raft"), "separately"),
            (self.device, ("platform-sync",), "enrolled"),
            (self.device, ("platform-replica", "platform-recovery"), "one critical services preset"),
            (self.device, ("platform-quorum",), "NAS"),
            ({**fly, "profile": NAS_PROFILE}, ("platform-replica",), "profile"),
        ):
            with self.subTest(host=device["name"], components=components):
                options = [arg for component in components for arg in ("--select", component)]
                result = self.execute("auto-install", *options, "--public-key", "lab.pub", "--apply", device=device)
                self.assertEqual(result["status"], "blocked")
                self.assertIn(message, result["blockers"][0])
        self.assertFalse(self.calls)

    def test_platform_restore_and_pg18_activation_are_separate_and_require_the_correct_target(self):
        fly = self.inventory.add("fly", None, "operator", 22, PROFILE)
        self.runs.complete_step(self.runs.open("fly")["id"], "ssh")
        flags = ("auto-install", "--public-key", "lab.pub", "--apply", "--select", "platform-sync")
        restore = ("--restore-dir", "/private/approved")
        activate = ("--activate-pg18", "fly")
        with self.assertRaises(SystemExit):
            self.execute(*flags, *restore, *activate, device=fly)
        for extra in (("--activate-pg18", "naruto"), ("--select", "docker", *restore)):
            self.assertEqual(self.execute(*flags, *extra, device=fly)["status"], "blocked")
        self.assertFalse(self.calls)
        for option in (restore, activate):
            result = self.execute(*flags, *option, device=fly)
            self.assertEqual(result["status"], "applied")
            call, = self.calls
            self.assertEqual(call[:2], ["platform-sync", "fly"])
            self.assertEqual(call[-3:], [*option, "--apply"])
            self.calls.clear()

    def test_profile_presets_and_preview_do_not_apply_any_operation(self):
        self.assertEqual(defaults("auto-install", self.device), (
            "ssh", "system", "docker", "bluetooth", "komodo", "periphery",
            "pangolin", "docker-proxy", "monitoring-agents", "newt", "pangolin-routes", "verify",
        ))
        self.assertEqual(defaults("auto-install", {"name": "zero", "profile": SERVER_PROFILE}),
                         ("ssh", "system", "docker", "bluetooth"))
        self.assertEqual(defaults("auto-install", {"name": "nas", "profile": NAS_PROFILE}),
                         tuple(key for key in defaults("auto-install", self.device) if key != "bluetooth"))
        self.assertEqual(defaults("auto-uninstall", {"name": "nas", "profile": NAS_PROFILE}), MONITORING)
        report = self.execute("auto-install", "--public-key", "/fixture.pub")
        self.assertEqual((report["status"], report["next_step"]), ("preview", "komodo-registration"))
        self.assertEqual(self.calls, [])

    def test_partial_baseline_checks_the_ssh_key_before_preview_or_mutation(self):
        for component in ("docker-proxy", "monitoring-agents", "newt"):
            for command in ("auto-install", "auto-uninstall"):
                for flags in ([], ["--apply"], ["--public-key", "  ", "--apply"]):
                    with self.subTest(component=component, command=command, flags=flags):
                        result = self.execute(command, "--select", component, *flags)
                        self.assertEqual(result["status"], "blocked")
                        self.assertIn("SSH public key", result["blockers"][0])
                        self.assertFalse(result["finished"])
        self.assertEqual(self.calls, [])

    def test_local_periphery_retirement_verifies_removal_without_goku(self):
        for step in ("komodo-registration", "goku-files", "linux", "periphery"):
            self.runs.complete_step(self.run_id, step)
        flags = ("auto-uninstall", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        for reply, status in (({"status": "removed"}, "applied"), ({"status": "absent"}, "absent"),
                              ({"status": "stopped", "project": "legacy"}, "applied"),
                              ({"status": "stopped"}, "blocked"), ({}, "blocked")):
            with self.subTest(reply=reply):
                dispatch = Mock(return_value=reply)
                result = self.execute(*flags, dispatch=dispatch)
                dispatch.assert_called_once()
                self.assertEqual(dispatch.call_args.args[0][2:7], ["baseline", "lab", "--kind", "periphery", "--remove"])
                self.assertEqual(result["status"], status)
                if status != "blocked":
                    self.assertEqual(result["periphery_status"], reply["status"])
                else:
                    self.assertFalse(result["finished"])

    def test_skipped_zerobyte_retirement_is_not_counted_as_applied(self):
        result = self.execute("auto-uninstall", "--select", "zerobyte", "--public-key", "lab.pub",
                              "--apply", dispatch=Mock(return_value={"status": "skipped"}))
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["skipped"], ["zerobyte"])
        self.assertEqual(result["finished"], [])

    def test_automatic_workflow_preserves_a_nested_backup_warning(self):
        backup = {"status": "unavailable", "reason": "Repository unavailable."}
        dispatch = Mock(return_value={"status": "running", "baseline": {"zerobyte": backup}})
        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example.net"}):
            result = self.execute("auto-install", "--select", "komodo-server", "--public-key", "lab.pub",
                                  "--apply", dispatch=dispatch)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["zerobyte"], backup)
        self.assertEqual(result["warnings"], ["Zerobyte · Repository unavailable."])

    def test_cli_and_nested_dispatch_fail_on_a_blocked_baseline(self):
        blocked = {"status": "blocked", "blockers": ["Local data migration required."]}
        for command in (["baseline", "lab"], ["komodo", "baseline", "lab"],
                        ["auto-uninstall", "lab", "--select", "newt"]):
            with self.subTest(command=command), patch("onboardrr.baseline.deploy_baseline", return_value=blocked), \
                    redirect_stdout(io.StringIO()) as output:
                status = main(["--database", str(self.database), *command, "--public-key", "lab.pub", "--apply"])
                self.assertEqual(status, 1)
                report = json.loads(output.getvalue())
                self.assertEqual(report["status"], "blocked")
                self.assertIn(blocked["blockers"][0], report["blockers"][0])

    def test_cli_retirement_checks_agents_only_on_explicit_request(self):
        for flags, status in (([], "preview"), (["--apply"], "retired")):
            with patch("onboardrr.compose_agent.retire_stopped_agents", return_value={"status": status}) as retire, \
                    redirect_stdout(io.StringIO()) as output:
                code = main(["--database", str(self.database), "retire-agent-credentials", "lab",
                             "--public-key", "lab.pub", "--known-hosts", "trusted", *flags])
                retire.assert_called_once_with(self.database, self.device, Path("lab.pub"), Path("trusted"),
                                               apply=bool(flags))
                self.assertEqual((code, json.loads(output.getvalue())["status"]), (0, status))

    def test_prepare_preview_cannot_issue_agent_credentials(self):
        with patch("onboardrr.cli_hosts.configured_compose_agent") as configure:
            for flag in ("--ensure-openbao-agent", "--require-komodo-agent"):
                self.assertEqual(main(["--database", str(self.database), "prepare", "lab",
                                       "--component", "openbao-agent", flag]), 1)
            configure.assert_not_called()

    def test_install_blocks_then_resumes_in_order_after_core_and_newt_reconnect(self):
        flags = ("auto-install", "--public-key", "/fixture.pub", "--apply")
        self.fail_stage = True
        result = self.execute(*flags)
        self.assertEqual((result["status"], result["next_step"]), ("blocked", "goku-files"))
        self.assertEqual(self.calls[-1][:4], ["reconcile", "lab", "--through", "linux"])
        self.assertNotIn("--nfs-source", self.calls[-1])
        self.assertEqual([args[4] for args in self.calls[:3]], ["system", "docker", "bluetooth"])
        self.assertEqual(len(self.calls), 6)
        self.calls.clear()
        self.fail_stage = False

        with patch("onboardrr.automatic.sleep") as wait:
            result = self.execute(*flags)
        self.assertEqual((result["status"], result["next_step"]), ("applied", None))
        self.assertEqual([args[0] for args in self.calls], [
            "reconcile", "reconcile", "periphery-recover", "pangolin-enroll", "baseline",
            "pangolin-enroll", "pangolin-enroll", "verify",
        ])
        self.assertTrue(all("--nfs-source" not in command for command in self.calls))
        self.assertEqual(wait.call_count, 1)
        self.calls.clear()
        resumed = self.execute(*flags)
        self.assertEqual(resumed["status"], "skipped")
        self.assertCountEqual(resumed["skipped"], resumed["selected"])
        self.assertEqual(self.calls, [])
        verified = self.execute(*flags, "--select", "verify")
        self.assertEqual(verified["status"], "applied")
        self.assertEqual(verified["finished"], ["Verify installation"])
        self.assertEqual([cmd[0] for cmd in self.calls], ["verify"])

    def test_sudo_password_is_shared_by_auto_steps_but_never_forwarded_to_goku(self):
        passwords = []

        def prepare(args, *_):
            passwords.append(sudo_password(args))
            return {}

        def dispatch_steps(_args, _device, _runs, dispatch, _komodo):
            prefix = ["--database", str(self.database)]
            for _ in range(2):
                self.assertEqual(dispatch([*prefix, "prepare", "lab", "--component", "system",
                                           "--ask-become-pass", "--apply"]), {})
            self.assertEqual(dispatch([*prefix, "retire-export", "lab", "--goku-ssh", "goku.local",
                                       "--ask-become-pass", "--apply"]), {})
            return {"status": "applied"}

        secret = " fixture sudo é "
        with (
            password_pipe(secret) as descriptor,
            patch("onboardrr.__main__.automatic.run", side_effect=dispatch_steps),
            patch("onboardrr.__main__.prepare_command", side_effect=prepare),
            patch("onboardrr.cli_retirement.retire_goku_export", return_value={}) as export,
            patch("onboardrr.sudo_input.getpass.getpass") as prompt,
            redirect_stdout(io.StringIO()) as output,
        ):
            code = main(["--database", str(self.database), "--sudo-password-fd", str(os.dup(descriptor)),
                         "auto-uninstall", "lab", "--ask-become-pass", "--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(passwords, [secret, secret])
        self.assertIsNone(export.call_args.kwargs["password"])
        self.assertNotIn(secret, output.getvalue())
        prompt.assert_not_called()

    def test_service_selection_requires_periphery_before_apply(self):
        report = self.execute("auto-install", "--select", "workloads", "--public-key", "/fixture.pub", "--apply")
        self.assertEqual(report["status"], "blocked")
        self.assertIn("Komodo and Periphery", report["blockers"][0])
        self.assertFalse(self.calls)

    def test_interactive_retirement_prompts_separately_for_the_storage_host(self):
        def dispatch_steps(_args, _device, _runs, dispatch, _komodo):
            prefix = ["--database", str(self.database)]
            dispatch([*prefix, "prepare", "lab", "--component", "system", "--ask-become-pass", "--apply"])
            dispatch([*prefix, "retire-export", "lab", "--goku-ssh", "goku.local", "--ask-become-pass", "--apply"])
            return {"status": "applied"}

        def prepare(args, *_):
            self.assertEqual(sudo_password(args), "fixture-device")
            return {}

        with (patch("onboardrr.__main__.automatic.run", side_effect=dispatch_steps),
              patch("onboardrr.__main__.prepare_command", side_effect=prepare),
              patch("onboardrr.cli_retirement.retire_goku_export", return_value={}) as export,
              patch("onboardrr.sudo_input.request_input", side_effect=["fixture-device", "fixture-storage"]),
              redirect_stdout(io.StringIO()) as output):
            code = main(["--database", str(self.database), "auto-uninstall", "lab", "--ask-become-pass", "--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(export.call_args.kwargs["password"], "fixture-storage")
        self.assertNotIn("fixture-", output.getvalue())

    def test_explicit_choices_run_only_selected_components_in_workflow_order(self):
        with (patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "core"}),
              patch("onboardrr.automatic.emit") as progress):
            report = self.execute("auto-install", "--select", "beszel", "--select", "docker",
                                  "--select", "system", "--select", "wud", "--apply")
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["selected"], ["system", "docker", "wud", "beszel"])
        self.assertEqual([event.kwargs for event in progress.call_args_list if event.args == ("overall",)],
                         [{"completed": count, "total": 4} for count in range(5)])
        self.assertEqual([event.kwargs["done"] for event in progress.call_args_list if event.args == ("step",)],
                         [False, True] * 4)
        self.assertEqual([(command[0], command[command.index("--component") + 1]) for command in self.calls], [
            ("prepare", "system"), ("prepare", "docker"), ("monitoring", "wud"), ("monitoring", "beszel"),
        ])
        self.assertLess(list(choices("auto-install", self.device)).index("komodo"),
                        list(choices("auto-install", self.device)).index("periphery"))

    def test_komodo_registration_does_not_stage_or_mount_goku(self):
        report = self.execute("auto-install", "--select", "komodo", "--public-key", "/fixture.pub", "--apply")
        self.assertEqual((report["status"], report["next_step"]), ("applied", "goku-files"))
        self.assertEqual([command[:2] for command in self.calls], [["komodo", "register"], ["komodo", "register"]])

    def test_obsolete_installation_selectors_and_share_flags_are_rejected_before_dispatch(self):
        before = self.runs.show(self.run_id)
        for arguments in (("--select", "goku-files"), ("--select", "goku-mounts"),
                          ("--cifs-source", "//storage/compose"), ("--nfs-source", "storage:/lab")):
            for mode in ((), ("--apply",)):
                with self.subTest(arguments=arguments, mode=mode), self.assertRaises(SystemExit) as error:
                    self.execute("auto-install", "--select", "system", *arguments, *mode)
                self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.runs.show(self.run_id), before)
        self.assertFalse(self.calls)

    def test_linux_periphery_uses_local_storage_even_without_a_primary_nas(self):
        flags = ("auto-install", "--select", "komodo", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        with patch("onboardrr.automatic.storage_endpoint", side_effect=AssertionError("unexpected NAS lookup")):
            for name, profile in (("pi", PROFILE), ("server", SERVER_PROFILE)):
                with self.subTest(profile=profile):
                    device = self.inventory.add(name, None, "operator", 22, profile)
                    self.run_id = self.runs.open(name)["id"]
                    self.runs.complete_step(self.run_id, "ssh")
                    result = self.execute(*flags, device=device)
                    self.assertEqual((result["status"], result["next_step"]), ("applied", "komodo-stacks"))
                    self.assertEqual([cmd[0] for cmd in self.calls],
                                     ["komodo", "komodo", "reconcile", "reconcile", "periphery-recover"])
                    self.assertEqual(self.calls[2][:4], ["reconcile", name, "--through", "linux"])
                    self.assertTrue(all({"--nfs-export", "--nfs-source", "--cifs-source"}.isdisjoint(cmd)
                                        for cmd in self.calls))
                    self.assertFalse(self.runs.show(self.run_id)["resources"])
                    self.calls.clear()

    def test_termix_is_optional_and_uses_the_auto_install_and_remove_dispatch(self):
        with patch.dict(os.environ, {"ONBOARDRR_TERMIX_URL": "https://termix.example"}):
            self.assertIn("termix", defaults("auto-install", self.device))
            self.assertIn("termix", defaults("auto-uninstall", self.device))
            self.assertEqual(self.execute("auto-install", "--select", "termix", "--apply")["status"], "applied")
            self.assertEqual(self.execute("auto-uninstall", "--select", "termix", "--apply")["status"], "applied")
        self.assertEqual(self.calls, [["termix", "lab", "--apply"], ["termix", "lab", "--remove", "--apply"]])

    def test_zerobyte_archive_purge_is_explicit_and_exposes_shared_history_warning(self):
        common = ("auto-uninstall", "--public-key", "/fixture.pub", "--apply")
        warning = "Shared history follows retention."

        def dispatch(argv):
            self.calls.append(argv[2:])
            return {"warnings": [warning]}

        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}):
            self.assertIn("zerobyte", defaults("auto-uninstall", self.device))
            self.assertNotIn("zerobyte-purge", defaults("auto-uninstall", self.device))
        missing = self.execute(*common, "--select", "zerobyte-purge", dispatch=dispatch)
        self.assertEqual(missing["status"], "blocked")
        normal = self.execute(*common, "--select", "zerobyte", dispatch=dispatch)
        self.assertEqual(normal["status"], "applied")
        purge = self.execute(*common, "--select", "zerobyte", "--select", "zerobyte-purge", dispatch=dispatch)
        self.assertEqual(purge["warnings"], [warning])
        self.assertEqual([call[0] for call in self.calls], ["zerobyte-retire", "zerobyte-retire"])
        self.assertNotIn("--purge-archives", self.calls[0])
        self.assertIn("--purge-archives", self.calls[1])

    def test_existing_legacy_periphery_resumes_without_fresh_agent_setup(self):
        def dispatch(argv):
            command = argv[2:]
            self.calls.append(command)
            if command[:2] == ["komodo", "register"]:
                self.assertIn("--public-key", command)
                if "--apply" in command:
                    for step in ("komodo-registration", "goku-files", "linux", "periphery"):
                        self.runs.complete_step(self.run_id, step)
                return {"core_version": "2.3.4", "registration": "legacy-inbound"}
            return {}

        result = self.execute("auto-install", "--select", "system", "--select", "komodo",
                              "--public-key", "/fixture.pub", "--apply", dispatch=dispatch)
        self.assertEqual((result["status"], result["next_step"]), ("applied", "komodo-stacks"))
        self.assertEqual([command[0] for command in self.calls], ["prepare", "komodo", "komodo"])
        self.assertEqual(self.calls[0][3:5], ["--component", "system"])
        self.assertIn("--expect-legacy", self.calls[2])

    def test_auto_agent_uses_controller_settings_without_a_separate_token_file(self):
        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}):
            self.assertIn("openbao-agent", defaults("auto-install", self.device))
            result = self.execute("auto-install", "--select", "system", "--select", "openbao-agent", "--apply")
        self.assertEqual(result["status"], "applied")
        self.assertNotIn("--ensure-openbao-agent", self.calls[0])
        self.assertIn("--ensure-openbao-agent", self.calls[1])
        self.assertNotIn("--skip-openbao-agent", self.calls[1])

    def test_qnap_system_preset_uses_entware_preparation_without_linux_operations(self):
        nas = self.inventory.add("nas", None, "operator", 22, NAS_PROFILE)
        identifier = self.runs.open("nas")["id"]
        self.runs.complete_step(identifier, "ssh")
        result = self.execute("auto-install", "--select", "system", "--select", "docker",
                              "--public-key", "/fixture.pub", "--apply", device=nas)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([command[4] for command in self.calls], ["system", "docker"])
        self.assertTrue(all("--skip-monitoring" in command for command in self.calls))

    def test_qnap_runs_full_installation_and_reaches_the_verified_checkpoint(self):
        nas = self.inventory.add("nas", "nas.local", "operator", 22, NAS_PROFILE)
        self.run_id = self.runs.open("nas")["id"]
        self.runs.complete_step(self.run_id, "ssh")
        self.komodo._request.side_effect = [
            ["NAS_NEWT_ID", "NAS_NEWT_SECRET"], [{"name": "nas", "info": {"state": "Ok"}}],
        ]

        def dispatch(argv):
            if argv[2:3] == ["prepare"] and "docker" in argv:
                self.runs.complete_step(self.run_id, "nas-prepare")
            return self.dispatch(argv)

        with (patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}),
              patch("onboardrr.automatic.sleep")):
            result = self.execute("auto-install", "--public-key", "/fixture.pub", "--apply",
                                  device=nas, dispatch=dispatch)
        self.assertEqual((result["status"], result["next_step"]), ("applied", None))
        self.assertEqual([command[4] for command in self.calls if command[0] == "prepare"],
                         ["system", "docker", "docker-auth", "openbao-agent"])
        self.assertIn("Check local Docker storage", result["finished"])
        self.assertTrue(all("--nfs-source" not in command for command in self.calls))
        baseline, = (command for command in self.calls if command[0] == "baseline")
        self.assertEqual(baseline[:8], ["baseline", "nas", "--kind", "docker", "--kind", "monitoring", "--kind", "network"])
        self.assertNotIn("wifi", result["selected"])
        self.assertNotIn("bluetooth", result["selected"])

    def test_monitoring_only_retirement_never_removes_stacks_or_asks_for_ssh(self):
        stack = {"kind": ResourceKind.KOMODO_STACK, "reference": "1" * 24, "action": "remove"}
        with patch("onboardrr.automatic.retirement_plan", return_value={"actions": [stack], "monitoring": {}}):
            def dispatch(argv):
                self.calls.append(argv[2:])
                return {"monitoring": {"status": "removed"}}
            result = self.execute("auto-uninstall", "--select", "wud", "--apply", dispatch=dispatch)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.calls, [["monitoring", "lab", "--component", "wud", "--remove", "--apply"]])

    def test_glances_can_be_selected_on_its_own_for_installation_and_retirement(self):
        identity = ["--public-key", "lab.pub", "--known-hosts", "trusted"]
        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}):
            result = self.execute("auto-install", "--select", "glances", *identity, "--apply")
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.calls, [["monitoring", "lab", "--component", "glances", *identity, "--apply"]])
        self.calls.clear()
        with patch("onboardrr.automatic.retirement_plan", return_value={"actions": [], "glances": {}}):
            result = self.execute("auto-uninstall", "--select", "glances", *identity, "--apply")
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.calls, [["monitoring", "lab", "--component", "glances", *identity, "--remove", "--apply"]])

    def test_failed_workload_removal_blocks_later_operations(self):
        self.runs.record_resource(self.run_id, "komodo-registration", Resource(
            ResourceKind.KOMODO_STACK, "1" * 24, Ownership.CREATED,
        ))

        def dispatch(argv):
            self.calls.append(argv[2:])
            return {"actions": [{"kind": "komodo-stack", "reference": "1" * 24,
                                 "action": "remove", "status": "pending", "reason": "compose-project-shared"}]}

        result = self.execute("auto-uninstall", "--select", "workloads", "--select", "host",
                              "--public-key", "/fixture.pub", "--apply", dispatch=dispatch)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("compose-project-shared", result["blockers"][0])
        self.assertEqual(result["finished"], ["Remove local baseline services"])
        local, legacy = self.calls
        self.assertEqual(local[:2], ["baseline", "lab"])
        self.assertIn("--remove", local)
        self.assertEqual(legacy, ["retire", "lab", "--apply", "--skip-monitoring", "--stack-kind", "network"])

    def test_retire_export_uses_selected_primary_nas_even_with_stale_controller_defaults(self):
        from onboardrr.primary_storage import publish_storage_ip

        nas = self.inventory.add("storage", "storage.local", "nasadmin", 2222, NAS_PROFILE)
        vault = Mock()
        vault.fields_with_version.return_value = ({"value": "192.0.2.10"}, 1)
        publish_storage_ip(self.inventory, vault, nas, "192.0.2.10")
        self.inventory.set_host("lab", "192.0.2.20")
        with (
            patch.dict(os.environ, {"ONBOARDRR_GOKU_HOST": "previous.local"}),
            patch("onboardrr.cli_retirement.retire_goku_export", return_value={"status": "removed"}) as retire,
            redirect_stdout(io.StringIO()),
        ):
            status = main(["--database", str(self.database), "auto-uninstall", "lab", "--select", "export",
                           "--public-key", "lab.pub", "--apply"])
        self.assertEqual(status, 0)
        endpoint, client_ip = retire.call_args.args[2:4]
        self.assertEqual((endpoint.host, endpoint.user, endpoint.port), ("storage.local", "nasadmin", 2222))
        self.assertEqual(client_ip, "192.0.2.20")

    def test_incompatible_installation_previews_and_applies_fail_before_first_operation(self):
        zero = self.inventory.add("zero", None, "operator", 22, SERVER_PROFILE)
        fresh = self.inventory.add("new", None, "operator", 22, PROFILE)
        key = ("--public-key", "lab.pub")
        cases = (
            (self.device, ("nvidia",), (), "profile"),
            (self.device, ("termix",), (), "termix_url"),
            (self.device, ("ssh",), (), "SSH public key"),
            (fresh, ("docker",), (), "SSH enrollment"),
            (zero, ("komodo",), key, "primary Komodo"),
            (self.device, ("komodo-server", "periphery"), key, "Komodo Core"),
            (self.device, ("pangolin-primary", "pangolin-replica"), key, "compatible"),
            (self.device, ("authentik-logical-primary-pg18", "authentik-logical-replica-pg18"), key, "compatible"),
            (self.device, ("pangolin-primary-pg18", "pangolin-replica"), key, "compatible"),
            (self.device, ("komodo-server", "komodo-standby-oidc"), key, "compatible"),
            (self.device, ("wifi",), (), "band"),
            (self.device, ("wifi",), ("--wifi-band", "2G"), "OpenBao"),
            (self.device, ("usb-storage",), key, "stable device path"),
            (self.device, ("openbao-agent",), (), "OpenBao"),
            (self.device, ("wud",), (), "monitoring"),
            (self.device, ("glances",), (), "OpenBao"),
        )
        for device, components, options, reason in cases:
            flags = [part for component in components for part in ("--select", component)]
            for mode in ((), ("--apply",)):
                with self.subTest(components=components, options=options, mode=mode):
                    report = self.execute("auto-install", *flags, *options, *mode, device=device)
                    self.assertEqual(report["status"], "blocked")
                    self.assertIn(reason, report["blockers"][0])
        self.assertIsNone(self.runs.latest("new"))
        self.assertFalse(self.calls)

    def test_linux_and_nas_shortcuts_expand_compatible_roles_and_exclude_primary_glances(self):
        nas = self.inventory.add("nas", None, "operator", 22, NAS_PROFILE)
        zero = self.inventory.add("zero", None, "operator", 22, SERVER_PROFILE)
        options = ("--select", "services", "--select", "system", "--select", "komodo", "--public-key", "lab.pub")
        linux = self.execute("auto-install", *options)
        services = self.execute("auto-install", "--select", "services", "--select", "komodo", "--public-key", "lab.pub")
        self.assertIn("periphery", services["selected"])
        self.assertTrue({"docker", "bluetooth", "system"}.isdisjoint(services["selected"]))
        qts = self.execute("auto-install", *options, "--select", "ssh", device=nas)
        self.assertEqual(linux["status"], "preview")
        self.assertEqual(qts["status"], "preview")
        self.assertTrue({"periphery", "docker", "bluetooth"} <= set(linux["selected"]))
        self.assertEqual(set(linux["selected"]) - {"bluetooth"}, set(qts["selected"]) - {"ssh"})
        with patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "central"}):
            self.assertIn("wud", defaults("auto-install", self.device))
            report = self.execute("auto-install", "--select", "monitoring", device=zero)
        self.assertEqual(report["status"], "preview")
        self.assertEqual(set(report["selected"]), set(MONITORING) - {"glances"})
        self.assertNotIn("glances", defaults("auto-uninstall", zero))
        self.assertFalse(self.calls)

    def test_new_nas_bootstraps_entware_only_after_authentication_failure_and_resumes_with_key(self):
        from onboardrr import ssh

        nas = self.inventory.add("new", None, "operator", 22, NAS_PROFILE)
        flags = ("auto-install", "--select", "ssh", "--select", "system", "--public-key", "lab.pub",
                 "--known-hosts", "trusted", "--apply")
        with (
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity", return_value=nullcontext("agent")),
            patch.object(ssh, "verify_key", side_effect=[ValueError("Unknown host key"),
                                                        ssh.SSHAuthenticationError(), None]),
        ):
            refused = self.execute(*flags, device=nas)
            self.assertEqual(refused["status"], "blocked")
            self.assertFalse(self.calls)
            run = self.runs.latest("new")
            self.assertEqual(run["next_step"], "ssh")
            dispatch = Mock(side_effect=[{}, {"checks": {"key": False}}])
            failed = self.execute(*flags, device=nas, dispatch=dispatch)
            self.assertEqual((failed["status"], failed["next_step"]), ("blocked", "ssh"))
            bootstrap, preflight = [call.args[0][2:] for call in dispatch.call_args_list]
            self.assertEqual(bootstrap[:2], ["bootstrap-key", "new"])
            self.assertIn("--prepare-nas", bootstrap)
            self.assertIn("--apply-key", preflight)

            def resume(argv):
                if argv[2] == "preflight":
                    self.runs.complete_step(run["id"], "ssh")
                return self.dispatch(argv)

            resumed = self.execute(*flags, device=nas, dispatch=resume)
        self.assertEqual((resumed["status"], resumed["next_step"]), ("applied", "nas-prepare"))
        self.assertEqual([cmd[0] for cmd in self.calls], ["preflight", "prepare"])
        self.assertEqual(self.runs.latest("new")["id"], run["id"])

    def test_nas_key_only_enrollment_does_not_opt_in_to_entware(self):
        from onboardrr import ssh

        nas = self.inventory.add("new", None, "operator", 22, NAS_PROFILE)
        with (
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity", return_value=nullcontext()),
            patch.object(ssh, "verify_key", side_effect=ssh.SSHAuthenticationError()),
        ):
            dispatch = Mock(return_value={"blockers": ["Initial password required."]})
            report = self.execute("auto-install", "--select", "ssh", "--apply", "--public-key", "lab.pub",
                                  device=nas, dispatch=dispatch)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[0][2], "bootstrap-key")
        self.assertNotIn("--prepare-nas", dispatch.call_args.args[0])
        self.assertEqual((report["status"], report["next_step"]), ("blocked", "ssh"))

    def test_wifi_precedes_stable_usb_mount_and_cannot_replace_the_address_after_staging(self):
        volume = "/dev/disk/by-id/usb-fixture-part1"
        flags = ("auto-install", "--select", "usb-storage", "--usb-device", volume, "--mount-point", "/srv/data",
                 "--public-key", "lab.pub", "--select", "wifi", "--wifi-band", "5G", "--ask-become-pass", "--apply")
        with patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}):
            self.assertEqual(self.execute(*flags)["status"], "applied")
            wifi, usb = self.calls
            self.assertEqual(wifi[:5], ["wifi", "lab", "--apply", "--band", "5G"])
            self.assertEqual(usb[:7], ["usb-storage", "lab", "--apply", "--usb-device", volume,
                                       "--mount-point", "/srv/data"])
            self.assertIn("--ask-become-pass", usb)
            self.runs.complete_step(self.run_id, "komodo-registration")
            self.runs.record_resource(self.run_id, "goku-files", Resource(
                ResourceKind.GOKU_FILE, "/share/compose/lab/.env", Ownership.CREATED,
            ))
            self.calls.clear()
            result = self.execute(*flags)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("Wi-Fi before staging", result["blockers"][0])
        self.assertFalse(self.calls)

    def test_openbao_requires_operator_action_before_consumers_but_preserves_docker_checkpoint(self):
        flags = ("auto-install", "--select", "docker", "--select", "openbao-server", "--select", "openbao-agent",
                 "--select", "komodo-server", "--public-key", "lab.pub", "--apply")
        sealed = Mock(side_effect=[{}, {"next_action": "Unseal OpenBao."}])
        result = self.execute(*flags, dispatch=sealed)
        self.assertEqual((result["status"], result["blockers"]), ("blocked", ["Unseal OpenBao."]))
        self.assertEqual(sealed.call_count, 2)
        resumed = self.execute(*flags)
        self.assertEqual(resumed["status"], "applied")
        self.assertEqual(resumed["skipped"], ["docker"])
        self.assertEqual([cmd[:2] for cmd in self.calls], [["install-stack", "openbao"], ["install-stack", "komodo"]])

    def test_explicit_reapply_rechecks_one_component_even_after_successful_batch(self):
        self.execute("auto-install", "--select", "system", "--select", "docker", "--apply")
        self.calls.clear()
        report = self.execute("auto-install", "--select", "docker", "--apply")
        self.assertEqual(report["status"], "applied")
        self.assertEqual([cmd[4] for cmd in self.calls], ["docker"])
        failed = self.execute("auto-install", "--select", "system", "--apply", dispatch=Mock(return_value=None))
        self.assertEqual(failed["status"], "blocked")
        self.assertIn("command report", failed["blockers"][0])

    def test_primary_and_secondary_nas_require_container_station_then_use_the_same_local_path(self):
        flags = ("auto-install", "--select", "komodo", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        for name in ("goku", "secondary"):
            with self.subTest(name=name):
                nas = self.inventory.add(name, None, "operator", 22, NAS_PROFILE)
                self.run_id = self.runs.open(name)["id"]
                self.runs.complete_step(self.run_id, "ssh")
                report = self.execute(*flags, device=nas)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("Container Station", report["blockers"][0])
                self.assertFalse(self.calls)
                self.runs.complete_step(self.run_id, "nas-prepare")
                result = self.execute(*flags, device=nas)
                self.assertEqual((result["status"], result["next_step"]), ("applied", "komodo-stacks"))
                self.assertEqual([cmd[0] for cmd in self.calls],
                                 ["komodo", "komodo", "reconcile", "reconcile", "periphery-recover"])
                self.assertEqual([cmd[3] for cmd in self.calls if cmd[0] == "reconcile"], ["linux", "periphery"])
                self.assertTrue(all({"--nfs-export", "--nfs-source", "--cifs-source"}.isdisjoint(cmd)
                                    for cmd in self.calls))
                self.calls.clear()

    def test_local_reconciliation_preserves_preexisting_mount_ownership_for_retirement(self):
        self.runs.record_resource(self.run_id, "komodo-registration", Resource(
            ResourceKind.MOUNT, "/home/operator/.docker/compose", Ownership.CREATED,
        ))
        for step in ("komodo-registration", "goku-files"):
            self.runs.complete_step(self.run_id, step)
        before = self.runs.show(self.run_id)["resources"]
        flags = ("auto-install", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        self.fail_stage = True
        blocked = self.execute(*flags)
        self.assertEqual((blocked["status"], blocked["next_step"]), ("blocked", "linux"))
        self.fail_stage = False
        resumed = self.execute(*flags)
        self.assertEqual((resumed["status"], resumed["next_step"]), ("applied", "komodo-stacks"))
        self.assertEqual([cmd[0] for cmd in self.calls], ["reconcile", "reconcile", "reconcile", "periphery-recover"])
        self.assertEqual(self.runs.show(self.run_id)["resources"], before)

    def test_local_periphery_waits_for_recorded_registration_and_never_reregisters_a_reused_server(self):
        flags = ("auto-install", "--select", "komodo", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        preview = {"core_version": "2.3.4", "action": "reuse"}
        unconfirmed = Mock(side_effect=[preview, {}])
        report = self.execute(*flags, dispatch=unconfirmed)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("Komodo registration", report["blockers"][0])
        self.assertEqual([cmd.args[0][2] for cmd in unconfirmed.call_args_list], ["komodo", "komodo"])
        self.runs.record_resource(self.run_id, "komodo-registration", Resource(
            ResourceKind.KOMODO_SERVER, "b" * 24, Ownership.REUSED,
        ))
        self.runs.complete_step(self.run_id, "komodo-registration")
        resumed = self.execute(*flags)
        self.assertEqual((resumed["status"], resumed["next_step"]), ("applied", "komodo-stacks"))
        self.assertEqual([cmd[0] for cmd in self.calls], ["komodo", "reconcile", "reconcile", "periphery-recover"])
        self.assertNotIn("--apply", self.calls[0])

    def test_completed_host_never_replays_legacy_mount_repairs(self):
        for step in self.runs.show(self.run_id)["steps"]:
            if not step["completed_at"]:
                self.runs.complete_step(self.run_id, step["name"])
        flags = ("auto-install", "--select", "komodo", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        self.assertEqual(self.execute(*flags)["status"], "skipped")
        self.assertFalse(self.calls)
        self.assertIn("goku-mounts", choices("auto-uninstall", self.device))
        self.assertTrue({"goku-files", "goku-mounts"}.isdisjoint(choices("auto-install", self.device)))

    def test_uncertain_periphery_probe_never_attempts_a_bootstrap(self):
        for step in ("komodo-registration", "goku-files", "linux"):
            self.runs.complete_step(self.run_id, step)
        for extra in ({}, {"periphery_absent": True, "blockers": ["Review ownership."]}):
            probe = Mock(return_value={"status": "incomplete", "checks": {"periphery": False}, **extra})
            result = self.execute("auto-install", "--select", "periphery", "--public-key", "key", "--apply",
                                  dispatch=probe)
            self.assertEqual((result["status"], result["next_step"]), ("blocked", "periphery"))
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0][2], "reconcile")

    def test_already_running_periphery_is_verified_without_bootstrap(self):
        flags = ("auto-install", "--select", "periphery", "--public-key", "lab.pub", "--apply")
        self.assertEqual(self.execute(*flags)["status"], "blocked")
        self.assertFalse(self.calls)
        for step in ("komodo-registration", "goku-files", "linux"):
            self.runs.complete_step(self.run_id, step)

        def online(argv):
            if "--apply" not in argv:
                self.assertEqual(argv[2:6], ["reconcile", "lab", "--through", "periphery"])
                return {"checks": {"periphery": True}, "status": "ready"}
            return self.dispatch(argv)

        result = self.execute(*flags, dispatch=online)
        self.assertEqual((result["status"], result["next_step"]), ("applied", "komodo-stacks"))
        self.assertEqual([cmd[0] for cmd in self.calls], ["reconcile"])

    def test_newt_timeout_then_route_sync_retries_the_checkpoint_instead_of_recreating_the_site(self):
        flags = ("auto-install", "--select", "pangolin-routes", "--organization", "org", "--apply")
        self.assertEqual(self.execute(*flags)["status"], "blocked")
        self.assertFalse(self.calls)
        for step in ("komodo-registration", "goku-files", "linux", "periphery"):
            self.runs.complete_step(self.run_id, step)
        offline = {"status": "incomplete", "blockers": ["Newt is not connected to Pangolin yet."]}
        dispatch = Mock(side_effect=[offline, offline, {"action": "reuse"}])
        with patch("onboardrr.automatic.monotonic", side_effect=[0, 0, 91]):
            timed_out = self.execute(*flags, dispatch=dispatch)
        self.assertEqual((timed_out["status"], timed_out["next_step"]), ("blocked", "komodo-stacks"))
        self.assertIn("Newt", timed_out["blockers"][0])
        with patch("onboardrr.automatic.sleep") as wait:
            resumed = self.execute(*flags, dispatch=dispatch)
        wait.assert_called_once()
        self.assertEqual(resumed["status"], "applied")
        expected = ["pangolin-network", "org", "lab", "--checkpoint", "--apply"]
        self.assertEqual([call.args[0][2:] for call in dispatch.call_args_list], [expected] * 3)
        for step in ("komodo-stacks", "pangolin"):
            self.runs.complete_step(self.run_id, step)
        self.execute(*flags)
        self.assertEqual(self.calls, [["pangolin-network", "org", "lab", "--apply"]])

    def test_final_verification_only_retries_container_checks_and_expires_before_monitoring(self):
        flags = ("auto-install", "--select", "verify", "--select", "wud", "--public-key", "lab.pub", "--apply")
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "central"}))
        self.assertEqual(self.execute(*flags)["status"], "blocked")
        self.assertFalse(self.calls)
        for step in ("komodo-registration", "goku-files", "linux", "periphery", "komodo-stacks", "pangolin"):
            self.runs.complete_step(self.run_id, step)
        waiting = {"status": "incomplete", "checks": {"containers:docker": False}}
        fatal = {"status": "incomplete", "checks": {"containers:docker": False, "ssh": False}}
        dispatch = Mock(side_effect=[fatal, waiting, waiting, {"status": "ready"}, {}])
        with patch("onboardrr.automatic.sleep") as wait:
            failed = self.execute(*flags, dispatch=dispatch)
            self.assertEqual(failed["status"], "blocked")
            self.assertIn("ssh", failed["blockers"][0])
            with patch("onboardrr.automatic.monotonic", side_effect=[0, 0, 91]):
                timeout = self.execute(*flags, dispatch=dispatch)
            self.assertEqual(timeout["status"], "blocked")
            self.assertIn("healthy", timeout["blockers"][0])
            wait.assert_not_called()
            self.assertEqual(self.execute(*flags, dispatch=dispatch)["status"], "applied")
            wait.assert_called_once()
        self.assertEqual([call.args[0][2] for call in dispatch.call_args_list], ["verify"] * 4 + ["monitoring"])

    def test_referenced_credentials_never_count_as_finished_or_allow_ssh_revocation(self):
        for kind, ref in ((ResourceKind.KOMODO_VARIABLE, "LAB_IP"), (ResourceKind.NEWT_CREDENTIALS, "pair")):
            self.runs.record_resource(self.run_id, "komodo-registration", Resource(kind, ref, Ownership.CREATED))
        flags = ("auto-uninstall", "--select", "credentials", "--select", "ssh", "--public-key", "lab.pub",
                 "--fallback-public-key", "other.pub", "--apply")
        for variable, newt in (("referenced", "removed"), ("absent", "value-changed")):
            with self.subTest(variable=variable, newt=newt), patch("onboardrr.automatic.emit") as progress:
                dispatch = Mock(return_value={"variables": {"LAB_IP": variable}, "newt": newt})
                result = self.execute(*flags, dispatch=dispatch)
                dispatch.assert_called_once()
                self.assertEqual(dispatch.call_args.args[0][2], "retire-credentials")
                self.assertEqual(result["status"], "blocked")
                self.assertIn("references", result["blockers"][0])
                self.assertFalse(result["finished"])
                self.assertFalse(any(call.kwargs.get("done") for call in progress.call_args_list))

    def test_retirement_preflight_checks_sensitive_dependencies_before_any_teardown(self):
        key = ("--public-key", "lab.pub")
        for component, options, reason in (
            ("periphery", (), "SSH public key"),
            ("passkey", key, "Komodo retirement"),
            ("files", key, "Compose root"),
            ("purge", (*key, "--goku-data-root", "/data"), "NFS export"),
            ("purge", (*key, "--select", "export"), "data root"),
            ("ssh", key, "fallback SSH"),
        ):
            with self.subTest(component=component, options=options):
                report = self.execute("auto-uninstall", "--select", "shell-aliases", "--select", component,
                                      *options, "--apply")
                self.assertEqual(report["status"], "blocked")
                self.assertIn(reason, report["blockers"][0])
        self.assertFalse(self.calls)

    def test_retirement_scopes_legacy_stacks_to_the_selected_baseline_kinds(self):
        self.runs.record_resource(self.run_id, "komodo-registration", Resource(
            ResourceKind.KOMODO_STACK, "a" * 24, Ownership.CREATED,
        ))
        dispatch = Mock(return_value={"actions": [
            {"kind": "komodo-stack", "reference": "a" * 24, "action": "remove", "status": "absent"},
            {"kind": "komodo-stack", "reference": "b" * 24, "action": "preserve", "status": "preserved"},
        ]})
        report = self.execute("auto-uninstall", "--select", "docker-proxy", "--select", "newt",
                              "--public-key", "lab.pub", "--apply", dispatch=dispatch)
        self.assertEqual(report["status"], "applied")
        local, network, docker = [call.args[0][2:] for call in dispatch.call_args_list]
        self.assertEqual(local[:6], ["baseline", "lab", "--kind", "docker", "--kind", "network"])
        self.assertEqual([cmd[-2:] for cmd in (network, docker)],
                         [["--stack-kind", "network"], ["--stack-kind", "docker"]])

    def test_host_cleanup_stops_on_in_use_credentials_and_detaches_only_owned_sources(self):
        compose, data = "/home/operator/.docker/compose", "/share/docker/komodo/data/lab"
        for kind, ref in ((ResourceKind.MOUNT, compose), (ResourceKind.MOUNT, data),
                          (ResourceKind.DOCKER_NETWORK, "lab/" + "a" * 64)):
            self.runs.record_resource(self.run_id, "komodo-registration", Resource(kind, ref, Ownership.CREATED))
        flags = ("auto-uninstall", "--select", "host", "--cifs-source", "//storage/compose",
                 "--nfs-source", "storage:/lab", "--public-key", "lab.pub", "--ask-become-pass", "--apply")
        agent = {"status": "absent"}
        dispatch = Mock(side_effect=[agent, {"status": "detached"}, {"status": "in-use"}])
        failed = self.execute(*flags, dispatch=dispatch)
        self.assertEqual(failed["status"], "blocked")
        self.assertIn("in-use", failed["blockers"][0])
        self.assertEqual(dispatch.call_count, 3)
        dispatch = Mock(side_effect=[agent, {"status": "detached"}, {"status": "absent"}, {"network": "removed"}, {}])
        result = self.execute(*flags, dispatch=dispatch)
        self.assertEqual(result["status"], "applied")
        calls = [call.args[0][2:] for call in dispatch.call_args_list]
        self.assertEqual([cmd[0] for cmd in calls],
                         ["baseline", "retire-host", "retire-smb-credentials", "retire-host", "retire-shell"])
        self.assertEqual(calls[1][-4:], ["--cifs-source", "//storage/compose", "--nfs-source", "storage:/lab"])
        self.assertNotIn("--remove-network", calls[1])
        self.assertIn("--remove-network", calls[3])
        self.assertNotIn("--nfs-source", calls[3])

    def test_reused_registration_and_mounts_are_preserved_even_if_passkey_deletion_was_requested(self):
        for kind, ref in ((ResourceKind.KOMODO_SERVER, "a" * 24), (ResourceKind.MOUNT, "/home/user/.docker/compose"),
                          (ResourceKind.DOCKER_NETWORK, "lab/" + "a" * 64), (ResourceKind.PANGOLIN_SITE, "31")):
            self.runs.record_resource(self.run_id, "komodo-registration", Resource(kind, ref, Ownership.REUSED))
        flags = ("auto-uninstall", "--select", "goku-mounts", "--select", "docker-network", "--select", "pangolin",
                 "--select", "komodo", "--public-key", "lab.pub", "--apply")
        result = self.execute(*flags)
        self.assertEqual(result["status"], "skipped")
        self.assertCountEqual(result["selected"], result["skipped"])
        refuse = self.execute(*flags, "--select", "passkey")
        self.assertEqual(refuse["status"], "blocked")
        self.assertIn("ownership", refuse["blockers"][0])
        self.assertFalse(self.calls)

    def test_central_retirement_waits_for_site_detachment_and_only_deletes_passkey_on_request(self):
        for kind, ref in ((ResourceKind.PANGOLIN_SITE, "31"), (ResourceKind.KOMODO_SERVER, "a" * 24),
                          (ResourceKind.NEWT_CREDENTIALS, "pair")):
            self.runs.record_resource(self.run_id, "komodo-registration", Resource(kind, ref, Ownership.CREATED))
        flags = ("auto-uninstall", "--select", "credentials", "--select", "komodo", "--select", "pangolin",
                 "--organization", "org", "--apply")
        site = {"kind": "pangolin-site", "action": "remove", "reference": "31"}
        blocked = Mock(return_value={"actions": [{**site, "status": "pending", "reason": "routes-active"}]})
        result = self.execute(*flags, dispatch=blocked)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("routes-active", result["blockers"][0])
        self.assertFalse(result["finished"])
        blocked.assert_called_once()
        for option in ((), ("--select", "passkey")):
            with self.subTest(option=option):
                removed = Mock(side_effect=[{"actions": [{**site, "status": "absent"}]}, {},
                                            {"variables": {}, "newt": "removed"}])
                self.assertEqual(self.execute(*flags, *option, dispatch=removed)["status"], "applied")
                routes, komodo, credentials = [call.args[0][2:] for call in removed.call_args_list]
                self.assertIn("--detach-private-routes", routes)
                self.assertIn("--delete-owned-private-route", routes)
                self.assertEqual(komodo[:3], ["komodo", "unregister", "lab"])
                self.assertEqual("--delete-passkey" in komodo, bool(option))
                self.assertEqual(credentials, ["retire-credentials", "lab", "--organization", "org", "--apply"])

    def test_purge_must_confirm_the_correct_directory_before_revoking_ssh(self):
        self.device = self.inventory.set_host("lab", "192.0.2.20")
        flags = ("auto-uninstall", "--select", "ssh", "--select", "purge", "--select", "files", "--select", "export",
                 "--public-key", "lab.pub", "--fallback-public-key", "other.pub", "--apply",
                 "--goku-compose-root", "/compose", "--goku-data-root", "/data")
        unrelated = {"kind": "goku-directory", "reference": "/share/compose/lab",
                     "action": "remove", "status": "pending"}
        data = {**unrelated, "reference": "/share/docker/komodo/data/lab"}
        for status in ("pending", "removed"):
            with self.subTest(status=status):
                dispatch = Mock(side_effect=[
                    {"status": "absent"}, {"files": [{"status": "removed"}]},
                    {"actions": [unrelated, {**data, "status": status}]}, {"status": "revoked"},
                ])
                report = self.execute(*flags, dispatch=dispatch)
                commands = [call.args[0][2:] for call in dispatch.call_args_list]
                self.assertEqual([cmd[0] for cmd in commands[:3]], ["retire-export", "retire-goku-files", "retire"])
                self.assertIn("--purge", commands[2])
                if status == "pending":
                    self.assertEqual(report["status"], "blocked")
                    self.assertEqual(len(commands), 3)
                    self.assertNotIn(report["operation"], report["finished"])
                else:
                    self.assertEqual(report["status"], "applied")
                    self.assertEqual(commands[-1][:4], ["retire-ssh", "lab", "--fallback-public-key", "other.pub"])
