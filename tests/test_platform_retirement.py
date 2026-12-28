"""Critical retirement uses isolated SSH, Komodo and Docker substitutes."""

import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from onboardrr import cli_retirement, platform_retirement
from onboardrr.__main__ import execute_internal
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.platform_topologies import TOPOLOGIES, topology_payload
from onboardrr.remote import platform_stack
from onboardrr.remote import retire_platform as worker


def private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(0o600)
    return path


class RetirementTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.home / ".docker/compose"
        self.settings = self.home / ".config/onboardrr/platform"
        self.database = self.home / "db"
        self.device = Inventory(self.database).add("lab", "lab.local", "operator", 22, PROFILE)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home),
                                                 "ONBOARDRR_KOMODO_URL": "https://komodo.example"}, clear=True))
        self.client = self.enterContext(patch.object(cli_retirement, "komodo_client")).return_value
        self.client._request.return_value = []
        self.ssh = self.enterContext(patch.object(platform_retirement, "ssh"))
        self.ssh.script.side_effect = self.script
        self.docker = self.enterContext(patch.object(subprocess, "run", side_effect=self.respond))
        self.rows = {}
        self.removals = []
        self.key = ["--public-key", "operator.pub"]
        self.command = ["--database", str(self.database)]

    def script(self, client, script, data, **kwargs):
        self.assertEqual(script, "retire_platform.py")
        with patch("sys.stdin", StringIO(data.decode())), patch("sys.stdout", new_callable=StringIO) as out:
            runpy.run_path(worker.__file__, run_name="__main__")
            return out.getvalue()

    def respond(self, args, **kwargs):
        self.assertEqual(args[0], "docker")
        self.assertEqual(kwargs["env"]["DOCKER_HOST"], "unix:///var/run/docker.sock")
        result = ""
        if args[1] == "ps":
            result = "\n".join(self.rows)
        elif args[1] == "inspect":
            result = "\n".join(json.dumps(self.rows[i]) for i in args[args.index("--format") + 2:])
        elif args[1] == "rm":
            self.removals.append(args[2:])
            for ref in args[2:]:
                del self.rows[ref]
        else:
            self.fail(f"Unexpected Docker operation {args[1]}")
        return subprocess.CompletedProcess(args, 0, result, "")

    def cli(self, *roles, apply=True, auto=False):
        command = "auto-uninstall" if auto else "retire-platform"
        selections = [arg for role in roles for arg in ("--select", role)]
        return execute_internal([*self.command, command, "lab", *selections, *self.key, *(["--apply"] if apply else [])])

    def stage(self, role):
        request = topology_payload(self.device, TOPOLOGIES[role][0], role)
        files = []
        for project in request["projects"]:
            name = project["name"]
            files.append(private(self.workspace / f"compose.{name}.yml", project["compose"]))
            files.append(private(self.settings / f"{name}.env",
                                 f'HOSTNAME="lab"\nONBOARDRR_TOPOLOGY="{role}"\n'))
        return files

    def add(self, project, service, *, name=None, state="exited", mounts=None):
        ref = f"{len(self.rows) + 1:064x}"
        manifest = self.workspace / f"compose.{name or project}.yml"
        self.rows[ref] = [ref, state, mounts, project, service, str(manifest), str(self.workspace), "False", ""]
        return ref

    def install(self):
        args = {"name": "lab", "stack": "authentik", "compose": "name: authentik\n", "required": [], "apply": True}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "lab\n", "")):
            return platform_stack.deploy(args)

    def test_selective_retirement_of_a_standalone_project_uses_its_receipt_and_keeps_volumes(self):
        self.install()
        files = [self.workspace / "compose.authentik.yml", self.settings / "authentik.env",
                 self.settings / "authentik.owner"]
        before = {p.name: p.read_bytes() for p in files}
        key = private(self.home / ".config/docker/authentik/key", "fixture")
        other = self.add("foreign", "app", state="running")
        chosen = self.add("authentik", "authentik-worker")
        preview = self.cli("authentik-server", apply=False)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["containers"], 1)
        self.assertEqual(before, {p.name: p.read_bytes() for p in files})
        self.assertEqual(self.removals, [])
        result = self.cli("authentik-server")
        self.assertEqual(result["status"], "removed")
        self.assertEqual(self.removals, [[chosen]])
        self.assertEqual(set(self.rows), {other})
        self.assertTrue(all(not p.exists() for p in files))
        self.assertEqual({p.name: p.read_bytes() for d in result["archives"] for p in Path(d).iterdir()}, before)
        self.assertEqual(key.read_text(), "fixture")
        self.assertEqual(self.cli("authentik-server")["status"], "absent")

    def test_unchanged_external_files_are_never_claimed_and_a_stale_receipt_blocks_reinstallation(self):
        manifest = private(self.workspace / "compose.authentik.yml", "name: authentik\n")
        self.install()
        self.assertIn("ownership", self.cli("authentik-server")["blockers"][0])
        self.assertFalse((self.settings / "authentik.owner").exists())
        manifest.unlink()
        private(self.settings / "authentik.owner", "orphan")
        with self.assertRaisesRegex(ValueError, "orphaned"):
            self.install()
        self.assertFalse(manifest.exists())

    def test_standalone_retirement_checks_reviews_without_rendering_other_roles(self):
        self.install()
        with patch.object(platform_retirement, "recovery_catalog", side_effect=AssertionError("unexpected render")):
            self.assertEqual(self.cli("authentik-server", apply=False)["status"], "preview")
            private(self.home / ".config/onboardrr/recovery/lab.toml",
                    f'device_id = "{self.device["id"]}"\n[projects.authentik]\n'
                    f'role = "reviewed-external"\nsha256 = "{"a" * 64}"\n')
            self.ssh.connect.reset_mock()
            with self.assertRaisesRegex(ValueError, "reviewed authentik"):
                self.cli("authentik-server", "komodo-server")
            self.ssh.connect.assert_not_called()
        self.assertTrue((self.workspace / "compose.authentik.yml").exists())

    def test_openbao_preserves_bootstrap_files_and_refuses_a_shared_secrets_project(self):
        manifest = private(self.workspace / "compose.openbao.yml", "name: secrets\n")
        private(self.settings / "openbao.owner", json.dumps({
            "host": "lab", "stack": "openbao", "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        }))
        bootstrap = private(self.home / ".config/docker/openbao/bootstrap/openbao.env", "fixture")
        server = self.add("secrets", "openbao", name="openbao")
        agent = self.add("secrets", "openbao-agent-compose", name="openbao")
        self.assertEqual(self.cli("openbao-server")["status"], "blocked")
        self.assertFalse(self.removals)
        del self.rows[agent]
        self.assertEqual(self.cli("openbao-server")["status"], "removed")
        self.assertEqual(self.removals, [[server]])
        self.assertEqual(bootstrap.read_text(), "fixture")

    def test_digest_and_host_are_required_even_if_the_container_labels_match(self):
        self.install()
        path = self.workspace / "compose.authentik.yml"
        before = path.read_text()
        self.add("authentik", "authentik-worker")
        path.write_text(before + "# changed\n")
        self.assertIn("receipt", self.cli("authentik-server")["blockers"][0])
        path.write_text(before)
        (self.settings / "authentik.env").write_text('HOSTNAME="other"\n')
        self.assertIn("different host", self.cli("authentik-server")["blockers"][0])
        (self.settings / "authentik.env").write_text('HOSTNAME="lab"\nCUSTOM="operator"\n')
        self.assertIn("customized", self.cli("authentik-server")["blockers"][0])
        self.assertEqual(self.removals, [])

    def test_multi_project_group_never_removes_an_earlier_project_if_a_later_one_drifted(self):
        paths = self.stage("pangolin-primary")
        self.assertEqual(len(paths), 6)
        paths[-2].write_text("wrong")
        self.assertIn("differs", self.cli("pangolin-primary")["blockers"][0])
        self.assertTrue(all(p.is_file() for p in paths))

    def test_device_approval_allows_exact_managed_changes_but_never_grants_external_ownership(self):
        role = "authentik-logical-replica-pg18"
        manifest, settings = self.stage(role)
        manifest.write_text(manifest.read_text() + "# reviewed local customization\n")
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        text = (f'device_id = "{self.device["id"]}"\n[projects.lab-authentik-replica-pg18]\n'
                f'role = "{role}"\nsha256 = "{digest}"\n')
        review = private(self.home / ".config/onboardrr/recovery/lab.toml", text.replace(role, "reviewed-external"))
        with self.assertRaisesRegex(ValueError, "external manager"):
            self.cli(role)
        self.ssh.connect.assert_not_called()
        review.write_text(text)
        settings.write_text('HOSTNAME="lab"\n')
        self.assertIn("different host or role", self.cli(role)["blockers"][0])
        settings.write_text(f'HOSTNAME="lab"\nONBOARDRR_TOPOLOGY="{role}"\n')
        self.assertEqual(self.cli(role)["status"], "removed")
        self.assertTrue(review.exists())

    def test_komodo_ownership_ambiguity_and_missing_access_prevent_any_ssh_activity(self):
        self.client._request.return_value = [{"name": "secrets", "info": {"server_name": "lab"}}]
        self.assertIn("Release", self.cli("openbao-server")["blockers"][0])
        self.client._request.side_effect = ValueError("private diagnostic")
        result = self.cli("openbao-server")
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("private diagnostic", str(result))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.cli("openbao-server")["status"], "blocked")
        self.ssh.connect.assert_not_called()

    def test_invalid_profiles_ambiguous_variants_and_wrong_host_responses_are_rejected(self):
        nas = {**self.device, "profile": NAS_PROFILE}
        with self.assertRaisesRegex(ValueError, "supported"):
            platform_retirement.retirement_request(nas, ["openbao-server"], True)
        with self.assertRaisesRegex(ValueError, "one owner"):
            self.cli("komodo-standby", "komodo-standby-oidc")
        self.ssh.script.side_effect = None
        self.ssh.script.return_value = json.dumps({"device": "another", "status": "removed"})
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.cli("komodo-standby")

    def test_incomplete_or_inconsistent_reports_never_release_following_integrations(self):
        complete = {"device": "lab", "projects": ["authentik"], "containers": 1, "status": "removed",
                    "manifests": ["compose.authentik.yml"], "archives": ["/home/user/.retired-platform-fixture"]}
        request = platform_retirement.retirement_request(self.device, ["authentik-server"], True)
        for changes in ({"projects": ["komodo"]}, {"containers": True}, {"containers": 100},
                        {"status": "absent"}, {"status": "preview"}, {"archives": []},
                        {"manifests": []}, {"manifests": ["compose.komodo.yml"]}, {"blockers": ["dependency"]}):
            with self.subTest(changes=changes):
                self.assertFalse(platform_retirement.confirmed_retirement(request, {**complete, **changes}))
        self.ssh.script.side_effect = None
        self.ssh.script.return_value = json.dumps({"device": "lab", "status": "removed"})
        with (patch.dict(os.environ, ONBOARDRR_TERMIX_URL="https://termix.example"),
              patch("onboardrr.automatic.retirement_plan") as plan):
            result = self.cli("authentik-server", "termix", auto=True)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("did not confirm", result["blockers"][0])
            plan.assert_not_called()

    def test_foreign_project_sharing_a_manifest_or_settings_prevents_retirement(self):
        self.install()
        manifest = self.workspace / "compose.authentik.yml"
        alias = self.workspace / "alias.yml"
        alias.symlink_to(manifest)
        settings = self.settings / "authentik.env"
        self.add("authentik", "authentik-worker")
        other = self.rows[self.add("custom", "authentik-server", state="running")]
        for files, environment in ((str(manifest), ""), ("base.yml,alias.yml", ""),
                                   ("base.yml", f"/other.env,{settings}")):
            other[5], other[8] = files, environment
            with self.subTest(files=files, environment=environment):
                result = self.cli("authentik-server")
                self.assertIn("Another Compose project", result["blockers"][0])
                self.assertTrue(manifest.exists() and settings.exists())
                self.assertFalse(self.removals)

    def test_auto_uninstall_validates_selection_and_retires_dependent_roles_together(self):
        first = self.stage("openbao-raft")
        second = self.stage("openbao-snapshot")
        self.assertIn("dependent", self.cli("openbao-raft", auto=True)["blockers"][0])
        self.assertIn("archives", self.cli("openbao-raft", "zerobyte-purge", auto=True)["blockers"][0])
        with patch.object(self, "key", []):
            self.assertIn("public key", self.cli("openbao-raft", auto=True)["blockers"][0])
        self.assertTrue(all(p.is_file() for p in first + second))
        result = self.cli("openbao-raft", "openbao-snapshot", auto=True)
        self.assertEqual(result["status"], "applied")
        self.assertTrue(all(not p.exists() for p in first + second))

    def test_live_quorum_and_an_exporter_binding_the_manifest_prevent_archival(self):
        path, _ = self.stage("failover-quorum")
        voter = self.add("lab-failover-quorum", "failover-etcd", state="running")
        self.assertIn("quorum", self.cli("failover-quorum")["blockers"][0])
        self.rows[voter][1] = "exited"
        self.add("", "", state="running", mounts=[{"Type": "bind", "Source": str(path)}])
        self.assertIn("Zerobyte", self.cli("failover-quorum")["blockers"][0])
        self.assertEqual(self.removals, [])
        self.assertTrue(path.is_file())

    def test_mixed_retirement_keeps_integrations_connected_until_platform_is_isolated(self):
        self.stage("failover-quorum")
        voter = self.add("lab-failover-quorum", "failover-etcd", state="running")
        with (patch.dict(os.environ, ONBOARDRR_TERMIX_URL="https://termix.example"),
              patch("onboardrr.automatic.retirement_plan", return_value={"actions": []}) as plan,
              patch("onboardrr.cli_integrations.termix_command", return_value={"status": "removed"}) as termix):
            result = self.cli("failover-quorum", "termix", auto=True)
            self.assertEqual(result["status"], "blocked")
            plan.assert_not_called()
            termix.assert_not_called()
            self.rows[voter][1] = "exited"
            result = self.cli("failover-quorum", "termix", auto=True)
            self.assertEqual(result["status"], "applied")
            self.assertEqual(self.removals, [[voter]])
            termix.assert_called_once()
            self.assertTrue(termix.call_args.args[0].remove)

    def test_active_dependents_and_ambiguous_compose_labels_are_refused(self):
        self.install()
        for index, value in ((4, "foreign"), (5, "/other"), (6, "/different"), (7, "True")):
            with self.subTest(field=index):
                ref = self.add("authentik", "authentik-worker")
                self.rows[ref][index] = value
                self.assertIn("Compose owner", self.cli("authentik-server")["blockers"][0])
                self.rows.clear()
        self.add("komodo-recovery-publish", "job")
        self.assertIn("dependent", self.cli("komodo-server")["blockers"][0])
        self.assertEqual(self.removals, [])

    def test_pending_compose_changes_unsafe_permissions_and_symlinks_prevent_actions(self):
        manifest, settings = self.stage("komodo-standby")
        journal = private(self.workspace / ".onboardrr-compose-update.json", "{}")
        self.assertIn("pending Compose", self.cli("komodo-standby")["blockers"][0])
        journal.unlink()
        settings.chmod(0o644)
        self.assertIn("permissions", self.cli("komodo-standby")["blockers"][0])
        link = manifest.rename(self.home / "outside")
        manifest.symlink_to(link)
        self.assertIn("linked", self.cli("komodo-standby")["blockers"][0])
        self.docker.assert_not_called()

    def test_raw_docker_failures_and_invalid_ids_are_never_returned(self):
        self.docker.return_value = subprocess.CompletedProcess([], 1, "", "private")
        self.docker.side_effect = None
        result = self.cli("authentik-server")
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("private", str(result))
        self.docker.return_value = subprocess.CompletedProcess([], 0, "invalid", "")
        self.assertIn("container list", self.cli("authentik-server")["blockers"][0])
        self.docker.side_effect = self.respond
        ref = self.add("authentik", "authentik-worker")
        self.rows[ref][0] = "a" * 64
        self.assertIn("identity changed", self.cli("authentik-server")["blockers"][0])
        self.rows[ref] = ["private"]
        self.assertNotIn("private", str(self.cli("authentik-server")))

    def test_a_replacement_during_apply_never_gets_removed_or_loses_its_manifest(self):
        self.install()
        ref = self.add("authentik", "authentik-server")
        result = platform_retirement.retirement_request(self.device, ["authentik-server"], True)
        files, refs = worker.plan(result, self.home)
        with (patch.object(worker, "plan", side_effect=[(files, refs), (files, ["c" * 64])]),
              self.assertRaisesRegex(worker.Blocked, "changed")):
            worker.retire(result)
        self.assertIn(ref, self.rows)
        with (patch.object(worker, "plan", return_value=(files, refs)),
              self.assertRaisesRegex(worker.Blocked, "remain isolated")):
            worker.retire(result)
        self.assertTrue((self.workspace / "compose.authentik.yml").is_file())

    def test_archive_rollback_preserves_concurrent_changes(self):
        first = private(self.workspace / "first", "one")
        second = private(self.workspace / "second", "changed")
        with self.assertRaisesRegex(worker.Blocked, "archives"):
            worker.archive({first: b"one", second: b"two"})
        self.assertEqual(first.read_text(), "one")
        self.assertEqual(second.read_text(), "changed")
        original = Path.rename

        def concurrent_edit(source, dest):
            original(source, dest)
            source.write_text("new file")
            dest.write_text("changed during move")

        with patch.object(Path, "rename", concurrent_edit), self.assertRaisesRegex(worker.Blocked, "archives"):
            worker.archive({first: b"one"})
        self.assertEqual(first.read_text(), "new file")
        self.assertTrue(any(f.read_text() == "changed during move" for f in self.workspace.glob(".retired-*/first")))

    def test_host_rejects_traversal_and_project_redirection_before_any_io(self):
        request = platform_retirement.retirement_request(self.device, ["authentik-server"], True)
        for host in ("../lab", "invalid/name"):
            with self.assertRaisesRegex(worker.Blocked, "valid critical"):
                worker.retire({**request, "host": host})
        request["projects"]["authentik"]["project"] = "other"
        with self.assertRaisesRegex(worker.Blocked, "identity"):
            worker.retire(request)
        self.docker.assert_not_called()
