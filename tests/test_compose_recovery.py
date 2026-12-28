"""Simulate interrupted local WUD updates through the controller and host script."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from onboardrr.remote import compose_update as remote
from onboardrr.stack_update import manage_compose_files

KOMODO_PAIR = {
    "komodo-postgres": "ghcr.io/ferretdb/postgres-documentdb:17-0.108.0-ferretdb-2.7.0",
    "komodo-ferretdb": "ghcr.io/ferretdb/ferretdb:2.7.0",
}


class ComposeRecoveryTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = home / ".docker/compose"
        self.workspace.mkdir(parents=True)
        self.journal = self.workspace / remote.UPDATE_JOURNAL
        self.files = {}
        self.running = {}
        self.stopped = {}
        self.wud = Mock()
        observations = []
        for project in ("alpha", "beta", "gamma"):
            path = self.workspace / f"compose.{project}.yml"
            path.write_text(f"services:\n  web:\n    image: ghcr.io/lab/{project}:1  # preserve\n"
                            "    environment:\n      KEY: sensitive-value\n")
            self.files[project] = path
            self.running[project] = f"ghcr.io/lab/{project}:1"
            observations.append({
                "id": project, "updateAvailable": True, "result": {"tag": "2"},
                "image": {"name": f"lab/{project}", "registry": {"url": "https://ghcr.io"},
                          "tag": {"value": "1"}, "os": "linux", "architecture": "amd64"},
            })
        self.wud.request.return_value = observations
        self.deployed = []
        self.failure = None
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.object(remote.platform, "machine", return_value="x86_64"))
        self.enterContext(patch.object(remote, "AGENT_STATE", home))
        self.enterContext(patch.object(remote, "inspect_compose_containers", side_effect=self.inspect))
        self.enterContext(patch.object(remote, "docker", side_effect=self.docker))
        self.enterContext(patch("onboardrr.stack_update.device_lock"))
        self.enterContext(patch("onboardrr.ssh.load_public_key"))
        self.enterContext(patch("onboardrr.ssh.agent_identity"))
        self.enterContext(patch("onboardrr.ssh.connect"))
        self.enterContext(patch("onboardrr.ssh.script", side_effect=self.send))
        self.configure = self.enterContext(patch("onboardrr.stack_update.configured_wud", return_value=(self.wud, {})))

    def inspect(self, project=None, *, running_only):
        images = self.running if running_only else {**self.stopped, **self.running}
        return [[name + "-id", image, "web", str(self.workspace), str(self.files[name]), None,
                 *([name] if project is None else [])] for name, image in images.items() if project in (None, name)]

    def docker(self, command, stage, **options):
        name = command[command.index("--project-name") + 1]
        model = yaml.safe_load(self.files[name].read_text())
        if stage == "Compose validation":
            return json.dumps(model)
        if stage == "image pull":
            return ""
        self.assertEqual(stage, "Compose deployment and health verification")
        self.deployed.append(name)
        if self.failure == name:
            self.stopped[name] = self.running.pop(name)
            raise ValueError("Simulated interruption.")
        self.running[name] = model["services"]["web"]["image"]
        return ""

    def send(self, client, script, payload, **kwargs):
        self.assertEqual(script, "compose_update.py")
        return json.dumps(remote.compose_files(json.loads(payload)))

    def run_update(self, *, deploy=True, apply=True, files=None):
        host = {"name": "lab", "profile": "raspberry-pi"}
        return manage_compose_files(None, host, None, None, files=files or [file.name for file in self.files.values()],
                                    apply=apply, deploy=deploy)

    def test_partial_file_replacement_recovers_without_wud_and_preserves_comments_and_secrets(self):
        real_replace = os.replace

        def interrupt(source, destination):
            if destination == self.files["beta"]:
                raise OSError("Simulated write failure.")
            real_replace(source, destination)

        original = self.files["alpha"].read_bytes()
        with (patch.object(remote.os, "replace", side_effect=interrupt),
              self.assertRaisesRegex(ValueError, "reapply the same files")):
            self.run_update(deploy=False)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("sensitive-value", self.journal.read_text())
        state = json.loads(self.journal.read_text())
        self.assertEqual(state["files"]["compose.alpha.yml"], {
            "old": hashlib.sha256(original).hexdigest(),
            "desired": hashlib.sha256(self.files["alpha"].read_bytes()).hexdigest(),
        })
        unchanged = self.journal.read_bytes()
        preview = self.run_update(apply=False, deploy=False)
        self.assertEqual(preview["status"], "preview")
        self.assertNotIn("sensitive-value", json.dumps(preview))
        self.assertEqual(set(preview["recovery"]["remaining_edits"]), {"compose.beta.yml", "compose.gamma.yml"})
        self.assertEqual(self.journal.read_bytes(), unchanged)
        with self.assertRaisesRegex(ValueError, "original deployment option"):
            self.run_update()
        with self.assertRaisesRegex(ValueError, "original file selection"):
            self.run_update(deploy=False, files=["compose.alpha.yml"])
        result = self.run_update(deploy=False)
        self.assertEqual(result["status"], "files-updated")
        self.assertEqual(result["files"], ["compose.beta.yml", "compose.gamma.yml"])
        self.assertFalse(self.journal.exists())
        self.configure.assert_called_once()
        self.assertEqual(self.deployed, [])
        for name, path in self.files.items():
            self.assertIn(f"image: ghcr.io/lab/{name}:2  # preserve\n", path.read_text())
            self.assertIn("KEY: sensitive-value", path.read_text())

    def test_retries_only_the_stopped_and_unstarted_projects_after_an_interruption(self):
        self.failure = "beta"
        self.assertEqual(self.run_update()["status"], "deployment-incomplete")
        state = json.loads(self.journal.read_text())
        self.assertNotIn("sensitive-value", json.dumps(state))
        self.assertEqual(state["last_completed_project"], "alpha")
        details = {entry["project"]: entry for entry in state["projects"].values()}
        self.assertEqual(details["alpha"]["before"], {"web": ["ghcr.io/lab/alpha:1"]})
        self.assertEqual(details["alpha"]["observed"], {"web": ["ghcr.io/lab/alpha:2"]})
        self.assertEqual(details["beta"]["observed"], {"web": []})
        self.assertEqual(self.deployed, ["alpha", "beta"])
        listing = remote.compose_files({"action": "list-files", "host": "lab"})
        self.assertEqual(listing["pending_files"], [path.name for path in self.files.values()])
        self.assertTrue(listing["pending_deploy"])
        preview = self.run_update(deploy=False, apply=False)
        self.assertEqual(set(preview["recovery"]["pending_projects"]), {"beta", "gamma"})
        self.assertEqual(self.deployed, ["alpha", "beta"])
        self.failure = None
        result = self.run_update()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(self.deployed, ["alpha", "beta", "beta", "gamma"])
        self.assertFalse(self.journal.exists())
        self.configure.assert_called_once()

    def test_file_and_running_image_drift_are_blocked_before_redeployment(self):
        self.failure = "beta"
        self.run_update()
        for project in ("alpha", "gamma"):
            with (self.subTest(project=project), patch.dict(self.running, {project: "foreign:8"}),
                  self.assertRaisesRegex(ValueError, "Running Compose images changed")):
                self.run_update()
        with patch.dict(self.stopped, {"beta": "foreign:8"}), self.assertRaisesRegex(ValueError, "stopped Compose"):
            self.run_update()
        self.files["beta"].write_text("# manual change\n")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            self.run_update()
        self.assertEqual(self.deployed, ["alpha", "beta"])
        self.assertTrue(self.journal.exists())

    def test_removed_container_uses_a_sibling_only_with_exact_source_and_target_fingerprint(self):
        manifest = self.files["beta"]
        manifest.write_text(manifest.read_text() + "  worker:\n    image: worker:1\n")
        self.failure = "beta"
        self.run_update()
        self.stopped.clear()
        self.failure = None
        checkpoint = self.journal.read_bytes()
        with self.assertRaisesRegex(ValueError, "Restore beta/web manually"):
            self.run_update()

        sibling = ["worker-id", "worker:1", "worker", str(self.workspace), str(manifest), None]

        def inspect(project=None, *, running_only):
            rows = self.inspect(project, running_only=running_only)
            if project in (None, "beta"):
                if not running_only:
                    rows.extend([
                        ["unknown", "example:1", None, str(self.workspace), str(manifest), None],
                        ["old", "example:1", "old", str(self.workspace / "missing"), str(manifest), None],
                    ])
                rows.append([*sibling, *(["beta"] if project is None else [])])
            return rows

        def different_target(client, script, payload, **kwargs):
            message = json.loads(payload)
            if message["action"] == "write-files":
                message["deployment"]["images"][manifest.name]["web"] = "ghcr.io/lab/beta:3"
            return self.send(client, script, json.dumps(message), **kwargs)

        with patch.object(remote, "inspect_compose_containers", side_effect=inspect):
            alternate = self.workspace / "alternate.env"
            alternate.touch()
            sibling[-1] = str(alternate)
            with self.assertRaisesRegex(ValueError, "Restore beta/web manually"):
                self.run_update()
            sibling[-1] = None
            with (patch("onboardrr.ssh.script", side_effect=different_target),
                  self.assertRaisesRegex(ValueError, "Restore beta/web manually")):
                self.run_update()
            self.assertEqual(self.journal.read_bytes(), checkpoint)
            self.assertEqual(self.deployed, ["alpha", "beta"])
            result = self.run_update()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["deployments"][0]["services"], ["web"])
        self.assertEqual(self.deployed, ["alpha", "beta", "beta", "gamma"])
        self.assertFalse(self.journal.exists())
        self.configure.assert_called_once()

    def test_missing_postcondition_prevents_completion_and_changed_source_blocks_retry(self):
        def incorrect_image(command, stage, **options):
            output = self.docker(command, stage, **options)
            if stage == "Compose deployment and health verification":
                self.running["alpha"] = "ghcr.io/lab/alpha:1"
            return output

        with patch.object(remote, "docker", side_effect=incorrect_image):
            result = self.run_update()
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertIsNone(result["recovery"]["last_completed_project"])
        self.assertEqual(self.deployed, ["alpha"])
        alternate = self.workspace / "alternate.env"
        alternate.touch()
        supplements = {str(self.files["alpha"]): [str(alternate)]}
        with (patch.object(remote, "source_environment", return_value=({}, supplements)),
              self.assertRaisesRegex(ValueError, "sources or targets changed")):
            self.run_update()
        self.assertEqual(self.deployed, ["alpha"])
        self.assertEqual(self.run_update()["status"], "deployed")

    def test_invalid_or_untrusted_journal_blocks_a_new_update(self):
        self.journal.symlink_to(self.files["alpha"])
        with self.assertRaisesRegex(ValueError, "private"):
            self.run_update()
        self.journal.unlink()
        self.journal.write_text("invalid")
        self.journal.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "pending Compose update journal"):
            self.run_update()
        self.configure.assert_not_called()
        self.assertEqual(self.deployed, [])

    def test_competing_controllers_cannot_overwrite_the_same_workspace(self):
        with remote.locked_workspace(self.workspace), self.assertRaisesRegex(ValueError, "still running"):
            self.run_update()
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.deployed, [])
        self.assertEqual(self.run_update()["status"], "deployed")

    def test_aliases_of_one_file_are_rejected_before_planning_a_batch(self):
        name = self.files["alpha"].name
        with self.assertRaisesRegex(ValueError, "directly"):
            self.run_update(files=[name, f"./{name}"])
        self.configure.assert_not_called()
        self.assertNotIn(":2", self.files["alpha"].read_text())
        self.assertFalse(self.journal.exists())

    def test_non_image_edit_during_pull_blocks_deployment_and_preserves_recovery(self):
        path = self.files["alpha"]
        intended = path.read_text().replace("alpha:1", "alpha:2")
        edited = intended.replace("sensitive-value", "operator-change")

        def change_settings(command, stage, **options):
            if stage == "image pull":
                path.write_text(edited)
            return self.docker(command, stage, **options)

        with patch.object(remote, "docker", side_effect=change_settings):
            result = self.run_update()
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertEqual(self.deployed, [])
        self.assertEqual(path.read_text(), edited)
        self.assertNotIn("operator-change", self.journal.read_text())
        with self.assertRaisesRegex(ValueError, "outside the pending update"):
            self.run_update()
        path.write_text(intended)
        self.assertEqual(self.run_update()["status"], "deployed")
        self.assertEqual(self.deployed, ["alpha", "beta", "gamma"])
        self.configure.assert_called_once()

    def test_invalid_compose_model_does_not_discard_the_recovery_plan(self):
        for reply in ('{"services":{"web":null}}', 'sensitive-value'):
            with self.subTest(reply=reply), patch.object(remote, "docker", return_value=reply):
                result = self.run_update()
                self.assertEqual(result["status"], "deployment-incomplete")
                self.assertIn("Compose", result["blockers"][0])
                self.assertNotIn("sensitive-value", json.dumps(result))
                self.assertTrue(self.journal.exists())
                self.assertEqual(self.deployed, [])
        self.assertEqual(self.run_update()["status"], "deployed")
        self.configure.assert_called_once()

    def test_invalid_selection_or_unavailable_wud_never_starts_a_batch(self):
        name = self.files["alpha"].name
        link = self.workspace / "compose.link.yml"
        link.symlink_to(self.files["alpha"])
        listing = manage_compose_files(None, {"name": "lab", "profile": "raspberry-pi"}, None, None)
        self.assertEqual(listing["files"], [path.name for path in self.files.values()])
        for files in ([link.name], [name, name], ["../compose.alpha.yml"]):
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.run_update(files=files)
        self.files["gamma"].write_bytes(b"x" * (256 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.run_update()
        self.configure.assert_not_called()
        self.wud.request.return_value = {"error": "WUD unavailable"}
        with self.assertRaisesRegex(ValueError, "container list"):
            self.run_update(files=[name])
        self.configure.return_value = None, {}
        with self.assertRaisesRegex(ValueError, "WUD HTTPS origin"):
            self.run_update(files=[name])
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.deployed, [])

    def test_longer_tag_cannot_leave_files_too_large_for_recovery(self):
        path = self.files["alpha"]
        original = path.read_bytes()
        original += b"#" + b"x" * (256 * 1024 - len(original) - 1)
        path.write_bytes(original)
        self.wud.request.return_value[0]["result"]["tag"] = "2.0.0"
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.run_update(files=[path.name])
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.journal.exists())
        remote.docker.assert_not_called()

    def test_batch_size_includes_unchanged_files_after_version_expansion(self):
        sizes = (190 * 1024, 190 * 1024, 132 * 1024)
        for path, limit in zip(self.files.values(), sizes):
            data = path.read_bytes()
            path.write_bytes(data + b"#" + b"x" * (limit - len(data) - 1))
        only = self.wud.request.return_value[0]
        only["result"]["tag"] = "2.0.0"
        self.wud.request.return_value = [only]
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.run_update(deploy=False)
        self.assertEqual(tuple(p.stat().st_size for p in self.files.values()), sizes)
        self.assertFalse(self.journal.exists())

    def test_docker_source_alias_retargeted_during_pull_does_not_redirect_a_deployment(self):
        path = self.files["alpha"]
        alias = self.workspace / "current.yml"
        alias.symlink_to(path)

        def inspect(project=None, *, running_only):
            rows = self.inspect(project, running_only=running_only)
            for row in rows:
                if row[4] == str(path):
                    row[4] = str(alias)
            return rows

        def redirect(command, stage, **options):
            if stage == "image pull":
                alias.unlink()
                alias.symlink_to(self.files["beta"])
            return self.docker(command, stage, **options)

        with (patch.object(remote, "inspect_compose_containers", side_effect=inspect),
              patch.object(remote, "docker", side_effect=redirect)):
            result = self.run_update(files=[path.name])
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertIn("source changed", result["blockers"][0])
        self.assertEqual(self.deployed, [])
        self.assertTrue(self.journal.exists())

    def test_mismatched_project_or_selected_target_blocks_resume_without_overwriting_the_receipt(self):
        self.failure = "beta"
        self.run_update()
        state = json.loads(self.journal.read_text())
        saved = next(entry for entry in state["projects"].values() if entry["project"] == "alpha")
        saved["targets"]["web"] = "ghcr.io/lab/alpha:3"
        self.journal.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            self.run_update()
        self.assertEqual(json.loads(self.journal.read_text()), state)
        self.assertEqual(self.deployed, ["alpha", "beta"])

    def test_preflight_has_no_side_effects_for_invalid_workspace_or_action(self):
        for change, reason in (({"workspace": str(self.workspace.parent)}, "workspace changed"),
                               ({"host": "../other"}, "host name"), ({"action": "delete-files"}, "Unknown")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                remote.compose_files({"host": "lab", "action": "list-files", **change})
        with patch.object(Path, "home", return_value=self.workspace), self.assertRaisesRegex(ValueError, "unavailable"):
            remote.compose_files({"host": "lab", "action": "list-files"})
        self.assertFalse(self.journal.exists())
        remote.docker.assert_not_called()

    def test_pre_journal_storage_failure_does_not_claim_there_is_a_batch_to_resume(self):
        with (patch.object(remote, "publish", side_effect=OSError("storage unavailable")),
              self.assertRaisesRegex(OSError, "storage unavailable")):
            self.run_update()
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.deployed, [])
        for path in self.files.values():
            self.assertIn(":1  # preserve", path.read_text())

    def test_oversized_progress_record_never_replaces_the_last_valid_journal(self):
        self.failure = "beta"
        self.run_update()
        original = self.journal.read_bytes()
        state = json.loads(original)
        project = next(iter(state["projects"].values()))
        project["observed"]["web"] = ["example:1"] * 400_000
        with remote.locked_workspace(self.workspace) as descriptor, self.assertRaisesRegex(ValueError, "too large"):
            remote.save_batch(self.workspace, descriptor, state)
        self.assertEqual(self.journal.read_bytes(), original)
        self.failure = None
        self.assertEqual(self.run_update()["status"], "deployed")
        self.assertEqual(self.deployed, ["alpha", "beta", "beta", "gamma"])

    def test_operator_edit_during_docker_discovery_blocks_before_the_first_write(self):
        manifest = self.files["beta"]
        amended = manifest.read_bytes() + b"# local edit\n"

        def intervene(*args, **kwargs):
            manifest.write_bytes(amended)
            return self.inspect(*args, **kwargs)

        with (patch.object(remote, "inspect_compose_containers", side_effect=intervene),
              self.assertRaisesRegex(ValueError, "Preview the versions again")):
            self.run_update()
        self.assertEqual(manifest.read_bytes(), amended)
        self.assertFalse(self.journal.exists())
        self.assertIn("alpha:1", self.files["alpha"].read_text())
        remote.docker.assert_not_called()

    def test_untrusted_running_image_cannot_enter_the_recovery_journal(self):
        self.running["alpha"] = "invalid image with sensitive-value"
        with self.assertRaisesRegex(ValueError, "Invalid Compose service or image") as error:
            self.run_update()
        self.assertNotIn("sensitive-value", str(error.exception))
        self.assertFalse(self.journal.exists())
        self.assertIn("alpha:1", self.files["alpha"].read_text())
        remote.docker.assert_not_called()

    def test_nas_retry_only_uses_the_container_station_launcher_for_deployment(self):
        host = {"name": "lab", "profile": "nas"}
        files = [self.files["alpha"].name]
        with patch.object(remote, "configure_nas_launcher") as launcher:
            manage_compose_files(None, host, None, None, files=files, deploy=True)
            launcher.assert_not_called()
            launcher.side_effect = ValueError("Container Station unavailable")
            with self.assertRaisesRegex(ValueError, "Container Station"):
                manage_compose_files(None, host, None, None, files=files, apply=True, deploy=True)
            remote.inspect_compose_containers.assert_not_called()
            self.assertFalse(self.journal.exists())
            launcher.side_effect = None
            result = manage_compose_files(None, host, None, None, files=files, apply=True, deploy=True)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(self.deployed, ["alpha"])
        self.assertEqual(launcher.call_count, 2)

    def test_aliases_sharing_a_service_are_reported_without_rewriting_the_anchor(self):
        path = self.files["alpha"]
        text = path.read_text().replace("web:", "web: &common") + "  worker: *common\n"
        path.write_text(text)
        result = self.run_update(files=[path.name])
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertIn("share a YAML scalar", result["blockers"][0])
        self.assertEqual(path.read_text(), text)
        self.assertFalse(self.journal.exists())
        remote.docker.assert_not_called()

    def test_operator_edit_while_staging_preserves_the_second_file_and_pauses(self):
        original_replace = os.replace
        path = self.files["beta"]
        original = path.read_bytes()

        def intervene(source, destination):
            original_replace(source, destination)
            if destination == self.files["alpha"]:
                path.write_bytes(original + b"# manual change\n")

        with patch.object(remote.os, "replace", side_effect=intervene), self.assertRaisesRegex(
            ValueError, "changed during the pending update"
        ):
            self.run_update()
        self.assertIn(b"# manual change", path.read_bytes())
        self.assertFalse(json.loads(self.journal.read_text())["written"])
        self.assertEqual(self.deployed, [])
        path.write_bytes(original)
        self.assertEqual(self.run_update()["status"], "deployed")
        self.configure.assert_called_once()

    def test_lost_journal_or_changed_deployment_request_requires_a_new_preview(self):
        self.failure = "alpha"
        self.run_update()
        self.failure = None
        before = self.journal.read_bytes()

        def rewrite(client, script, payload, **kwargs):
            message = json.loads(payload)
            if message["action"] == "write-files":
                message.update(change)
            return self.send(client, script, json.dumps(message), **kwargs)

        for change, error in (({"recovery_id": None}, "new preview"),
                              ({"deployment": None}, "deployment mode"),
                              ({"changes": {"compose.alpha.yml": "services: {}"}}, "proposed files"),
                              ({"changes": {"compose.other.yml": "services: {}"}}, "selected Compose files")):
            with (self.subTest(change=change), patch("onboardrr.ssh.script", side_effect=rewrite),
                  self.assertRaisesRegex(ValueError, error)):
                self.run_update()
            self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(self.deployed, ["alpha"])

    def test_preexisting_override_cannot_mask_the_requested_version(self):
        with patch.object(remote, "docker", return_value='{"services":{"web":{"image":"stale:1"}}}') as docker:
            result = self.run_update()
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertIn("overrides the selected image", result["blockers"][0])
        self.assertEqual(docker.call_count, 1)
        self.assertEqual(self.deployed, [])
        self.assertEqual(self.run_update()["status"], "deployed")
        self.configure.assert_called_once()

    def test_komodo_checkpoint_without_any_matching_container_never_starts_a_new_project(self):
        path = self.workspace / "compose.komodo.yml"
        pair = KOMODO_PAIR
        path.write_text(yaml.safe_dump({"services": {name: {"image": image} for name, image in pair.items()}}))
        checkpoint = remote.komodo_database_checkpoint(self.workspace)
        checkpoint.write_text(json.dumps(pair))
        with self.assertRaisesRegex(ValueError, "no matching Compose containers"):
            self.run_update(files=[path.name])
        with self.assertRaisesRegex(ValueError, "no matching Compose containers"):
            self.run_update(files=[path.name, self.files["alpha"].name])
        self.assertIn("alpha:1", self.files["alpha"].read_text())
        self.assertEqual(json.loads(checkpoint.read_text()), pair)
        remote.docker.assert_not_called()

    def test_database_only_retry_verifies_the_pair_before_clearing_both_recovery_files(self):
        path = self.workspace / "compose.komodo.yml"
        pair = KOMODO_PAIR
        model = {"services": {name: {"image": image} for name, image in pair.items()}}
        path.write_text(yaml.safe_dump(model))
        checkpoint = remote.komodo_database_checkpoint(self.workspace)
        checkpoint.write_text(json.dumps(pair))
        running = {"komodo-postgres"}
        restarted = []

        def inspect(project=None, *, running_only):
            return [[name, image, name, str(self.workspace), str(path), None, *([] if project else ["komodo"])]
                    for name, image in pair.items() if not running_only or name in running]

        def docker(command, stage, **options):
            if stage == "Compose validation":
                return json.dumps(model)
            self.assertTrue(checkpoint.exists())
            self.assertTrue(self.journal.exists())
            if stage == "Compose deployment and health verification":
                restarted.append(command[-1])
                running.add(command[-1])
            if stage == "DocumentDB extension upgrade and verification" and len(restarted) == 1:
                raise ValueError("Simulated interruption during extension migration.")
            return ""

        with (patch.object(remote, "inspect_compose_containers", side_effect=inspect),
              patch.object(remote, "docker", side_effect=docker)):
            self.assertEqual(self.run_update(files=[path.name])["status"], "deployment-incomplete")
            self.assertEqual(restarted, ["komodo-postgres"])
            self.assertEqual(json.loads(checkpoint.read_text()), pair)
            self.assertTrue(self.journal.exists())
            self.assertEqual(self.run_update(files=[path.name])["status"], "deployed")
        self.assertEqual(restarted, ["komodo-postgres", "komodo-postgres", "komodo-ferretdb", "komodo"])
        self.assertFalse(checkpoint.exists())
        self.assertFalse(self.journal.exists())
        self.configure.assert_called_once()

    def test_effective_image_drift_during_pull_pauses_before_any_container_changes(self):
        pulled = False

        def drift(command, stage, **options):
            nonlocal pulled
            if stage == "image pull":
                pulled = True
            if stage == "Compose validation" and pulled:
                return json.dumps({"services": {"web": {"image": "unrelated:1"}}})
            return self.docker(command, stage, **options)

        with patch.object(remote, "docker", side_effect=drift):
            result = self.run_update()
        self.assertEqual(result["status"], "deployment-incomplete")
        self.assertIn("changed during the pull", result["blockers"][0])
        self.assertEqual(self.deployed, [])
        self.assertEqual(self.run_update()["status"], "deployed")
        self.assertEqual(self.deployed, ["alpha", "beta", "gamma"])
        self.configure.assert_called_once()

    def test_malformed_pending_state_is_never_used_for_redeployment(self):
        self.failure = "beta"
        self.run_update()
        original = self.journal.read_text()
        invalid_digests = json.loads(original)["files"]
        invalid_digests["compose.alpha.yml"]["desired"] = "bad"
        for field, value in (("host", "other"), ("edits", {"outside.yml": {}}),
                             ("last_completed_project", "../alpha"), ("targets", {"web": "invalid image"}),
                             ("observed", {}), ("files", invalid_digests), ("files", {"compose.alpha.yml": {"desired": "bad"}})):
            with self.subTest(field=field):
                state = json.loads(original)
                target = next(iter(state["projects"].values())) if field in {"targets", "observed"} else state
                target[field] = value
                self.journal.write_text(json.dumps(state))
                with self.assertRaisesRegex(ValueError, "pending Compose update journal"):
                    self.run_update()
        self.assertEqual(self.deployed, ["alpha", "beta"])
        self.configure.assert_called_once()

    def test_rejects_mismatched_or_downgraded_komodo_checkpoint_before_touching_clients(self):
        def images(version):
            return {
                "komodo-postgres": f"ghcr.io/ferretdb/postgres-documentdb:17-0.108.0-ferretdb-{version}",
                "komodo-ferretdb": f"ghcr.io/ferretdb/ferretdb:{version}",
            }

        path = self.workspace / "compose.komodo.yml"
        path.write_text(yaml.safe_dump({"services": {name: {"image": image}
                                                     for name, image in images("2.7.0").items()}}))
        checkpoint = remote.komodo_database_checkpoint(self.workspace)
        checkpoint.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.run_update(files=[path.name])
        checkpoint.unlink()
        checkpoint.write_text("{}")
        with self.assertRaisesRegex(ValueError, "Invalid Komodo"):
            self.run_update(files=[path.name])
        checkpoint.write_text(json.dumps(images("2.8.0")))
        with self.assertRaisesRegex(ValueError, "Resume the saved"):
            self.run_update(files=[path.name])
        checkpoint.write_text(json.dumps(images("2.7.0")))
        rows = [[name, image, name, str(self.workspace), str(path), None, "komodo"]
                for name, image in images("2.8.0").items()]
        with patch.object(remote, "inspect_compose_containers", return_value=rows), self.assertRaisesRegex(
            ValueError, "downgrade"
        ):
            self.run_update(files=[path.name])
        self.assertEqual(json.loads(checkpoint.read_text()), images("2.7.0"))
        self.assertFalse(self.journal.exists())
        remote.docker.assert_not_called()
