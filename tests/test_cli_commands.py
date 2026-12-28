"""CLI contracts across real argument parsing, local inventory, and mocked host operations."""

import builtins
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import onboardrr
from onboardrr.__main__ import entrypoint, execute_internal, main, ssh_module
from onboardrr.glances import save_registration
from onboardrr.http_json import HttpStatusError, JsonService
from onboardrr.inventory import Inventory
from onboardrr.monitoring import save_monitoring_registration
from onboardrr.primary_storage import write_selection
from onboardrr.runs import ResourceKind, RunStore
from onboardrr.storage import connect

TRUST = ("--public-key", "operator.pub", "--known-hosts", "trusted")


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"HOME": directory}, clear=True))
        self.database = Path(directory) / "inventory.sqlite3"
        self.inventory = Inventory(self.database)
        self.device = self.inventory.add("lab", "lab.local", "operator", 22, "raspberry-pi")
        self.runs = RunStore(self.database)

    def invoke(self, *arguments, code=0, sudo_input=None):
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = main(["--database", str(self.database), *arguments], sudo_input=sudo_input)
        self.assertEqual(result, code, error.getvalue() or output.getvalue())
        if output.getvalue():
            self.assertEqual(error.getvalue(), "")
            return json.loads(output.getvalue())
        self.assertTrue(error.getvalue().startswith("onboardrr: "))
        return error.getvalue()

    def test_topology_recovers_missing_role_environment_and_rechecks_after_preparing_the_agent(self):
        run = self.runs.open("lab")
        steps = []

        def deploy(client, script, payload, **kwargs):
            self.assertEqual(script, "platform_stack.py")
            request = json.loads(payload)
            self.assertEqual(request["topology"], "openbao-snapshot")
            self.assertEqual((request["name"], request["stack"]), ("lab", "openbao"))
            self.assertTrue(request["apply"])
            target = {"device": "lab", "stack": "openbao", "topology": "openbao-snapshot"}
            steps.append("deploy")
            if len(steps) == 1:
                return json.dumps({**target, "status": "blocked",
                                   "blockers": ["The OpenBao Compose environment needs: KEY."]})
            return json.dumps({**target, "status": "running", "blockers": []})

        def prepare(*args, **kwargs):
            steps.append("prepare")
            self.assertEqual(kwargs["component"], "openbao-agent")
            self.assertIs(kwargs["compose_agent"], agent)
            self.assertFalse(kwargs["check"])
            return {"status": "applied"}

        agent = object()
        with (
            patch.dict(os.environ, {"ONBOARDRR_KOMODO_URL": "https://komodo.example",
                                     "ONBOARDRR_BAO_URL": "https://bao.example"}),
            patch("onboardrr.cli_deploy.komodo_client") as client,
            patch("onboardrr.platform_topologies.kuma_tcp_values", return_value={}),
            patch("onboardrr.ssh.load_public_key"),
            patch("onboardrr.ssh.agent_identity"),
            patch("onboardrr.ssh.connect"),
            patch("onboardrr.ssh.script", side_effect=deploy),
            patch("onboardrr.cli_hosts.configured_compose_agent", return_value=agent) as configure,
            patch("onboardrr.cli_hosts.prepare_linux", side_effect=prepare),
            patch("onboardrr.zerobyte.sync_if_available", return_value={"status": "scheduled"}) as backup,
        ):
            client.return_value._request.return_value = []
            result = self.invoke("install-stack", "openbao", "lab", *TRUST, "--topology", "openbao-snapshot", "--apply")
        self.assertEqual(result["status"], "running")
        self.assertEqual(steps, ["deploy", "prepare", "deploy"])
        configure.assert_called_once_with("lab", ensure=True, require_core=False, render_project="openbao-snapshot")
        self.assertTrue(self.runs.component_completed(run["id"], "openbao-agent"))
        backup.assert_called_once()

    def test_failed_nested_komodo_agent_preparation_does_not_advance_the_run(self):
        run = self.runs.open("lab")
        blocked = {"status": "blocked", "blockers": ["Agent verification failed."]}
        with (
            patch("onboardrr.ssh.load_public_key"),
            patch("onboardrr.ssh.agent_identity"),
            patch("onboardrr.ssh.connect"),
            patch("onboardrr.ssh.script", return_value='{"backend":"ferretdb"}') as script,
            patch("onboardrr.cli_hosts.configured_compose_agent") as configure,
            patch("onboardrr.cli_hosts.prepare_linux", return_value=blocked),
            patch("onboardrr.baseline.deploy_baseline") as baseline,
        ):
            error = self.invoke("install-stack", "komodo", "lab", *TRUST, "--apply", code=1)
        self.assertIn("Agent verification failed.", error)
        configure.assert_called_once_with("lab", ensure=True, require_core=True, render_project="komodo")
        self.assertFalse(self.runs.component_completed(run["id"], "openbao-agent"))
        script.assert_called_once()
        self.assertTrue(json.loads(script.call_args.args[2])["probe"])
        baseline.assert_not_called()

    def test_compose_file_deployment_cannot_be_mixed_with_project_maintenance(self):
        args = ("compose-update", "lab", *TRUST)
        with (patch("onboardrr.cli_deploy.manage_compose_files") as files,
              patch("onboardrr.cli_deploy.update_stack") as project):
            for flags in (("--deploy", "--file", "compose.a.yml"), ("--list-files", "--apply"),
                          ("--file", "compose.a.yml", "--all"), ("--workspace", "wrong", "--all")):
                with self.subTest(flags=flags):
                    self.invoke(*args, *flags, code=1)
            files.assert_not_called()
            project.assert_not_called()
            selected = ("compose.a.yml", "compose.b.yml")
            files.return_value = {"status": "deployment-incomplete", "blockers": ["Check service readiness."]}
            result = self.invoke(*args, "--file", selected[0], "--file", selected[1], "--apply", "--deploy", code=1)
            self.assertEqual(result, files.return_value)
            files.assert_called_once_with(self.database, self.device, Path("trusted"), Path("operator.pub"),
                                           files=list(selected), workspace=None, apply=True, deploy=True, wud_url=None)
            project.return_value = {"status": "preview"}
            self.invoke("compose-update", "lab", "media", *TRUST, "--refresh")
            self.assertEqual(project.call_args.args[2], "media")
            self.assertTrue(project.call_args.kwargs["refresh"])
            self.assertFalse(project.call_args.kwargs["apply"])

    def test_monitoring_removal_preview_filters_component_ownership_without_authentication(self):
        record = {"owned": ["prometheus", "wud-watch", "wud-cron", "dozzle"]}
        with (patch("onboardrr.monitoring.monitoring_registration", return_value=record),
              patch("onboardrr.glances.read_registration", return_value=None),
              patch("onboardrr.cli_integrations.komodo_client") as authenticate):
            result = self.invoke("monitoring", "lab", "--component", "wud", "--remove")
            self.assertEqual(result, {"status": "preview", "owned": ["wud-cron", "wud-watch"]})
            missing = self.invoke("monitoring", "lab", "--component", "glances", "--remove", "--apply")
            self.assertEqual(missing["status"], "absent")
            authenticate.assert_not_called()

    def test_pangolin_network_checkpoint_uses_the_pending_step_and_never_enrolls_during_preview(self):
        args = ("pangolin-network", "org", "lab", "--checkpoint", "--ipv4", "192.168.10.8")
        with (
            patch("onboardrr.cli_integrations.pangolin_client"),
            patch("onboardrr.cli_integrations.configured_newt_openbao") as credentials,
            patch("onboardrr.cli_integrations.enroll_site", return_value={"status": "applied"}) as enroll,
            patch("onboardrr.cli_integrations.enrollment_site", return_value=None),
            patch.object(RunStore, "latest") as latest,
        ):
            self.assertIn("does not have a Pangolin site", self.invoke(*args, code=1))
            credentials.assert_not_called()
            enroll.assert_not_called()
            for step, routes in (("komodo-stacks", True), ("pangolin", False)):
                latest.return_value = {"next_step": step}
                self.invoke(*args, "--apply")
                self.assertIs(enroll.call_args.kwargs["sync_routes"], routes)
                self.assertEqual(enroll.call_args.kwargs["ipv4"], "192.168.10.8")

    def test_backups_require_explicit_purge_and_surface_incomplete_apply(self):
        with (patch("onboardrr.zerobyte_retirement.retire", return_value={"status": "preview"}) as retire,
              patch("onboardrr.portabase.sync", return_value={"backup_jobs_active": True}) as sync):
            self.invoke("zerobyte-retire", "lab", *TRUST)
            self.assertEqual(retire.call_args.kwargs, {"apply": False, "purge": False})
            self.invoke("zerobyte-retire", "lab", *TRUST, "--apply", "--purge-archives")
            self.assertEqual(retire.call_args.kwargs, {"apply": True, "purge": True})
            self.invoke("portabase-sync", "lab", *TRUST, "--project", "database")
            self.assertEqual(sync.call_args.kwargs, {"apply": False, "purge": False, "project": "database"})
            self.invoke("portabase-sync", "lab", *TRUST, "--apply", "--purge-backups", code=1)
            self.assertEqual(sync.call_args.kwargs, {"apply": True, "purge": True, "project": None})

    def test_selective_retirement_rejects_mixed_scopes_and_preserves_monitoring(self):
        with (
            patch("onboardrr.cli_retirement.komodo_client") as komodo,
            patch("onboardrr.cli_retirement.retire_baseline", return_value={"status": "applied"}) as retire,
            patch("onboardrr.cli_retirement.configured_monitoring") as monitoring,
        ):
            for flags in (("--stack-kind", "docker", "--purge"), ("--delete-owned-private-route",),
                          ("--detach-private-routes",), ("--include-untracked-monitoring", "--skip-monitoring")):
                with self.subTest(flags=flags):
                    self.invoke("retire", "lab", "--apply", *flags, code=1)
            komodo.assert_not_called()
            retire.assert_not_called()
            self.invoke("retire", "lab", "--stack-kind", "network", "--apply")
        self.assertEqual(retire.call_args.kwargs["stack_kind"], "network")
        self.assertFalse(retire.call_args.kwargs["remove_monitoring"])
        monitoring.assert_not_called()

    def test_reconcile_linux_only_does_not_require_komodo_and_reports_verification_failure(self):
        with (patch("onboardrr.cli_deploy.komodo_client") as komodo,
              patch("onboardrr.cli_deploy.reconcile", return_value={"status": "incomplete"}) as reconcile):
            self.invoke("reconcile", "lab", *TRUST, "--only", "linux", code=1)
        komodo.assert_not_called()
        self.assertIsNone(reconcile.call_args.args[2])
        self.assertTrue(reconcile.call_args.kwargs["local"])
        self.assertFalse(reconcile.call_args.kwargs["apply"])

    def test_periphery_recovery_starts_locally_without_legacy_mount_arguments(self):
        args = ("periphery-recover", "lab", *TRUST)
        with (patch("onboardrr.cli_deploy.komodo_client"),
              patch("onboardrr.cli_deploy.recover_outbound", return_value={"status": "ready"}) as recover):
            self.invoke(*args, "--bootstrap", "--apply")
            options = recover.call_args.kwargs
            self.assertTrue(options["bootstrap"])
            self.assertFalse(options["replace_agent_key"])
            self.assertIsNone(options["cifs_source"])
            self.assertIsNone(options["nfs_source"])
            self.invoke(*args, "--nfs-source", "storage.local:/lab")
            self.assertEqual(recover.call_args.kwargs["nfs_source"], "storage.local:/lab")
            self.assertFalse(recover.call_args.kwargs["apply"])

    def test_nas_preparation_keeps_ssh_paths_and_limits_registry_access_to_apply(self):
        self.inventory.set_profile("lab", "nas")
        with (patch("onboardrr.nas.prepare", return_value={"status": "verified"}) as prepare,
              patch("onboardrr.registry.docker_hub_credentials") as credentials):
            args = ("prepare", "lab", *TRUST, "--component", "docker-auth")
            self.invoke(*args)
            credentials.assert_not_called()
            self.assertIsNone(prepare.call_args.kwargs["docker_auth"])
            self.invoke(*args, "--apply")
            self.assertEqual(prepare.call_args.args[2:4], (Path("trusted"), Path("operator.pub")))
            self.assertIs(prepare.call_args.kwargs["docker_auth"], credentials.return_value)
            credentials.assert_called_once()

    def test_komodo_registration_never_falls_back_to_new_server_after_failed_adoption(self):
        with (
            patch("onboardrr.cli_deploy.komodo_client") as api,
            patch("onboardrr.cli_deploy.configured_openbao"),
            patch("onboardrr.cli_deploy.legacy_periphery", return_value={"legacy": True}),
            patch("onboardrr.cli_deploy.adopt_legacy_periphery", return_value=None) as adopt,
            patch("onboardrr.cli_deploy.register_device", return_value={"status": "registered"}) as register,
        ):
            api.return_value.version.return_value = "2.0"
            args = ("komodo", "register", "lab")
            self.assertTrue(self.invoke(*args, *TRUST)["legacy"])
            self.assertIn("verified HTTPS", self.invoke(*args, *TRUST, "--apply", "--expect-legacy", code=1))
            register.assert_not_called()
            adopt.assert_called_once()
            self.invoke(*args, "--periphery-host", "2001:db8::1", "--apply", "--expected-version", "2.0")
            self.assertEqual(register.call_args.args[2:4], ("wss://[2001:db8::1]:8120", "2.0"))

    def test_unregister_preserves_passkey_without_explicit_retirement_credentials(self):
        with (patch("onboardrr.cli_deploy.komodo_client"),
              patch("onboardrr.cli_deploy.retire_komodo_registration", return_value={"status": "removed"}) as remove,
              patch("onboardrr.cli_deploy.token_file") as read):
            args = ("komodo", "unregister", "lab", "--apply")
            self.invoke(*args)
            self.assertEqual(remove.call_args.kwargs, {"apply": True, "bao": None})
            self.assertIn("token file", self.invoke(*args, "--delete-passkey", code=1))
            remove.assert_called_once()
            read.assert_not_called()

    def test_owned_legacy_periphery_requires_a_verified_stop_after_detachment(self):
        args = ("baseline", "lab", "--remove", "--kind", "periphery", *TRUST, "--apply")
        with (
            patch("onboardrr.cli_deploy.komodo_client"),
            patch("onboardrr.retirement.ensure_stacks_detached") as detach,
            patch("onboardrr.cli_deploy.retirement_plan", return_value={"actions": []}) as plan,
            patch("onboardrr.baseline.deploy_baseline", return_value={"legacy_periphery": True}),
            patch("onboardrr.cli_deploy.retire_host") as stop,
        ):
            self.assertIn("owned legacy", self.invoke(*args, code=1))
            stop.assert_not_called()
            plan.return_value["actions"] = [{"kind": ResourceKind.KOMODO_SERVER, "action": "remove"}]
            stop.return_value = {"periphery_status": "unknown"}
            self.assertEqual(self.invoke(*args, code=1)["status"], "blocked")
            stop.return_value = {"periphery_status": "stopped"}
            result = self.invoke(*args)
            self.assertEqual(result["status"], "stopped")
            self.assertTrue(result["warnings"])
            self.assertEqual(detach.call_count, 3)
            self.assertTrue(stop.call_args.kwargs["stop_periphery"])
            stop.return_value = {"periphery_status": "absent"}
            self.assertEqual(self.invoke(*args)["status"], "absent")

    def test_post_install_baseline_issue_keeps_komodo_result_and_reports_backup_warning(self):
        stack = {"status": "running", "periphery_version": "2.0"}
        issue = {"status": "blocked", "blockers": ["Local data mismatch."],
                 "zerobyte": {"status": "unavailable", "reason": "Repository unavailable."}}
        with (patch("onboardrr.platform_stacks.install_stack", return_value=stack) as install,
              patch("onboardrr.baseline.deploy_baseline", return_value=issue) as baseline):
            cmd = ("install-stack", "komodo", "lab", *TRUST)
            self.assertIn("topology", self.invoke(*cmd, "--offline-recovery", code=1))
            install.assert_not_called()
            result = self.invoke(*cmd, "--apply", code=1)
            self.assertEqual(result["status"], "running")
            self.assertEqual(result["blockers"], issue["blockers"])
            self.assertEqual(result["warnings"], ["Zerobyte · Repository unavailable."])
            self.assertEqual(baseline.call_args.kwargs["core_version"], "2.0")

    def test_nas_bootstrap_supplies_one_initial_password_without_printing_it(self):
        self.inventory.set_profile("lab", "nas")
        args = ("bootstrap-key", "lab", *TRUST, "--prepare-nas", "--password-stdin")
        with (patch("onboardrr.ssh.load_public_key"),
              patch("onboardrr.ssh.connect") as connect,
              patch("onboardrr.nas.prepare_bootstrap") as bootstrap,
              patch("onboardrr.ssh.enroll", return_value={"id": "run"}) as enroll):
            with patch("sys.stdin", StringIO("\n")):
                self.assertIn("required", self.invoke(*args, code=1))
            connect.assert_not_called()
            with patch("sys.stdin", StringIO("synthetic-value\n")):
                result = self.invoke(*args)
            self.assertEqual(result, {"device": "lab", "key_verified": True, "run_id": "run"})
            self.assertEqual(connect.call_args.kwargs["password"], "synthetic-value")
            self.assertEqual(bootstrap.call_args.args[2], "synthetic-value")
            self.assertFalse(enroll.call_args.kwargs["complete"])

    def test_host_retirement_preview_never_connects_to_the_control_plane_or_requests_sudo(self):
        sudo = Mock()
        with (patch("onboardrr.cli_retirement.komodo_client") as komodo,
              patch("onboardrr.cli_retirement.pangolin_client") as pangolin,
              patch("onboardrr.cli_retirement.configured_newt_openbao") as vault,
              patch("onboardrr.cli_retirement.retire_host", return_value={"status": "preview"}) as host,
              patch("onboardrr.cli_retirement.retire_credentials", return_value={"status": "preview"}) as keys):
            self.invoke("retire-host", "lab", *TRUST, "--ask-become-pass", "--stop-periphery", sudo_input=sudo)
            self.invoke("retire-credentials", "lab")
            self.assertIsNone(host.call_args.kwargs["password"])
            keys.assert_called_once_with(self.database, self.device, None, None, None)
            for remote in (sudo, komodo, pangolin, vault):
                remote.assert_not_called()

    def test_goku_purge_only_targets_an_explicit_root_with_the_enrolled_key(self):
        args = ("retire", "lab", "--apply", "--purge", "--goku-data-root", "~/stacks")
        with (patch("onboardrr.cli_retirement.komodo_client"),
              patch("onboardrr.cli_retirement.pangolin_client"),
              patch("onboardrr.cli_retirement.purge_goku", return_value={"status": "removed"}) as purge):
            self.assertIn("enrolled --public-key", self.invoke(*args, code=1))
            purge.assert_not_called()
            self.invoke(*args, *TRUST)
            self.assertEqual(purge.call_args.kwargs, {
                "roots": {"/share/docker/komodo/data": self.database.parent / "stacks"},
                "public_key": Path("operator.pub"), "known_hosts": Path("trusted"),
            })

    def test_empty_command_requires_interactive_terminal_before_starting_ui(self):
        with (patch("onboardrr.__main__.load_controller_settings"),
              patch("onboardrr.tui.OnboardrrApp") as app,
              patch("sys.stdin.isatty", return_value=False) as interactive,
              patch("sys.stdout.isatty", return_value=True),
              redirect_stderr(StringIO()) as error):
            self.assertEqual(entrypoint([]), 1)
            self.assertIn("interactive terminal", error.getvalue())
            app.assert_not_called()
            interactive.return_value = True
            self.assertEqual(entrypoint([]), 0)
            app.return_value.run.assert_called_once()

    def test_entrypoint_handles_an_interrupted_operator_without_a_traceback(self):
        with (patch("onboardrr.__main__.load_controller_settings", side_effect=KeyboardInterrupt),
              redirect_stderr(StringIO()) as error):
            self.assertEqual(entrypoint(["list"]), 130)
        self.assertEqual(error.getvalue(), "onboardrr: interrupted.\n")

    def test_incomplete_terminal_installation_reports_missing_ui_packages_without_breaking_cli(self):
        original_import = builtins.__import__

        def partial_install(name, *args, **kwargs):
            if name.split(".")[0] == missing:
                raise ModuleNotFoundError(name=missing)
            return original_import(name, *args, **kwargs)

        for missing in ("rich", "textual"):
            with (self.subTest(missing=missing), patch.dict(sys.modules), redirect_stderr(StringIO()) as error,
                  patch("sys.stdin.isatty", return_value=True),
                  patch("sys.stdout.isatty", return_value=True), patch("builtins.__import__", side_effect=partial_install)):
                sys.modules.pop("onboardrr.tui", None)
                self.assertEqual(main(["--database", str(self.database), "tui"]), 1)
                self.assertIn("requirements.txt", error.getvalue())
                self.assertEqual(self.invoke("list")[0]["name"], "lab")

    def test_an_unrelated_import_error_is_not_misreported_as_missing_textual(self):
        with (patch.dict(sys.modules, {"onboardrr.tui": None}), patch("sys.stdin.isatty", return_value=True),
              patch("sys.stdout.isatty", return_value=True), self.assertRaises(ModuleNotFoundError) as failure):
            main(["--database", str(self.database), "tui"])
        self.assertEqual(failure.exception.name, "onboardrr.tui")

    def test_internal_dispatch_normalizes_parser_exit_without_starting_a_command(self):
        with redirect_stderr(StringIO()), self.assertRaisesRegex(ValueError, "Invalid internal command"):
            execute_internal(["unknown-subcommand"])

    def test_command_without_a_handler_cannot_change_inventory(self):
        before = self.invoke("list")
        with patch("onboardrr.__main__.command_handlers", return_value={}):
            error = self.invoke("set-profile", "lab", "server", code=1)
        self.assertIn("Unknown Onboardrr command", error)
        self.assertEqual(self.invoke("list"), before)

    def test_missing_paramiko_leaves_local_inventory_available(self):
        with patch.dict(sys.modules, {"paramiko": None}), patch.object(onboardrr, "ssh", create=True):
            del onboardrr.ssh
            sys.modules.pop("onboardrr.ssh", None)
            with self.assertRaisesRegex(ValueError, "SSH dependencies") as error:
                ssh_module()
            self.assertEqual(error.exception.__cause__.name, "paramiko")
            self.assertEqual(self.invoke("list")[0]["name"], "lab")

    def test_event_channel_refuses_regular_files_before_dispatch(self):
        with (tempfile.TemporaryFile() as output, patch("onboardrr.__main__.load_controller_settings"),
              patch.dict(os.environ, {"ONBOARDRR_TUI_EVENT_FD": str(output.fileno())}),
              patch("onboardrr.__main__.execute") as dispatch, redirect_stderr(StringIO()) as error):
            self.assertEqual(entrypoint(["list"]), 1)
            self.assertIn("requires a private pipe", error.getvalue())
            dispatch.assert_not_called()
            self.assertEqual(output.tell(), 0)

    def test_profile_change_through_cli_preserves_the_device_id(self):
        before = self.invoke("list")[0]
        result = self.invoke("set-profile", before["name"], "server")
        self.assertEqual(result["id"], before["id"])
        self.assertEqual(result["profile"], "server")

    def test_primary_nas_preview_uses_the_inventory_and_never_opens_the_vault(self):
        nas = self.inventory.add("storage", "192.168.10.9", "operator", 22, "nas")
        with patch("onboardrr.primary_storage.configured_openbao") as vault:
            result = self.invoke("set-storage-nas", "STORAGE")
            self.assertEqual((result["status"], result["device"], result["ipv4"]),
                             ("preview", nas["name"], nas["host"]))
            self.assertEqual(result["openbao"], "services/storage/IP")
            self.assertEqual(self.inventory.storage_roles(), {})
            self.assertIn("NAS profile", self.invoke("set-storage-nas", "lab", "--apply", code=1))
            vault.assert_not_called()

    def test_ip_maintenance_previews_komodo_and_updates_local_and_remote_stacks_only_on_apply(self):
        address = "192.168.10.17"

        def network(device, known_hosts, interface, *, apply, host_bao, database, redeploy, storage_sync):
            storage_sync(device, address, apply=apply)
            if not apply:
                self.assertIsNone(redeploy)
                return {"ipv4": address}
            return {"ipv4": address, **redeploy(device, address)}

        with (
            patch.dict(os.environ, {"ONBOARDRR_KOMODO_URL": "https://komodo.example"}),
            patch("onboardrr.cli_hosts.sync_host_network", side_effect=network),
            patch("onboardrr.cli_hosts.configured_openbao") as vault,
            patch("onboardrr.cli_hosts.sync_storage_ip") as storage,
            patch("onboardrr.cli_hosts.komodo_client") as api,
            patch("onboardrr.cli_hosts.dependent_stacks", return_value=[("id", "media", "running")]),
            patch("onboardrr.baseline.sync_baseline_ipv4", return_value={"baseline": "done"}) as local,
            patch("onboardrr.cli_hosts.refresh_komodo_host_ip", return_value={"deployed": ["media"]}) as refresh,
        ):
            api.return_value.sync_periphery_ip.return_value = {"state": "preview"}
            args = ("wifi", "lab", "--sync", "--known-hosts", "trusted")
            preview = self.invoke(*args)
            self.assertEqual(preview["komodo_stacks"], [{"name": "media", "state": "running"}])
            api.return_value.sync_periphery_ip.assert_called_once_with("lab", address, apply=False)
            vault.assert_not_called()
            local.assert_not_called()
            refresh.assert_not_called()
            result = self.invoke(*args, "--apply")
            self.assertEqual(result, {"ipv4": address, "baseline": "done", "deployed": ["media"]})
            local.assert_called_once_with(self.device, Path("trusted"), address)
            storage.assert_called_with(self.database, self.device, Path("trusted"), address, apply=True)
            vault.assert_called_once_with(mount="hosts")

    def test_termix_override_does_not_change_the_inventory_or_enable_removal(self):
        updated = self.invoke("set-host", "lab", "lab-test.local")
        self.assertEqual(updated["id"], self.device["id"])
        with (patch("onboardrr.termix.configured_termix") as client,
              patch("onboardrr.termix.register", return_value={"status": "registered"}) as register):
            args = ("termix", "lab", "--address", "192.168.10.15", "--apply")
            self.assertIn("only used to register", self.invoke(*args, "--remove", code=1))
            client.assert_not_called()
            self.invoke(*args)
            register.assert_called_once_with(self.database, updated, client.return_value, apply=True,
                                             remove=False, address="192.168.10.15")
        self.assertEqual(self.inventory.get("lab"), updated)

    def test_format_does_not_infer_confirmation_from_the_selected_usb_device(self):
        device = "/dev/disk/by-id/usb-fixture-part1"
        with patch("onboardrr.cli_hosts.configure_usb_storage", return_value={"status": "preview"}) as configure:
            self.invoke("usb-storage", "lab", *TRUST, "--format", "--usb-device", device)
            self.assertEqual(configure.call_args.kwargs["usb_device"], device)
            self.assertTrue(configure.call_args.kwargs["format_volume"])
            self.assertFalse(configure.call_args.kwargs["apply"])
            self.assertIsNone(configure.call_args.kwargs["confirm_device"])

    def test_explicit_openbao_agent_cannot_be_marked_complete_when_its_configuration_is_missing(self):
        run = self.runs.open("lab")
        with patch("onboardrr.linux.run_playbook", return_value={"mode": "apply"}) as playbook:
            for options in ((), ("--skip-openbao-agent",)):
                with self.subTest(options=options):
                    self.invoke("prepare", "lab", "--component", "openbao-agent", "--apply", *options, code=1)
                    self.assertFalse(self.runs.component_completed(run["id"], "openbao-agent"))
            playbook.assert_not_called()

    def test_preflight_invalid_key_modes_never_start_an_ssh_session(self):
        with patch("onboardrr.cli_hosts.ssh_module") as load, patch("onboardrr.cli_hosts.request_input", return_value=None):
            for options, message in (
                (("--ssh-only",), "--use-key"), (("--use-key",), "--public-key"),
                (("--password-stdin",), "too long"), ((), "Use a terminal"),
            ):
                with self.subTest(options=options), patch("sys.stdin", StringIO("x" * 4097)):
                    self.assertIn(message, self.invoke("preflight", "lab", *options, code=1))
            ssh = load.return_value
            ssh.connect.assert_not_called()
            ssh.command.return_value = (1, b"private diagnostic")
            error = self.invoke("preflight", "lab", *TRUST, "--ssh-only", "--use-key", code=1)
            self.assertIn("verification command", error)
            self.assertNotIn("private diagnostic", error)
            ssh.enroll.assert_not_called()

    def test_preflight_applies_a_key_only_after_blockers_clear_and_honors_storage_role(self):
        primary = self.inventory.add("keeper", "keeper.local", "operator", 22, "nas")
        with connect(self.database, write=True) as db:
            write_selection(db, "active", primary, "192.168.10.8")
        args = ["--database", str(self.database), "preflight", "lab", *TRUST, "--apply-key",
                "--komodo-host", "CORE.local.", "--pangolin-host", "edge.local"]
        with (patch("onboardrr.cli_hosts.ssh_module") as module,
              patch("onboardrr.cli_hosts.request_input", return_value="fixture-password"),
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            ssh = module.return_value
            ssh.inspect.side_effect = [{"blockers": ["Not ready"]}, {"blockers": []}]
            ssh.enroll.return_value = {"next_step": "komodo-registration"}
            self.assertEqual(main(args), 1)
            self.assertIn("Not ready", err.getvalue())
            ssh.enroll.assert_not_called()
            self.assertEqual(main(args), 0)
            self.assertEqual(ssh.inspect.call_args.args[2], {
                "goku": "192.168.10.8", "komodo": "core.local", "pangolin": "edge.local",
            })
            self.assertFalse(ssh.enroll.call_args.kwargs["reuse_key"])
            self.assertEqual(json.loads(out.getvalue()), ssh.enroll.return_value)
            self.assertNotIn("fixture-password", err.getvalue())

    def test_nas_preflight_requires_python_for_install_but_can_reuse_a_working_key(self):
        self.inventory.set_profile("lab", "nas")
        args = ["--database", str(self.database), "preflight", "lab", *TRUST, "--apply-key"]
        with (patch("onboardrr.cli_hosts.ssh_module") as module,
              patch("onboardrr.nas.inspect", return_value={"facts": {"python": "no"}, "blockers": []}),
              patch("sys.stdin", StringIO("fixture\n")), redirect_stderr(StringIO()) as err, redirect_stdout(StringIO())):
            ssh = module.return_value
            self.assertEqual(main([*args, "--password-stdin"]), 1)
            self.assertIn("Entware Python", err.getvalue())
            ssh.enroll.assert_not_called()
            ssh.enroll.return_value = {"next_step": "nas-prepare"}
            self.assertEqual(main([*args, "--use-key"]), 0)
            self.assertTrue(ssh.enroll.call_args.kwargs["reuse_key"])

    def test_bootstrap_prompts_privately_and_never_prepares_entware_on_a_pi(self):
        with (patch("onboardrr.cli_hosts.ssh_module") as module, patch("sys.stdin.isatty", return_value=True),
              patch("onboardrr.cli_hosts.getpass.getpass", return_value="fixture-password") as prompt,
              patch("onboardrr.nas.prepare_bootstrap") as prepare):
            error = self.invoke("bootstrap-key", "lab", *TRUST, "--prepare-nas", code=1)
            self.assertIn("Entware", error)
            self.assertNotIn("fixture-password", error)
            prompt.assert_called_once()
            prepare.assert_not_called()
            module.return_value.enroll.assert_not_called()

    def test_profile_specific_preparation_rejects_mixed_arguments_before_host_or_vault_access(self):
        with (patch("onboardrr.cli_hosts.prepare_linux") as linux, patch("onboardrr.nas.prepare") as nas,
              patch("onboardrr.cli_hosts.configured_openbao") as vault):
            for profile, arguments, reason in (
                ("raspberry-pi", ("--system-only", "--component", "goku-mounts"), "NFS source"),
                ("raspberry-pi", ("--swappiness", "0"), "server profile"),
                ("raspberry-pi", TRUST, "only needed for NAS"),
                ("raspberry-pi", ("--component", "docker", "--nfs-source", "keeper:/lab"), "full preparation"),
                ("raspberry-pi", ("--component", "goku-mounts"), "explicit legacy NFS"),
                ("nas", ("--component", "bluetooth"), "Linux profile"),
                ("nas", ("--system-only",), "Linux mount"),
                ("nas", ("--component", "docker"), "--public-key"),
            ):
                with self.subTest(profile=profile, arguments=arguments):
                    self.inventory.set_profile("lab", profile)
                    self.assertIn(reason, self.invoke("prepare", "lab", *arguments, code=1))
            linux.assert_not_called()
            nas.assert_not_called()
            vault.assert_not_called()

    def test_server_optional_shares_require_openbao_and_use_the_primary_nas_identity(self):
        self.inventory.set_profile("lab", "server")
        primary = self.inventory.add("keeper", "keeper.local", "operator", 22, "nas")
        with connect(self.database, write=True) as db:
            write_selection(db, "active", primary, "192.168.10.8")
        args = ("prepare", "lab", "--nfs-source", "keeper:/lab", "--dev-source", "//keeper/dev",
                "--swappiness", "0", "--inotify-instances", "512", "--skip-openbao-agent")
        bao = Mock()
        bao.read.return_value = "operator", "fixture-password"
        with (patch.dict(os.environ, {"ONBOARDRR_BAO_LAYOUT": "split"}),
              patch("onboardrr.cli_hosts.configured_openbao", side_effect=[None, bao]),
              patch("onboardrr.linux.run_playbook", return_value={"mode": "check"}) as playbook):
            self.assertIn("Configure OpenBao", self.invoke(*args, code=1))
            playbook.assert_not_called()
            self.assertEqual(self.invoke(*args), {"mode": "check"})
            bao.read.assert_called_once_with("deployments/storage/keeper", "smb_username", "smb_password")
            variables = playbook.call_args.args[3]
            self.assertEqual(variables["onboardrr_optional_mounts"], {"dev": "//keeper/dev"})
            self.assertEqual(variables["onboardrr_nfs_source"], "keeper:/lab")
            self.assertEqual(variables["onboardrr_swappiness"], 0)
            self.assertEqual(variables["onboardrr_inotify_instances"], 512)
            self.assertTrue(playbook.call_args.kwargs["check"])

    def test_nas_storage_preview_is_read_only_and_agent_completion_requires_success(self):
        self.inventory.set_profile("lab", "nas")
        run = self.runs.open("lab")
        args = ("prepare", "lab", *TRUST, "--component")
        with (patch("onboardrr.ssh.connect") as ssh, patch("onboardrr.nas.prepare_openbao") as prepare,
              patch("onboardrr.cli_hosts.sudo_password") as sudo):
            preview = self.invoke(*args, "goku-mounts")
            self.assertEqual(preview["periphery"], "goku.local:/onboardrr-lab")
            ssh.assert_not_called()
            sudo.assert_not_called()
            prepare.side_effect = [{"blockers": ["Docker unavailable"]}, {"mode": "apply"}]
            agent = (*args, "openbao-agent", "--apply", "--ensure-openbao-agent", "--require-komodo-agent",
                     "--render-project", "komodo")
            self.invoke(*agent, code=1)
            self.assertFalse(self.runs.component_completed(run["id"], "openbao-agent"))
            self.invoke(*agent)
            self.assertTrue(self.runs.component_completed(run["id"], "openbao-agent"))
            self.assertEqual(prepare.call_args.kwargs, {"apply": True, "ensure": True, "require_core": True,
                                                       "render_project": "komodo"})

    def test_wifi_with_no_vault_accepts_private_terminal_prompts_but_refuses_unattended_apply(self):
        args = ("wifi", "lab", "--apply", "--band", "5G")
        with (patch("onboardrr.wifi.run_playbook", return_value={"mode": "apply"}) as playbook,
              patch("onboardrr.cli_hosts.request_input", return_value=None) as prompt,
              patch("sys.stdin", StringIO("network\n")) as stdin):
            self.assertIn("Use a terminal", self.invoke(*args, code=1))
            playbook.assert_not_called()
            with (patch.object(stdin, "isatty", return_value=True),
                  patch("onboardrr.cli_hosts.getpass.getpass", return_value="fixture-password"),
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
                self.assertEqual(main(["--database", str(self.database), *args]), 0)
                self.assertNotIn("fixture-password", err.getvalue() + out.getvalue())
            terminal_variables = playbook.call_args.args[3]
            prompt.side_effect = ("network", "fixture-password")
            self.assertEqual(self.invoke(*args), {"mode": "apply"})
            self.assertEqual(playbook.call_args.args[3], terminal_variables)
            self.assertEqual(terminal_variables["onboardrr_wifi_band"], "5G")
            self.assertFalse(playbook.call_args.kwargs["check"])

    def test_wifi_refuses_wrong_profiles_and_never_prompts_around_a_vault_error(self):
        with (patch("onboardrr.cli_hosts.configured_openbao") as vault,
              patch("onboardrr.cli_hosts.request_input") as prompt,
              patch("onboardrr.cli_hosts.configure_wifi") as configure):
            self.inventory.set_profile("lab", "server")
            self.assertIn("Raspberry Pi", self.invoke("wifi", "lab", "--apply", code=1))
            vault.assert_not_called()
            self.inventory.set_profile("lab", "raspberry-pi")
            vault.return_value.read.side_effect = HttpStatusError("OpenBao", "read", 403)
            self.assertIn("HTTP 403", self.invoke("wifi", "lab", "--band", "2G", "--apply", code=1))
            prompt.assert_not_called()
            configure.assert_not_called()

    def test_localization_stops_on_a_host_error_and_skips_an_already_local_nas(self):
        self.inventory.set_profile("lab", "nas")
        args = ("localize-storage", "lab", *TRUST, "--apply")
        with (patch("onboardrr.ssh.load_public_key"), patch("onboardrr.ssh.agent_identity"),
              patch("onboardrr.ssh.connect") as ssh,
              patch("onboardrr.ssh.script", side_effect=[b'{"error":"Changed storage"}', b'{}']) as probe):
            self.assertIn("Changed storage", self.invoke(*args, code=1))
            self.assertEqual(self.invoke(*args)["status"], "already-local")
            self.assertEqual(ssh.call_args.args[1], Path("trusted"))
            self.assertEqual(probe.call_count, 2)
            for request in probe.call_args_list:
                self.assertTrue(request.kwargs["entware"])
                self.assertEqual(json.loads(request.args[2]), {"device": "lab", "read": True})

    def test_pangolin_reference_uses_the_selected_origin_and_redacts_newt_credentials(self):
        os.environ.update(ONBOARDRR_PANGOLIN_URL="https://default.example.org", ONBOARDRR_PANGOLIN_API_TOKEN="fixture")
        site = {"siteId": 10, "type": "newt", "name": "Lab"}
        args = ("pangolin", "org", "lab")
        with patch.object(JsonService, "request", autospec=True) as request:
            request.return_value = {"data": {**site, "newtId": "private", "secret": "private"}}
            self.assertIn("HTTPS origin", self.invoke(*args, "--url", "http://insecure.example.org", code=1))
            request.assert_not_called()
            self.assertEqual(self.invoke(*args), site)
            self.assertEqual(request.call_args.args[0].host, "default.example.org")
            self.assertEqual(self.invoke(*args, "--url", "https://other.example.org"), site)
            service, method, path = request.call_args.args
            self.assertEqual((service.host, method, path), ("other.example.org", "GET", "/v1/org/org/site/lab"))

    def test_pangolin_reuses_verified_newt_identity_and_preserves_a_pending_non_network_step(self):
        run = self.runs.open("lab")
        self.runs.complete_step(run["id"], "ssh")
        site = {"siteId": 10, "niceId": "lab", "type": "newt", "newtId": "fixture-id"}
        args = ("pangolin-enroll", "org", "lab", "--site-only")
        with (patch("onboardrr.cli_integrations.pangolin_client") as api,
              patch("onboardrr.cli_integrations.configured_newt_openbao") as vault,
              patch("onboardrr.cli_integrations.configure_private_network", return_value={"status": "ready"}) as routes):
            api.return_value.site.return_value = site
            self.assertEqual(self.invoke(*args)["action"], "reuse")
            vault.assert_not_called()
            vault.return_value.mount = "services"
            vault.return_value.fields_with_version.side_effect = [
                ({"ID": identity, "SECRET": "fixture"}, 1) for identity in ("other", "fixture-id")
            ]
            self.assertIn("Newt identity", self.invoke(*args, "--apply", code=1))
            self.assertEqual(self.runs.show(run["id"])["resources"], [])
            self.assertEqual(self.invoke(*args, "--apply")["action"], "reuse")
            saved = self.runs.show(run["id"])
            self.assertEqual(saved["next_step"], "komodo-registration")
            item, = saved["resources"]
            self.assertEqual((item["kind"], item["reference"], item["ownership"]), ("pangolin-site", "10", "reused"))
            self.invoke("pangolin-network", "org", "lab", "--apply", "--checkpoint", "--ipv4", "192.168.10.8")
            routes.assert_called_once_with(api.return_value, self.device, site, database=self.database,
                                           ipv4="192.168.10.8", apply=True)
            api.return_value.request.assert_not_called()

    def test_monitoring_scopes_registration_and_retirement_to_the_selected_service(self):
        args = ("monitoring", "lab", "--component", "wud", "--apply")
        with (patch("onboardrr.cli_integrations.komodo_client") as komodo,
              patch("onboardrr.monitoring.configured_openbao") as accounts,
              patch("onboardrr.monitoring.Monitoring.run", return_value={"status": "ready"}) as register,
              patch("onboardrr.monitoring.Monitoring.retire", return_value={"status": "removed"}) as retire):
            self.assertEqual(self.invoke(*args, "--remove"), {"status": "absent"})
            komodo.assert_not_called()
            self.assertIn("ONBOARDRR_MONITORING_HOST", self.invoke(*args, code=1))
            os.environ["ONBOARDRR_MONITORING_HOST"] = "monitor.local"
            self.invoke(*args, "--ipv4", "192.168.10.8")
            register.assert_called_once_with(self.device, apply=True, ipv4="192.168.10.8", component="wud")
            record = {"owned": ["prometheus", "wud-watch", "wud-cron"]}
            save_monitoring_registration(self.database, self.device["id"], record)
            self.invoke(*args, "--remove")
            retire.assert_called_once_with(self.device, record, component="wud")
            accounts.assert_not_called()

    def test_glances_removal_does_not_use_shared_monitoring_configuration(self):
        save_registration(self.database, self.device["id"], {"central": True})
        with (patch("onboardrr.cli_integrations.komodo_client") as client,
              patch("onboardrr.cli_integrations.configured_monitoring") as shared,
              patch("onboardrr.glances.reconcile_glances", return_value={"status": "removed"}) as glances):
            self.invoke("monitoring", "lab", "--component", "glances", "--remove", "--apply")
            glances.assert_called_once_with(client.return_value, self.database, self.device, apply=True,
                                             remove=True, ipv4=None)
            shared.assert_not_called()

    def test_glances_uses_the_selected_public_key_and_trusted_host_file_for_the_agent_check(self):
        with (patch("onboardrr.cli_integrations.komodo_client") as client,
              patch("onboardrr.glances.reconcile_glances", return_value={"status": "preview"}) as glances):
            self.invoke("monitoring", "lab", "--component", "glances", *TRUST)
            glances.assert_called_once_with(client.return_value, self.database, self.device, apply=False,
                                            remove=False, ipv4=None, public_key=Path("operator.pub"),
                                            known_hosts=Path("trusted"))

    def test_zerobyte_unavailability_only_fails_an_apply_and_preserves_the_ssh_identity(self):
        args = ("zerobyte-sync", "lab", *TRUST)
        with (patch("onboardrr.zerobyte.configuration", return_value=None) as settings,
              patch("onboardrr.ssh.load_public_key"), patch("onboardrr.ssh.agent_identity") as identity,
              patch("onboardrr.ssh.connect") as connect_host,
              patch("onboardrr.zerobyte.sync_connected", return_value={"status": "repository-unavailable"}) as sync):
            self.assertEqual(self.invoke(*args)["status"], "skipped")
            connect_host.assert_not_called()
            settings.return_value = {"url": "https://backup.example.org"}
            for apply, options in ((False, ()), (True, ("--apply",))):
                self.assertEqual(self.invoke(*args, *options, code=int(apply))["status"], "repository-unavailable")
                self.assertIs(sync.call_args.kwargs["apply"], apply)
                self.assertTrue(sync.call_args.kwargs["inspect_backups"])
                self.assertEqual(sync.call_args.kwargs["known_hosts"], Path("trusted"))
                self.assertIs(sync.call_args.kwargs["identity"], identity.return_value.__enter__.return_value)

    def test_missing_komodo_origin_still_refreshes_local_baseline_after_wifi_change(self):
        vault = Mock()
        vault.read.return_value = ("network", "fixture-password")
        network = {"links": {"wlan0": {"type": "wifi", "addresses": ["192.168.10.8"]}}}
        with (patch("onboardrr.cli_hosts.configured_openbao", return_value=vault),
              patch("onboardrr.wifi.run_playbook", return_value={"mode": "apply"}),
              patch("onboardrr.wifi.probe_network", return_value=network),
              patch("onboardrr.wifi.publish_host_ipv4") as publish,
              patch("onboardrr.baseline.sync_baseline_ipv4", return_value={"baseline": "updated"}) as local,
              patch("onboardrr.cli_hosts.komodo_client") as remote):
            result = self.invoke("wifi", "lab", "--apply", "--known-hosts", "trusted")
            self.assertEqual(result["baseline"], "updated")
            self.assertEqual(result["openbao_path"], "hosts/lab/IP")
            publish.assert_called_once_with(vault, "lab", "192.168.10.8")
            local.assert_called_once_with(self.device, Path("trusted"), "192.168.10.8")
            remote.assert_not_called()

    def test_default_preparation_is_local_and_explicit_nfs_does_not_load_smb_credentials(self):
        with (patch("onboardrr.cli_hosts.configured_openbao") as vault,
              patch("onboardrr.linux.run_playbook", return_value={"mode": "check"}) as playbook):
            self.invoke("prepare", "lab")
            variables = playbook.call_args.args[3]
            self.assertTrue(variables["onboardrr_system_only"])
            self.assertNotIn("onboardrr_nfs_source", variables)
            self.invoke("prepare", "lab", "--component", "goku-mounts", "--nfs-source", "keeper:/lab")
            variables = playbook.call_args.args[3]
            self.assertEqual(variables["onboardrr_nfs_source"], "keeper:/lab")
            self.assertNotIn("onboardrr_managed_smb_credentials", variables)
            vault.assert_not_called()

    def test_baseline_removal_scope_must_be_unambiguous_and_local_preview_needs_no_core(self):
        args = ("baseline", "lab", *TRUST)
        with (patch("onboardrr.cli_deploy.komodo_client") as core,
              patch("onboardrr.baseline.deploy_baseline", return_value={"status": "preview"}) as deploy,
              patch("onboardrr.cli_deploy.retire_host") as legacy):
            for options in (("--kind", "periphery"), ("--remove", "--kind", "periphery", "--kind", "network"),
                            ("--remove", "--agents-only")):
                with self.subTest(options=options):
                    self.invoke(*args, *options, code=1)
            deploy.assert_not_called()
            self.invoke(*args, "--remove", "--kind", "periphery")
            self.assertEqual(deploy.call_args.args[2], ("periphery",))
            self.assertEqual(deploy.call_args.kwargs, {"remove": True, "apply": False})
            core.assert_not_called()
            legacy.assert_not_called()

    def test_komodo_preview_and_adoption_keep_the_existing_server_and_inventory_endpoint(self):
        args = ("komodo", "register", "lab", *TRUST)
        existing = {"server_id": "existing", "registration": "legacy-inbound"}
        with (patch("onboardrr.cli_deploy.komodo_client") as client,
              patch("onboardrr.cli_deploy.legacy_periphery", return_value=None),
              patch("onboardrr.cli_deploy.adopt_legacy_periphery", return_value=existing) as adopt,
              patch("onboardrr.cli_deploy.register_device") as register):
            api = client.return_value
            api.reference.return_value = {"templates": ["monitoring"]}
            self.assertEqual(self.invoke("komodo", "inspect", "reference"), api.reference.return_value)
            api.version.return_value = "2.0"
            api.existing_server.side_effect = [None, "existing"]
            for action in ("create", "reuse"):
                result = self.invoke(*args)
                self.assertEqual(result["action"], action)
                self.assertEqual(result["address"], "wss://lab.local:8120")
            self.invoke(*args, "--expect-legacy", "--apply", "--periphery-host", "other.local", code=1)
            adopt.assert_not_called()
            self.assertEqual(self.invoke(*args, "--expect-legacy", "--apply", "--expected-version", "2.0"), existing)
            register.assert_not_called()
            adopt.return_value = None
            register.return_value = {"status": "registered"}
            self.assertEqual(self.invoke(*args, "--apply", "--expected-version", "2.0")["status"], "registered")
            self.assertEqual(register.call_args.args[2], "wss://lab.local:8120")

    def test_passkey_deletion_requires_the_private_retirement_token_instead_of_the_read_token(self):
        token = self.database.parent / "retire.token"
        token.write_text("fixture-token\n")
        os.environ.update(ONBOARDRR_BAO_URL="https://vault.example.org",
                          ONBOARDRR_BAO_PERIPHERY_RETIRE_TOKEN_FILE="~/retire.token",
                          ONBOARDRR_BAO_TOKEN_FILE="/unavailable")
        args = ("komodo", "unregister", "lab", "--delete-passkey", "--apply")
        with (patch("onboardrr.cli_deploy.komodo_client"),
              patch("onboardrr.cli_deploy.retire_komodo_registration", return_value={"status": "removed"}) as retire):
            token.chmod(0o644)
            self.assertIn("private file", self.invoke(*args, code=1))
            retire.assert_not_called()
            token.chmod(0o600)
            self.assertEqual(self.invoke(*args)["status"], "removed")
            self.assertEqual(retire.call_args.kwargs["bao"].service.host, "vault.example.org")

    def test_controller_side_periphery_render_staging_and_changed_file_retirement(self):
        root = self.database.parent
        source, share = root / "reference", root / "share"
        source.mkdir()
        share.mkdir()
        (source / "docker-compose.komodo.yml").write_text(
            "services:\n  komodo-agent:\n    environment:\n"
            "      - ${HOSTNAME}\n      - ${KOMODO_PERIPHERY_ROOT_DIRECTORY}\n"
            "      - ${KOMODO_PASSKEY}\n      - ${HOST_IP}\n"
        )
        (source / "template.env").write_text("HOSTNAME=old\n{{__HOSTS}}\n{{__DOMAIN}}\n{{_KOMODO_SECRETS}}\n")
        args = ("periphery", "lab", "--ipv4", "192.168.10.8")
        reference = ("--reference-directory", "~/reference")
        with patch("onboardrr.cli_deploy.stage_goku_files") as remote:
            self.invoke(*args, *reference, code=1)
            self.invoke(*args, "--output-directory", "~/out", code=1)
            self.invoke(*args, *reference, "--output-directory", "~/out")
            self.assertEqual(self.runs.list("lab"), [])
            run = self.runs.open("lab")
            for step in ("ssh", "komodo-registration"):
                self.runs.complete_step(run["id"], step)
            self.invoke(*args, *reference, "--goku-compose-root", "~/share")
            remote.assert_not_called()
        target = share / "lab/template.env"
        self.assertEqual(target.read_bytes(), (root / "out/template.env").read_bytes())
        retire = ("retire-goku-files", "lab", "--goku-compose-root", "~/share")
        with (patch("onboardrr.cli_retirement.komodo_client") as client,
              patch("onboardrr.goku_retirement.mount_points", return_value=set()),
              patch("onboardrr.goku_retirement.ensure_stacks_detached") as detach):
            self.assertEqual({row["status"] for row in self.invoke(*retire)["files"]}, {"eligible"})
            client.assert_not_called()
            target.write_text("manual edit")
            result = self.invoke(*retire, *TRUST, "--apply", code=1)
            self.assertEqual({row["status"] for row in result["files"]}, {"eligible", "changed"})
            detach.assert_not_called()
            self.assertEqual(target.read_text(), "manual edit")

    def test_verified_primary_nas_never_mounts_itself_and_secondary_uses_its_export(self):
        primary = self.inventory.add("keeper", "keeper.local", "operator", 22, "nas")
        self.inventory.set_profile("lab", "nas")
        with connect(self.database, write=True) as db:
            write_selection(db, "active", primary, "192.168.10.8")
        with patch("onboardrr.cli_deploy.reconcile", return_value={"status": "ready"}) as reconcile:
            for name in ("keeper", "lab"):
                self.invoke("reconcile", name, *TRUST, "--only", "linux", "--goku-host", "keeper")
                options = reconcile.call_args.kwargs
                self.assertFalse(options["local"])
                self.assertEqual(options["goku_host"].name, "keeper")
                self.assertEqual(options["nfs_source"], None if name == "keeper" else "192.168.10.8:/onboardrr-lab")
                self.assertEqual(options["cifs_source"], None if name == "keeper" else "//192.168.10.8/compose")

    def test_preview_has_no_remote_dependencies_and_rejects_apply_only_retirement_options(self):
        with (patch("onboardrr.cli_retirement.komodo_client") as core,
              patch("onboardrr.cli_retirement.pangolin_client") as pangolin,
              patch("onboardrr.cli_retirement.configured_newt_openbao") as vault):
            for flag in ("--unregister-server", "--include-untracked-monitoring"):
                with self.subTest(flag=flag):
                    self.assertIn("--apply", self.invoke("retire", "lab", flag, code=1))
            self.assertEqual(self.invoke("retire", "lab", "--purge")["actions"], [])
            self.assertEqual(self.invoke("retire-credentials", "lab")["mode"], "preview")
            for client in (core, pangolin, vault):
                client.assert_not_called()
            result = self.invoke("retire-credentials", "lab", "--organization", "org", "--ssh-target", "core", "--apply")
            pangolin.assert_called_once_with("org", ssh_target="core")
            self.assertEqual(result["newt"], "ownership-unrecorded")
            for client in (core, pangolin, vault):
                self.assertEqual(client.return_value.mock_calls, [])

    def test_shell_and_smb_retirement_review_status_blocks_only_apply(self):
        with (patch("onboardrr.cli_retirement.retire_shell", return_value={"status": "review"}) as shell,
              patch("onboardrr.cli_retirement.retire_smb_credentials", return_value={"status": "mounted"}) as smb):
            for name in ("retire-shell", "retire-smb-credentials"):
                self.invoke(name, "lab", *TRUST)
                self.invoke(name, "lab", *TRUST, "--apply", code=1)
            shell.assert_called_with(self.database, self.device, Path("trusted"), Path("operator.pub"), apply=True)
            smb.assert_called_with(self.database, self.device, Path("trusted"), Path("operator.pub"), apply=True,
                                   password=None)

    def test_ssh_retirement_rejects_reuse_of_the_enrolled_key_before_remote_access(self):
        with (patch("onboardrr.ssh.load_public_key") as key, patch("onboardrr.ssh.connect") as ssh):
            error = self.invoke("retire-ssh", "lab", *TRUST, "--fallback-public-key", "~/other.pub", "--apply", code=1)
            self.assertIn("must differ", error)
            self.assertEqual([call.args[0] for call in key.call_args_list],
                             [Path("operator.pub"), self.database.parent / "other.pub"])
            ssh.assert_not_called()

    def test_verification_can_skip_monitoring_without_losing_the_selected_pangolin_target(self):
        args = ("verify", "lab", *TRUST, "--organization", "org", "--ssh-target", "core")
        with (patch("onboardrr.cli_deploy.komodo_client") as core, patch("onboardrr.cli_deploy.pangolin_client") as site,
              patch("onboardrr.cli_deploy.configured_monitoring") as monitor,
              patch("onboardrr.cli_deploy.verify_run", side_effect=[{"status": "incomplete"}, {"status": "ready"}]) as verify):
            self.invoke(*args, "--skip-monitoring", code=1)
            monitor.assert_not_called()
            self.assertIsNone(verify.call_args.kwargs["monitoring"])
            self.invoke(*args, "--apply")
            site.assert_called_with("org", ssh_target="core")
            monitor.assert_called_once_with(core.return_value, self.database)
            self.assertTrue(verify.call_args.kwargs["apply"])
            self.assertIs(verify.call_args.kwargs["monitoring"], monitor.return_value)

    def test_installing_komodo_on_a_nas_prepares_the_agent_before_starting_the_local_baseline(self):
        self.inventory.set_profile("lab", "nas")
        run = self.runs.open("lab")

        def install(*args, prepare_agent, apply):
            if apply:
                prepare_agent()
                return {"status": "running", "periphery_version": "2.0"}
            return {"status": "preview"}

        with (patch("onboardrr.platform_stacks.install_stack", side_effect=install),
              patch("onboardrr.nas.prepare_openbao", return_value={"mode": "apply"}) as prepare,
              patch("onboardrr.baseline.deploy_baseline", return_value={"status": "ready"}) as baseline):
            args = ("install-stack", "komodo", "lab", *TRUST, "--ask-become-pass")
            self.invoke(*args)
            prepare.assert_not_called()
            baseline.assert_not_called()
            result = self.invoke(*args, "--apply")
            self.assertEqual(prepare.call_args.args[2:], (Path("trusted"), Path("operator.pub")))
            self.assertTrue(prepare.call_args.kwargs["require_core"])
            self.assertTrue(self.runs.component_completed(run["id"], "openbao-agent"))
            self.assertEqual(baseline.call_args.kwargs, {"apply": True, "core_version": "2.0"})
            self.assertEqual(result["baseline"]["status"], "ready")
