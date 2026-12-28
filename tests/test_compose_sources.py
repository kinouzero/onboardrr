"""Exercise the host-side Compose command with temporary local sources."""

import io
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from onboardrr.remote import compose_update as worker

KOMODO_PAIR = {
    "komodo-postgres": "ghcr.io/ferretdb/postgres-documentdb:17-0.108.0-ferretdb-2.7.0",
    "komodo-ferretdb": "ghcr.io/ferretdb/ferretdb:2.7.0",
}


class ComposeSourcesTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.home / ".docker/compose"
        self.workspace.mkdir(parents=True)
        self.cache = self.home / ".config/docker/openbao/compose/cache"
        self.settings = self.home / ".config/onboardrr"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.multiple(worker, AGENT_STATE=self.settings, DOCKER_CLI="docker",
                                         COMPOSE_CLI=None, NAS_DOCKER=False))
        self.run = self.enterContext(patch.object(worker.subprocess, "run"))

    @staticmethod
    def write(path, content="KEY=fixture\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o600)
        return path

    def test_platform_topology_orders_private_bootstrap_and_agent_inputs_before_settings(self):
        self.write(self.workspace / "compose.openbao.yml", "services: {}\n")
        bootstrap = self.write(self.home / ".config/docker/openbao/bootstrap/db.env")
        rendered = self.write(self.cache / "openbao.env")
        settings = self.settings / "platform/openbao.env"

        def configure(paths):
            values = json.dumps(json.dumps([str(path) for path in paths]))
            self.write(settings, f"ONBOARDRR_TOPOLOGY=core\nONBOARDRR_COMPOSE_ENV_FILES={values}\n")

        configure([bootstrap, rendered])
        command = worker.dcu_command(["openbao", "--dry-run", "--profile", "db"], self.workspace)
        self.assertEqual(command[1], "--dry-run")
        self.assertEqual(command[command.index("--project-name") + 1], "secrets")
        self.assertEqual(command[command.index("--profile") + 1], "db")
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--env-file"],
                         list(map(str, (bootstrap, rendered, settings))))
        rendered.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            worker.dcu_command(["openbao"], self.workspace)
        configure([self.write(self.home / "outside.env")])
        with self.assertRaisesRegex(ValueError, "topology environment path"):
            worker.dcu_command(["openbao"], self.workspace)
        self.write(settings, "ONBOARDRR_TOPOLOGY=core\n")
        with self.assertRaisesRegex(ValueError, "references"):
            worker.dcu_command(["openbao"], self.workspace)
        self.run.assert_not_called()

    def test_nas_baseline_keeps_host_and_komodo_settings_before_project_overrides(self):
        worker.NAS_DOCKER = True
        self.write(self.workspace / "compose.baseline.yml", "services: {}\n")
        paths = [self.write(self.workspace / ".env")]
        paths.extend(self.write(self.cache / f"{project}.env") for project in ("config", "nas", "komodo", "baseline"))
        paths.append(self.write(self.settings / "platform/baseline.env"))
        with patch.object(worker.platform, "node", return_value="NAS"):
            command = worker.dcu_command(["baseline", "--force-recreate"], self.workspace)
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--env-file"], list(map(str, paths)))
        self.assertEqual(command[-3:], ["up", "--detach", "--force-recreate"])
        with self.assertRaisesRegex(ValueError, "stdin"):
            worker.dcu_command(["--file", "-"], self.workspace)

    def test_local_baseline_without_a_registry_uses_both_agent_layouts_and_private_settings(self):
        manifest = self.write(self.workspace / "compose.baseline.yml", "services: {}\n")
        previous = self.home / ".config/docker/compose-openbao/cache"
        defaults = self.write(previous / "config.env")
        host = self.write(self.cache / "zero.env")
        self.write(previous / "zero.env")
        settings = self.write(self.settings / "platform/baseline.env")
        with patch.object(worker.platform, "node", return_value="ZERO"):
            command = worker.dcu_command(["baseline", "--dry-run"], self.workspace)
        self.assertEqual(command, ["compose", "--dry-run", "--file", str(manifest), "--project-name", "baseline",
                                   "--env-file", str(defaults), "--env-file", str(host), "--env-file", str(settings),
                                   "up", "--detach"])
        settings.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            worker.dcu_command(["baseline"], self.workspace)
        self.assertNotIn(str(settings), worker.dcu_command(["baseline", "--env-file", "other.env"], self.workspace))
        self.write(self.home / "compose.baseline.yml", "services: {}\n")
        self.assertNotIn("--env-file", worker.dcu_command(["baseline"], self.home))
        self.run.assert_not_called()

    def test_nas_local_projects_keep_the_logical_workspace_in_compose_labels(self):
        worker.NAS_DOCKER = True
        physical = self.home / "share/compose"
        physical.parent.mkdir()
        self.workspace.rename(physical)
        self.workspace.symlink_to(physical, target_is_directory=True)
        self.write(self.settings / "platform/baseline.env")
        recovery = self.write(self.settings / "recovery-env/openbao-raft.env")
        self.write(self.cache / "config.env")
        for project in ("baseline", "openbao-raft"):
            with self.subTest(project=project):
                manifest = self.write(self.workspace / f"compose.{project}.yml", "services: {}\n")
                command = worker.dcu_command([project], physical)
                self.assertEqual(command[command.index("--file") + 1], str(manifest))
        self.assertEqual(command[command.index("--project-name"):],
                         ["--project-name", "openbao-raft", "--env-file", str(recovery), "up", "--detach"])
        self.run.assert_not_called()

    def test_local_recovery_needs_no_registry_and_does_not_activate_the_komodo_standby(self):
        manifest = self.write(self.workspace / "compose.komodo-standby.yml", "services: {}\n")
        recovery = self.write(self.settings / "recovery-env/komodo-standby.env")
        self.write(self.settings / "compose-agent-projects.json", "unavailable")
        self.write(self.workspace / ".env")
        with patch.dict(os.environ, {"COMPOSE_PROFILES": "recovery"}):
            for args in ([], ["--profile", "*"], ["--env-file", "another.env"]):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "--profile recovery"):
                    worker.dcu_command(["komodo-standby", *args], self.workspace)
        args = ["komodo-standby", "--profile", "recovery", "--dry-run"]
        command = worker.dcu_command(args, self.workspace)
        self.assertEqual(command, ["compose", "--dry-run", "--file", str(manifest), "--profile", "recovery",
                                   "--project-name", "komodo-standby", "--env-file", str(recovery), "up", "--detach"])
        override = worker.dcu_command([*args, "--env-file", "another.env"], self.workspace)
        self.assertEqual(override[-4:], ["--env-file", "another.env", "up", "--detach"])
        self.run.assert_not_called()

    def test_recovery_environment_is_exclusive_to_the_private_local_manifest(self):
        manifest = self.write(self.workspace / "compose.authentik.yml", "services: {}\n")
        recovery = self.write(self.settings / "recovery-env/authentik.env")
        self.write(self.home / manifest.name, "services: {}\n")
        self.assertNotIn("--env-file", worker.dcu_command(["authentik"], self.home))
        for path in (manifest, recovery):
            with self.subTest(file=path.name):
                path.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "private"):
                    worker.dcu_command(["authentik"], self.workspace)
                path.chmod(0o600)
                copy = path.with_suffix(".original")
                path.rename(copy)
                for link in (path.hardlink_to, path.symlink_to):
                    link(copy)
                    with self.assertRaisesRegex(ValueError, "private"):
                        worker.dcu_command(["authentik"], self.workspace)
                    path.unlink()
                copy.rename(path)
        self.run.assert_not_called()

    def test_nas_named_services_only_include_environments_available_for_that_project(self):
        worker.NAS_DOCKER = True
        defaults = self.write(self.cache / "config.env")
        rendered = self.write(self.cache / "pangolin.env")
        settings = self.write(self.settings / "platform/pangolin.env")
        for project, expected in (("pangolin", [defaults, rendered, settings]), ("media", [defaults])):
            self.write(self.workspace / f"compose.{project}.yml", "services: {}\n")
            with self.subTest(project=project), patch.object(worker.platform, "node", return_value="lab"):
                command = worker.dcu_command([project], self.workspace)
                self.assertEqual([command[i + 1] for i, word in enumerate(command) if word == "--env-file"],
                                 list(map(str, expected)))
        self.run.assert_not_called()

    def test_nas_falls_back_to_container_station_cli_and_discards_remote_context(self):
        station = self.home / "container-station"
        docker = self.write(station / "bin/docker")
        compose = self.write(station / "bin/docker-compose")
        for path in (docker, compose):
            path.chmod(0o700)
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=str(station)),
            subprocess.CompletedProcess([], 1, stderr="sensitive"),
            subprocess.CompletedProcess([], 0, stdout="2.32"),
            subprocess.TimeoutExpired("docker", 15),
        ]
        inherited = {"DOCKER_HOST": "tcp://remote", "DOCKER_CONTEXT": "external", "COMPOSE_FILE": "other.yml"}
        with patch.dict(os.environ, inherited, clear=True):
            worker.configure_nas_launcher()
            with self.assertRaisesRegex(ValueError, "could not complete discovery"):
                worker.docker(["ps"], "discovery")
        _, plugin, standalone, listing = self.run.call_args_list
        self.assertEqual(plugin.args[0][:2], [str(docker), "compose"])
        self.assertEqual(standalone.args[0], [str(compose), "version", "--short"])
        self.assertEqual(listing.args[0], [str(docker), "ps"])
        env = standalone.kwargs["env"]
        self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")
        self.assertEqual(env["COMPOSE_REMOVE_ORPHANS"], "false")
        self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertNotIn("COMPOSE_FILE", env)

    def test_source_environment_repairs_only_missing_inputs_and_rejects_untrusted_layouts(self):
        manifest = self.write(self.workspace / "compose.lab.yml", "services: {}\n")
        original = self.workspace / "original.env"
        replacement = self.write(self.workspace / "moved.env")
        extra = self.write(self.workspace / "extra.env")
        layout = self.settings / "compose-sources.json"
        rule = {"replace_env": {str(original): [str(replacement)]}, "append_env": {str(manifest): [str(extra)]}}
        self.write(layout, json.dumps(rule))
        row = ["id", "example:1", "web", str(self.workspace), str(manifest), f"{original},{extra}"]

        def inputs():
            key, = worker.group_sources("lab", [row], *worker.source_environment())
            return key[-1]

        self.assertEqual(inputs(), (str(replacement), str(extra)))
        self.write(original)
        self.assertEqual(inputs(), (str(original), str(extra)))
        layout.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            worker.source_environment()
        for invalid in ({"other": {}}, {"append_env": {"relative.yml": [str(extra)]}}):
            self.write(layout, json.dumps(invalid))
            with self.assertRaises(ValueError):
                worker.source_environment()

    def test_failed_pull_preserves_the_previous_pin_until_a_successful_retry(self):
        path = self.workspace / ".onboardrr-lab.images.yml"
        images = {"web": "example:1"}
        previous = json.dumps({"x-onboardrr-project": "lab", "x-onboardrr-base-images": images,
                               "services": {"web": {"image": "example:2"}}})
        self.write(path, previous)

        def apply():
            source = self.workspace, path, ["compose"], images, {"web": "example:2"}
            return worker.update_source("lab", source, {"web": "3"}, targeted=True, files_only=False)

        ok = subprocess.CompletedProcess([], 0, stdout="")
        self.run.side_effect = [ok, subprocess.CompletedProcess([], 1, stderr="sensitive"), ok, ok, ok]
        with self.assertRaisesRegex(ValueError, r"image pull \(exit 1\)\.$"):
            apply()
        self.assertEqual(path.read_text(), previous)
        self.assertEqual(apply(), ({"web": "example:3"}, str(path)))
        self.assertEqual(worker.read_pins(path, "lab"), {"web": ("example:1", "example:3")})
        self.assertEqual(self.run.call_args.args[0][-3:], ["--no-deps", "--", "web"])

    def test_foreign_override_or_repository_is_never_used_as_a_version_pin(self):
        path = self.workspace / ".onboardrr-lab.images.yml"
        for project, settings in (("other", {"image": "example:2"}), ("lab", {"image": "foreign:2"}),
                                  ("lab", {"image": "example:2", "command": "custom"})):
            self.write(path, json.dumps({"x-onboardrr-project": project, "x-onboardrr-base-images": {"web": "example:1"},
                                         "services": {"web": settings}}))
            with self.assertRaisesRegex(ValueError, "not an Onboardrr version file"):
                worker.read_pins(path, "lab")
        path.unlink()
        path.symlink_to(self.write(self.home / "outside"))
        with self.assertRaisesRegex(ValueError, "symlink"):
            worker.read_pins(path, "lab")

    def test_host_script_lists_only_valid_projects_and_sanitizes_invalid_docker_metadata(self):
        def request(data):
            with patch("sys.stdin", io.StringIO(json.dumps(data))), patch("sys.stdout", new_callable=io.StringIO) as out:
                runpy.run_path(worker.__file__, run_name="__main__")
            return json.loads(out.getvalue())

        self.run.side_effect = [subprocess.CompletedProcess([], 0, stdout=value)
                                for value in ("web\napi\nweb\n../foreign\n", "container-id", "sensitive metadata")]
        self.assertEqual(request({"list": True}), {"projects": ["api", "web"]})
        result = request({"project": "web"})
        self.assertIn("Invalid Docker project metadata", result["error"])
        self.assertNotIn("sensitive", result["error"])
        self.run.side_effect = [subprocess.CompletedProcess([], 0, stdout="")]
        self.assertIn("Container Station", request({"list": True, "nas": True})["error"])
        self.assertEqual(self.run.call_args.args[0][0], "/sbin/getcfg")

    def test_incomplete_or_malformed_docker_inventory_cannot_be_used_as_source_labels(self):
        incomplete = ["id", "example:1", "web", str(self.workspace), ["secret-source"], None]
        for rows in ([], [None], [incomplete], [incomplete[:3]], [incomplete + ["other"]]):
            self.run.side_effect = [
                subprocess.CompletedProcess([], 0, stdout="id"),
                subprocess.CompletedProcess([], 0, stdout="\n".join(map(json.dumps, rows))),
            ]
            with self.subTest(rows=rows):
                with self.assertRaisesRegex(ValueError, "Compose") as caught:
                    worker.update({"project": "lab"})
                self.assertNotIn("secret-source", str(caught.exception))

    def test_inventory_requires_the_exact_discovered_ids_in_any_order(self):
        def inspect(found, returned):
            rows = [[name, "example:1", "web", str(self.workspace), "compose.yml", None] for name in returned]
            self.run.side_effect = [
                subprocess.CompletedProcess([], 0, stdout="\n".join(found)),
                subprocess.CompletedProcess([], 0, stdout="\n".join(map(json.dumps, rows))),
            ]
            return worker.inspect_compose_containers("lab", running_only=True)

        self.assertCountEqual([row[0] for row in inspect("ab", "ba")], ["a", "b"])
        for found, returned in (("ab", "ac"), ("ab", "aa"), ("aa", "aa")):
            with self.subTest(found=found, returned=returned), self.assertRaisesRegex(ValueError, "changed"):
                inspect(found, returned)

    def test_installed_dcu_entrypoint_resolves_workspace_and_uses_local_docker(self):
        launcher = self.home / "onboardrr-dcu"
        launcher.symlink_to(worker.__file__)

        def launch(*args):
            with patch("sys.argv", [str(launcher), *args]), self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(launcher), run_name="__main__")
            return stopped.exception.code

        with patch.object(Path, "cwd", return_value=self.workspace):
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(launch("--workspace", "lab"), 0)
            self.assertEqual(output.getvalue().strip(), str(self.workspace))
            with patch("sys.stderr", new_callable=io.StringIO) as error:
                self.assertEqual(launch("--workspace", "../other"), 1)
            self.assertIn("Invalid host name", error.getvalue())
            with (patch.object(os, "execvpe", side_effect=OSError("sensitive path")),
                  patch("sys.stderr", new_callable=io.StringIO) as error):
                self.assertEqual(launch("-p", "lab"), 1)
            self.assertIn("Could not resolve or start", error.getvalue())
            self.assertNotIn("sensitive", error.getvalue())

            station = self.home / "station"
            docker = self.write(station / "bin/docker")
            docker.chmod(0o700)
            self.run.side_effect = [subprocess.CompletedProcess([], 0, stdout=str(station)),
                                    subprocess.CompletedProcess([], 0, stdout="2.32")]
            with patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute:
                self.assertEqual(launch("--nas", "-p", "lab", "web"), 0)
            binary, command, env = execute.call_args.args
            self.assertEqual(binary, str(docker))
            self.assertEqual(command[1:], ["compose", "--project-name", "lab", "up", "--detach", "web"])
            self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")

    def test_script_file_listing_never_loads_docker_and_works_without_a_nas_launcher(self):
        self.write(self.workspace / "compose.lab.yml")
        request = {"action": "list-files", "host": "lab", "nas": True}
        with (patch("sys.stdin", io.StringIO(json.dumps(request))), patch("sys.stdout", new_callable=io.StringIO) as out,
              self.assertRaises(SystemExit) as stopped):
            runpy.run_path(worker.__file__, run_name="__main__")
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(json.loads(out.getvalue())["files"], ["compose.lab.yml"])
        self.run.assert_not_called()

    def test_unavailable_container_station_never_uses_an_unrelated_docker_binary(self):
        station = self.home / "station"
        response = subprocess.CompletedProcess([], 0, stdout=str(station))
        self.run.return_value = response
        with self.assertRaisesRegex(ValueError, "Docker CLI is unavailable"):
            worker.configure_nas_launcher()
        self.write(station / "bin/docker").chmod(0o700)
        self.run.side_effect = [response, subprocess.CompletedProcess([], 1, stderr="sensitive")]
        with self.assertRaisesRegex(ValueError, "Compose version"):
            worker.configure_nas_launcher()
        self.assertIsNone(worker.COMPOSE_CLI)

    def test_dcu_locates_default_env_relative_to_either_supplied_project_source(self):
        worker.NAS_DOCKER = True
        rendered = self.write(self.cache / "web.env")
        source = self.write(self.workspace / "sub/compose.yml")
        settings = self.write(source.parent / ".env")
        for option in (["--file", "sub/compose.yml"], ["--project-directory", "sub"]):
            with self.subTest(option=option):
                command = worker.dcu_command(["--project-name", "web", *option], self.workspace)
                self.assertEqual(command[-6:], ["--env-file", str(settings), "--env-file", str(rendered),
                                                 "up", "--detach"])
        with self.assertRaisesRegex(ValueError, "Invalid Compose project"):
            worker.dcu_command(["-p", "../web"], self.workspace)
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout='{"name":"bad project"}')
        with self.assertRaisesRegex(ValueError, "Specify the Compose project"):
            worker.dcu_command([], self.workspace)

    def test_untrusted_or_unusable_agent_manifest_blocks_dcu_before_invocation(self):
        manifest = self.write(self.settings / "compose-agent-projects.json")
        lstat = Path.lstat

        def metadata(path):
            if path != manifest:
                return lstat(path)
            return SimpleNamespace(st_uid=0, st_mode=lstat(path).st_mode)

        with patch.object(Path, "lstat", metadata):
            manifest.chmod(0o666)
            with self.assertRaisesRegex(ValueError, "ownership or permissions"):
                worker.dcu_command(["-p", "lab"], self.workspace)
            manifest.chmod(0o600)
            for value in ("not json", '["../lab"]', '{"cache":[], "uid":12}',
                          '{"cache":"relative/cache","uid":12}', '{"cache":"/tmp/other","uid":12}'):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "OpenBao Compose"):
                    manifest.write_text(value)
                    worker.dcu_command(["-p", "lab"], self.workspace)
        self.run.assert_not_called()

    def test_project_refresh_rejects_bad_requests_before_starting_any_container(self):
        for request, reason in (({"project": "../other"}, "project name"),
                                ({"project": "lab", "files_only": True}, "require WUD")):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, reason):
                worker.update(request)
        row = ["id", "example:1", "-invalid", str(self.workspace), "compose.yml", None]
        with (patch.object(worker, "inspect_compose_containers", return_value=[row]),
              self.assertRaisesRegex(ValueError, "service label")):
            worker.update({"project": "lab"})
        self.run.assert_not_called()

    def test_only_the_agent_environment_is_loaded_for_the_named_openbao_project(self):
        self.write(self.workspace / "compose.openbao.yml", "services: {}\n")
        environment = self.write(self.home / ".config/docker/openbao/compose.env")
        worker.NAS_DOCKER = True
        self.write(self.cache / "config.env")
        command = worker.dcu_command(["openbao"], self.workspace)
        self.assertEqual(command[command.index("--project-name"):],
                         ["--project-name", "secrets", "--env-file", str(environment), "up", "--detach"])
        environment.unlink()
        fallback = self.write(self.home / ".config/docker/compose-openbao/agent-compose.env")
        self.assertEqual(worker.dcu_command(["openbao"], self.workspace)[-4:],
                         ["--env-file", str(fallback), "up", "--detach"])
        self.run.assert_not_called()

    def test_project_refresh_refuses_split_or_ambiguous_sources(self):
        files = [self.write(self.workspace / f"compose.{name}.yml", "services: {}\n") for name in ("web", "worker")]
        rows = [[str(i), "example:1", "web", str(self.workspace), str(file), None] for i, file in enumerate(files)]
        with patch.object(worker, "inspect_compose_containers", return_value=rows):
            with self.assertRaisesRegex(ValueError, "multiple Compose sources"):
                worker.update({"project": "lab"})
            self.run.assert_not_called()
            self.run.return_value = subprocess.CompletedProcess([], 0, stdout='{"services":{"web":{"image":"example:1"}}}')
            with self.assertRaisesRegex(ValueError, "Replicas"):
                worker.update({"project": "lab", "wud": True})
        self.assertEqual(self.run.call_count, 1)
        self.assertIn("config", self.run.call_args.args[0])

    def test_project_refresh_refuses_duplicate_or_inconsistent_managed_overrides(self):
        source = self.write(self.workspace / "compose.lab.yml")
        first = self.workspace / ".onboardrr-lab.images.yml"
        second = self.workspace / ".onboardrr-lab-123456abcdef.images.yml"

        def row(name, *overrides):
            files = ",".join(map(str, (source, *overrides)))
            return [name, "example:1", name, str(self.workspace), files, None]

        for rows, reason in (([row("web", first, second)], "multiple"),
                             ([row("web", first), row("worker", second)], "disagree")):
            with (self.subTest(rows=rows), patch.object(worker, "inspect_compose_containers", return_value=rows),
                  self.assertRaisesRegex(ValueError, reason)):
                worker.update({"project": "lab"})
        self.run.assert_not_called()

    def test_wud_update_rejects_shared_pins_and_preserves_unchanged_sources(self):
        sources = [self.write(self.workspace / f"compose.{name}.yml") for name in ("web", "worker")]
        shared = self.workspace / ".onboardrr-lab.images.yml"
        rows = [[name, "example:1", name, str(self.workspace), f"{source},{shared}", None]
                for name, source in zip(("web", "worker"), sources)]
        model = {"services": {name: {"image": "example:1"} for name in ("web", "worker")}}
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(model))
        request = {"project": "lab", "wud": True, "files_only": True}
        with patch.object(worker, "inspect_compose_containers", return_value=rows):
            preview = worker.update(request)
            apply = {**request, "apply": True, "expected": preview, "versions": {"web": "2"}}
            with self.assertRaisesRegex(ValueError, "separate image overrides"):
                worker.update(apply)
            self.assertFalse(shared.exists())
            rows[1][4] = str(sources[1])
            apply["expected"] = worker.update(request)
            result = worker.update(apply)
            self.assertEqual(result["overrides"], [str(shared)])
            self.assertEqual(worker.read_pins(shared, "lab"), {"web": ("example:1", "example:2")})
            apply["expected"] = worker.update(request)
            with patch.object(worker, "publish") as publish:
                self.assertEqual(worker.update(apply), result)
            publish.assert_not_called()
        self.assertEqual(list(self.workspace.glob(".onboardrr-*.images.yml")), [shared])
        self.assertTrue(all("config" in call.args[0] for call in self.run.call_args_list))

    def test_deployment_requires_one_unambiguous_source_for_every_changed_service(self):
        first, second = [self.write(self.workspace / f"compose.{name}.yml") for name in ("web", "worker")]
        originals = {first.name: (first,), second.name: (second,)}
        deployment = {"images": {first.name: {"web": "example:2"}, second.name: {"web": "example:3"}},
                      "updated": {first.name: ["web"], second.name: ["web"]}, "wud_tags": []}

        def row(name, files):
            return [name, "example:1", "web", str(self.workspace), files, None, "lab"]

        both = f"{first},{second}"
        scenarios = [([row("one", both)], "example:3", "disagree"),
                     ([row("one", str(first)), row("two", str(second))], "example:2", "different Compose files"),
                     ([row("one", f"{both},{self.workspace}/.onboardrr-lab.images.yml"),
                       row("two", f"{both},{self.workspace}/.onboardrr-lab-123456abcdef.images.yml")],
                      "example:2", "override")]
        for rows, desired, reason in scenarios:
            deployment["images"][second.name]["web"] = desired
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                worker.deployment_plan(originals, deployment, rows=rows)
        self.run.assert_not_called()

    def recovery_update(self, project="openbao-raft"):
        manifest = self.write(self.workspace / f"compose.{project}.yml", "services: {}\n")
        environment = self.write(self.settings / f"recovery-env/{project}.env")
        stack = project if project.startswith("fly-") else f"fly-{project}"
        old = f"/share/docker/komodo/data/fly/stacks/{stack}"
        row = ["id", "example:1", "active", old, f"{old}/compose.yaml", f"{old}/.env", project]
        deployment = {"images": {manifest.name: {"active": "example:2", "parked": "example:1"}},
                      "updated": {manifest.name: ["active"]}, "wud_tags": []}
        return manifest, environment, row, deployment

    @patch.object(worker.platform, "node", return_value="Fly")
    def test_wud_updates_only_running_recovery_services_with_the_local_source(self, _node):
        self.write(self.settings / "compose-agent-projects.json", "unavailable")
        for project in ("openbao-raft", "fly-authentik"):
            manifest, environment, row, deployment = self.recovery_update(project)
            if project == "fly-authentik":
                row[5] = None
            original = row.copy()
            local = [*row[:3], str(self.workspace), str(manifest), str(environment), project]
            config = {"services": {"active": {"image": "example:1"}, "parked": {"image": "example:1"}}}
            updated = {"services": {"active": {"image": "example:2"}}}
            with self.subTest(project=project), patch.object(worker, "docker") as docker:
                docker.return_value = json.dumps(config)
                plan = worker.deployment_plan({manifest.name: (manifest,)}, deployment, rows=[row])
                self.assertEqual(row, original)
                self.assertEqual(plan, worker.deployment_plan({manifest.name: (manifest,)}, deployment, rows=[local]))
                (_, _, command, targets), = plan
                self.assertEqual(command, ["compose", "--project-name", project, "--project-directory",
                                           str(self.workspace), "--env-file", str(environment), "--file", str(manifest)])
                self.assertEqual(targets, {"active": "example:2"})
                docker.return_value = json.dumps(updated)
                with patch.object(worker, "inspect_compose_containers", return_value=[row[:-1]]) as inspect:
                    result, = worker.deploy_selected(plan)
                self.assertEqual(result["status"], "deployed")
                inspect.assert_called_once_with(project, running_only=True)
                self.assertEqual(docker.call_args.args[0][-3:], ["--no-deps", "--", "active"])
                self.assertTrue(all("--profile" not in call.args[0] for call in docker.call_args_list))

    @patch.object(worker.platform, "node", return_value="fly")
    def test_wud_rejects_mismatched_labels_or_unsafe_adopted_sources(self, _node):
        manifest, environment, row, deployment = self.recovery_update("authentik")
        originals = {manifest.name: (manifest,)}
        for i, value in ((2, "wrong"), (3, "/tmp"), (4, row[4].replace("fly/", "other/")),
                         (4, row[4] + ",override.yml"), (5, "/other/.env"), (6, "unrelated")):
            changed = row.copy()
            changed[i] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unexpected|No running"):
                worker.deployment_plan(originals, deployment, rows=[changed])
        for path in (manifest, environment):
            path.chmod(0o644)
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, "private"):
                worker.deployment_plan(originals, deployment, rows=[row])
            path.chmod(0o600)
        environment.unlink()
        with self.assertRaisesRegex(ValueError, "No running"):
            worker.deployment_plan(originals, deployment, rows=[row])
        self.run.assert_not_called()

    @patch.object(worker.platform, "node", return_value="fly")
    def test_wud_does_not_activate_a_recovery_role_if_a_service_stopped_or_has_a_profile(self, _node):
        manifest, _, row, deployment = self.recovery_update("komodo-standby")
        with self.assertRaisesRegex(ValueError, "explicit recovery"):
            worker.deployment_plan({manifest.name: (manifest,)}, deployment, rows=[row])
        manifest, _, row, deployment = self.recovery_update()
        originals = {manifest.name: (manifest,)}
        saved = {"operation": {"project": row[-1], "targets": {"active": "example:2"}}}
        with self.assertRaisesRegex(ValueError, "stopped"):
            worker.deployment_plan(originals, deployment, rows=[], saved=saved)
        self.run.assert_not_called()
        config = {"services": {"active": {"image": "example:2", "profiles": ["recovery"]}}}
        with patch.object(worker, "docker") as docker:
            docker.return_value = json.dumps(config)
            with self.assertRaisesRegex(ValueError, "profiles"):
                worker.deployment_plan(originals, deployment, rows=[row])
            del config["services"]["active"]["profiles"]
            docker.return_value = json.dumps(config)
            plan = worker.deployment_plan(originals, deployment, rows=[row])
            with patch.object(worker, "inspect_compose_containers", return_value=[]):
                result, = worker.deploy_selected(plan)
            self.assertIn("stopped", result["error"])
            self.assertFalse(any("up" in call.args[0] for call in docker.call_args_list))

    def test_deployment_keeps_the_matching_override_and_ignores_unrelated_docker_sources(self):
        source = self.write(self.workspace / "compose.lab.yml")
        override = self.write(self.workspace / ".onboardrr-lab.images.yml")
        other = self.write(self.workspace / "compose.other.yml")
        deployment = {"images": {source.name: {"web": "example:2"}}, "updated": {},
                      "wud_tags": [["web-id", "1", "2"]]}
        row = ["web-id", "example:1", "web", str(self.workspace), f"{source},{override}", None, "lab"]
        rows = [["ignored", "example:1", "web", str(self.workspace), str(source), None, "../lab"],
                ["worker", "other:1", "worker", str(self.workspace), str(other), None, "lab"]]

        def plan():
            return worker.deployment_plan({source.name: (source,)}, deployment, rows=rows)

        self.assertEqual(plan(), [])
        rows.append(row)
        (_, _, command, targets), = plan()
        self.assertEqual(command[-4:], ["--file", str(source), "--file", str(override)])
        self.assertEqual(targets, {"web": "example:2"})
        for image in ("example", "example:1@sha256:" + "f" * 64, "example:2"):
            row[1] = image
            with self.subTest(image=image):
                self.assertEqual(plan(), [])
        self.run.assert_not_called()

    def test_deployment_losing_all_selected_source_aliases_stops_before_docker(self):
        source = self.write(self.workspace / "compose.lab.yml")
        alias = self.workspace / "current.yml"
        alias.symlink_to(source)
        deployment = {"images": {source.name: {"web": "example:2"}}, "updated": {source.name: ["web"]},
                      "wud_tags": []}
        row = ["web-id", "example:1", "web", str(self.workspace), str(alias), None, "lab"]
        plan = worker.deployment_plan({source.name: (source,)}, deployment, rows=[row])
        alias.unlink()
        alias.symlink_to(self.write(self.workspace / "other.yml"))
        result, = worker.deploy_selected(plan, expected_files={source: "a" * 64})
        self.assertEqual(result["status"], "failed")
        self.assertIn("no longer matches", result["error"])
        self.run.assert_not_called()

    def test_whole_project_update_cannot_skip_a_komodo_database_migration(self):
        source = self.write(self.workspace / "compose.komodo.yml")
        current = KOMODO_PAIR
        rows = [[name, image, name, str(self.workspace), str(source), None] for name, image in current.items()]
        desired = {name: {"image": image.replace("2.7.0", "2.8.0")} for name, image in current.items()}
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({"services": desired}))
        with patch.object(worker, "inspect_compose_containers", return_value=rows):
            preview = worker.update({"project": "komodo"})
            with self.assertRaisesRegex(ValueError, "ordered database"):
                worker.update({"project": "komodo", "apply": True, "expected": preview})
            with self.assertRaisesRegex(ValueError, "no configured registry image"):
                worker.update({"project": "komodo", "apply": True, "expected": preview, "versions": {"other": "2"}})
        self.assertTrue(all("config" in call.args[0] for call in self.run.call_args_list))
        self.assertFalse(worker.komodo_database_checkpoint(self.workspace).exists())

    def test_project_shortcut_cannot_restart_komodo_during_database_recovery_even_when_images_match(self):
        source = self.write(self.workspace / "compose.komodo.yml")
        pair = KOMODO_PAIR
        checkpoint = self.write(worker.komodo_database_checkpoint(self.workspace), json.dumps(pair))
        services = {**pair, "komodo": "core:1"}
        rows = [[name, image, name, str(self.workspace), str(source), None] for name, image in services.items()]
        model = {name: {"image": image} for name, image in services.items()}
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps({"services": model}))
        with patch.object(worker, "inspect_compose_containers", return_value=rows):
            preview = worker.update({"project": "komodo"})
            with self.assertRaisesRegex(ValueError, "compose.komodo.yml"):
                worker.update({"project": "komodo", "apply": True, "expected": preview})
            with self.assertRaisesRegex(ValueError, "compose.komodo.yml"):
                worker.update({"project": "komodo", "apply": True, "expected": preview,
                               "wud": True, "versions": {"komodo": "2"}})
            self.assertTrue(all("config" in call.args[0] for call in self.run.call_args_list))
            self.assertEqual(json.loads(checkpoint.read_text()), pair)
            checkpoint.unlink()
            result = worker.update({"project": "komodo", "apply": True, "expected": preview})
        self.assertEqual(result["status"], "updated")
        self.assertIn("up", self.run.call_args.args[0])

    def test_database_checkpoint_cannot_migrate_an_unrecognized_or_incomplete_running_pair(self):
        source = self.write(self.workspace / "compose.komodo.yml")
        pair = KOMODO_PAIR
        checkpoint = self.write(worker.komodo_database_checkpoint(self.workspace), json.dumps(pair))
        deployment = {"images": {source.name: pair}, "updated": {}, "wud_tags": []}
        for current in ({"komodo-postgres": "postgres:16", "komodo-ferretdb": "other:1"},
                        {"komodo-postgres": pair["komodo-postgres"]}):
            rows = [[name, image, name, str(self.workspace), str(source), None, "komodo"]
                    for name, image in current.items()]
            with (self.subTest(current=current), patch.object(worker, "inspect_compose_containers", return_value=[]),
                  self.assertRaisesRegex(ValueError, "both database services")):
                worker.deployment_plan({source.name: (source,)}, deployment, rows=rows)
            self.assertEqual(json.loads(checkpoint.read_text()), pair)
        self.run.assert_not_called()

    def test_service_name_alone_never_runs_documentdb_migrations_on_plain_postgres(self):
        source = self.write(self.workspace / "compose.komodo.yml")
        targets = {"komodo-postgres": "postgres:17.2"}
        deployment = {"images": {source.name: targets}, "updated": {source.name: list(targets)}, "wud_tags": []}
        row = ["id", "postgres:17.1", "komodo-postgres", str(self.workspace), str(source), None, "komodo"]
        plan = worker.deployment_plan({source.name: (source,)}, deployment, rows=[row])
        with (patch.object(worker, "configured_images", return_value=targets),
              patch.object(worker, "docker") as docker):
            result, = worker.deploy_selected(plan)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual([call.args[1] for call in docker.call_args_list],
                         ["image pull", "Compose deployment and health verification"])
        self.assertFalse(worker.komodo_database_checkpoint(self.workspace).exists())

    def test_komodo_upgrade_rejects_unpinned_clients_and_conflicting_checkpoints(self):
        pair = KOMODO_PAIR
        with self.assertRaisesRegex(ValueError, "pinned release"):
            worker.validate_komodo_database_update({**pair, "komodo-ferretdb": "ferretdb:latest"}, pair)
        checkpoint = self.write(worker.komodo_database_checkpoint(self.workspace), json.dumps(pair))
        different = {name: image.replace("2.7.0", "2.8.0") for name, image in pair.items()}
        with self.assertRaisesRegex(ValueError, "different Komodo database"):
            worker.deploy_komodo_database(["compose"], self.workspace, different)
        self.assertEqual(json.loads(checkpoint.read_text()), pair)
        self.run.assert_not_called()

    def test_komodo_agent_without_matching_installed_sources_uses_local_environment(self):
        worker.NAS_DOCKER = True
        path = self.write(self.workspace / "compose.komodo.yml")
        files = [self.write(self.cache / f"{project}.env") for project in ("config", "periphery", "komodo")]
        row = ["id", "example:1", "komodo-agent", str(self.workspace), str(path), None]
        with patch.object(worker, "inspect_compose_containers", return_value=[]):
            command = worker.dcu_command(["komodo"], self.workspace)
        self.assertEqual([command[i + 1] for i, word in enumerate(command) if word == "--env-file"], list(map(str, files)))
        other = self.write(self.workspace / "other.env")
        rows = [row, ["other", *row[1:-1], str(other)]]
        with patch.object(worker, "inspect_compose_containers", return_value=rows), self.assertRaisesRegex(
            ValueError, "conflicting Compose sources"
        ):
            worker.dcu_command(["komodo"], self.workspace)
        self.run.assert_not_called()

    def test_invalid_tags_digests_and_komodo_database_pins_cannot_be_applied_as_simple_overrides(self):
        for image, tag in (("app@sha256:" + "f" * 64, "2"), ("app:1", "invalid value")):
            with self.subTest(image=image), self.assertRaises(ValueError):
                worker.tag_reference(image, tag)
        path = self.workspace / ".onboardrr-komodo.images.yml"
        command = ["compose", "--project-name", "komodo"]
        source = self.workspace, path, command, {"komodo-ferretdb": "ghcr.io/ferretdb/ferretdb:2.7.0"}, {}
        with self.assertRaisesRegex(ValueError, "ordered database updates"):
            worker.update_source("komodo", source, {"komodo-ferretdb": "2.8.0"}, targeted=True, files_only=True)
        self.assertFalse(path.exists())
        self.run.assert_not_called()
