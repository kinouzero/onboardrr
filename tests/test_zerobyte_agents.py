"""Exercise the remote agents' JSON protocols with isolated homes and simulated Docker."""

import hashlib
import io
import json
import os
import runpy
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from onboardrr.remote import zerobyte_pull, zerobyte_retire, zerobyte_sources


class RemoteAgentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.command = self.enterContext(patch.object(subprocess, "check_output"))
        self.archive = self.home / ".config/docker/zerobyte-sources/lab/critical.tar"
        self.retained = self.home / ".config/onboardrr/zerobyte-retired/lab/critical.tar"
        self.keys = self.home / ".config/onboardrr/zerobyte-pull/lab"
        for directory in (self.keys.parent, self.archive.parent.parent, self.retained.parent.parent):
            directory.mkdir(mode=0o700, parents=True)
        self.pull = {"action": "pull", "host": "192.0.2.7", "user": "backup", "port": 2222,
                     "host_key": "ssh-ed25519 YWJj"}

    def run_agent(self, module, **request):
        stdout = io.StringIO()
        payload = {"device": "lab", **request}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(stdout):
            runpy.run_path(module.__file__, run_name="__main__")
        return json.loads(stdout.getvalue())

    def save(self, path, text):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text(text)

    def test_invalid_requests_stop_before_creating_files_or_invoking_docker(self):
        before = set(self.home.rglob("*"))
        for module, request in (
            (zerobyte_sources, {"device": "../lab", "apply": True, "catalog": {}}),
            (zerobyte_retire, {"device": "../lab", "role": "source", "apply": True, "purge": True}),
            (zerobyte_pull, {"device": "../lab", "action": "key"}),
            (zerobyte_pull, {"action": "delete"}),
            (zerobyte_pull, {**self.pull, "user": "-option"}),
            (zerobyte_pull, {**self.pull, "port": True}),
            (zerobyte_pull, {**self.pull, "host_key": "ssh-ed25519 YWJj\nother"}),
        ):
            with self.subTest(module=module.__name__, request=request):
                self.assertIn("error", self.run_agent(module, **request))
        self.command.assert_not_called()
        self.assertEqual(set(self.home.rglob("*")), before)

    def test_reuses_pull_identity_and_rejects_unsafe_key_or_directory(self):
        def keygen(args, **_kwargs):
            if args[:2] == ("docker", "ps"):
                return ""
            self.assertEqual(args[0], "ssh-keygen")
            if "-y" in args:
                return "ssh-ed25519 ZGVm fixture-comment"
            self.save(Path(args[-1]), "local fixture")
            return ""
        self.command.side_effect = keygen
        for _ in range(2):
            self.assertEqual(self.run_agent(zerobyte_pull, action="key"), {"public_key": "ssh-ed25519 ZGVm"})
        self.assertEqual(sum("-t" in call.args[0] for call in self.command.call_args_list), 1)
        self.command.reset_mock()
        (self.keys / "id").chmod(0o644)
        self.assertIn("private", self.run_agent(zerobyte_pull, action="key")["error"])
        self.keys.chmod(0o755)
        self.assertIn("private", self.run_agent(zerobyte_pull, action="key")["error"])
        self.assertTrue(all(call.args[0][:2] == ("docker", "ps") for call in self.command.call_args_list))

    def test_invalid_management_labels_never_enroll_keys_change_trust_or_mutate_containers(self):
        mounts = ("image", {"periphery-data": ("volume", "lab_periphery_data")})
        for label in ("manual", "a" * 63, "a" * 65, "z" * 64, True):
            state = {"Config": {"Labels": {zerobyte_pull.LABEL: label, zerobyte_sources.LABEL: label}}}
            with self.subTest(label=label):
                self.command.side_effect = ["id", json.dumps([state])]
                self.assertIn("outside Onboardrr", self.run_agent(zerobyte_pull, action="key")["error"])
                self.assertFalse(self.keys.exists())
                self.save(self.keys / "id", "fixture")
                self.save(self.keys / "known_hosts", "existing")
                self.command.side_effect = ["image", "id", json.dumps([state])]
                self.assertIn("outside Onboardrr", self.run_agent(zerobyte_pull, **self.pull)["error"])
                self.assertEqual((self.keys / "known_hosts").read_text(), "existing")
                self.assertFalse((self.keys / "passwd").exists())
                (self.keys / "id").unlink()
                (self.keys / "known_hosts").unlink()
                self.keys.rmdir()
                with (patch.object(zerobyte_sources, "source_mounts", return_value=mounts),
                      patch.object(zerobyte_sources, "container", return_value=state),
                      self.assertRaisesRegex(ValueError, "outside Onboardrr")):
                    zerobyte_sources.export("lab", True)
                self.assertFalse(self.archive.parent.exists())
        self.assertTrue(all(call.args[0][1] in {"ps", "inspect"} for call in self.command.call_args_list))

    def test_failed_or_foreign_pull_keeps_old_archive_and_collector_until_a_copy_succeeds(self):
        self.save(self.keys / "id", "fixture")
        self.save(self.archive, "previous")
        state = {"Config": {"Labels": {}}, "State": {"Running": True}}
        operations = []

        def docker(args, **_kwargs):
            self.assertEqual(args[0], "docker")
            if args[1:3] == ("inspect", "--format"):
                return "image"
            if args[1] == "ps":
                return "managed-id"
            if args[1] == "inspect":
                return json.dumps([state])
            operations.append(args[1:3])
            if "--rm" in args:
                if not available:
                    raise subprocess.CalledProcessError(1, args, stderr="private fixture")
                self.save(self.archive, "new copy")
            return ""

        self.command.side_effect = docker
        available = False
        self.assertIn("outside Onboardrr", self.run_agent(zerobyte_pull, **self.pull)["error"])
        self.assertFalse(operations)
        state["Config"]["Labels"][zerobyte_pull.LABEL] = "a" * 64
        result = self.run_agent(zerobyte_pull, **self.pull)
        self.assertIn("error", result)
        self.assertNotIn("private fixture", str(result))
        self.assertEqual(operations, [("run", "--rm")])
        self.assertEqual(self.archive.read_text(), "previous")
        available = True
        self.assertTrue(self.run_agent(zerobyte_pull, **self.pull)["ready"])
        self.assertEqual(operations[1:], [("run", "--rm"), ("rm", "-f"), ("run", "--detach")])
        self.assertEqual(self.archive.read_text(), "new copy")
        self.assertEqual((self.keys / "known_hosts").read_text(), "[192.0.2.7]:2222 ssh-ed25519 YWJj\n")

    def test_symlinked_archive_blocks_collection_and_retirement(self):
        self.save(self.keys / "id", "fixture")
        self.save(self.retained, "preserve this")
        self.archive.parent.mkdir(parents=True, mode=0o700)
        self.archive.parent.parent.chmod(0o700)
        self.archive.symlink_to(self.retained)
        self.assertIn("error", self.run_agent(zerobyte_pull, **self.pull))
        self.assertIn("error", self.run_agent(zerobyte_retire, role="source", apply=True, purge=True))
        self.assertTrue(self.archive.is_symlink())
        self.assertEqual(self.retained.read_text(), "preserve this")
        self.command.assert_not_called()

    def test_pull_rechecks_its_private_directory_and_identity_before_writing_trust_files(self):
        self.save(self.keys / "id", "fixture")
        original = self.keys.with_name("original")
        self.keys.rename(original)
        self.keys.symlink_to(original, target_is_directory=True)
        self.assertIn("error", self.run_agent(zerobyte_pull, **self.pull))
        self.assertEqual(list(original.iterdir()), [original / "id"])
        self.keys.unlink()
        original.rename(self.keys)
        for invalid in ("readable", "missing"):
            if invalid == "readable":
                (self.keys / "id").chmod(0o644)
            else:
                (self.keys / "id").unlink()
            with self.subTest(identity=invalid):
                self.assertIn("error", self.run_agent(zerobyte_pull, **self.pull))
                self.assertFalse((self.keys / "known_hosts").exists())
                self.assertFalse((self.keys / "passwd").exists())
        self.command.assert_not_called()

    def test_standard_bind_mounts_cannot_retarget_the_export_through_symlinks(self):
        private = self.home / "other"
        private.mkdir()
        for name, target in (("openbao", "openbao/config"), ("komodo-agent", "komodo-periphery-keys")):
            path = self.home / ".config/docker" / target
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(private, target_is_directory=True)
            destination = "/openbao/config" if name == "openbao" else "/config/keys"
            mount = {"Source": str(path), "Destination": destination, "Type": "bind"}
            inspect = {"Image": "test", "Config": {"Env": []}, "Mounts": [mount]}
            with (self.subTest(name=name), patch.object(zerobyte_sources, "container", side_effect={name: inspect}.get),
                  self.assertRaisesRegex(ValueError, "openbao-config|periphery-keys|symlink")):
                zerobyte_sources.source_mounts("lab")

    def test_retirement_only_removes_owned_collectors_and_keeps_both_archive_generations(self):
        self.save(self.archive, "second")
        self.save(self.retained, "first")
        temporary = self.archive.with_name(".critical.tar.R5kK09a0")
        unrelated = self.archive.with_name(".critical.tar.operator-copy")
        self.save(temporary, "pending")
        self.save(unrelated, "operator")
        request = {"role": "source", "apply": True, "purge": False}
        identifier = "a" * 64
        self.command.side_effect = [identifier, json.dumps([{"Config": {"Labels": {}}}])]
        self.assertIn("outside Onboardrr", self.run_agent(zerobyte_retire, **request)["error"])
        self.assertEqual(self.archive.read_text(), "second")
        self.assertTrue(temporary.exists())

        owned = {"Config": {"Labels": {zerobyte_sources.LABEL: "c" * 64}}}
        self.command.side_effect = [identifier, json.dumps([owned]), "", "", ""]
        self.assertTrue(self.run_agent(zerobyte_retire, **request)["collector"])
        self.assertFalse(self.run_agent(zerobyte_retire, **request)["collector"])
        self.assertEqual(self.retained.read_text(), "first")
        self.assertCountEqual([p.read_text() for p in self.retained.parent.glob("critical*.tar")], ["first", "second"])
        self.assertFalse(temporary.exists())
        self.run_agent(zerobyte_retire, role="source", apply=True, purge=True)
        self.assertFalse(self.retained.parent.exists())
        self.assertEqual(unrelated.read_text(), "operator")
        removed = [entry.args[0] for entry in self.command.call_args_list if entry.args[0][1] == "rm"]
        self.assertEqual(removed, [["docker", "rm", "-f", identifier]])

    def test_retirement_requires_explicit_boolean_flags_before_touching_an_archive(self):
        self.command.return_value = ""
        for apply, purge in (("false", True), (True, "false")):
            with self.subTest(apply=apply, purge=purge):
                self.save(self.archive, "retain")
                report = self.run_agent(zerobyte_retire, role="source", apply=apply, purge=purge)
                self.assertIn("error", report)
                self.assertEqual(self.archive.read_text(), "retain")
        self.command.assert_not_called()

    def test_archive_removed_during_purge_is_absent_and_an_unrelated_file_survives(self):
        unrelated = self.archive.with_name("operator.tar")
        self.save(unrelated, "operator")
        self.save(self.archive, "current")
        self.save(self.retained, "retained")
        self.command.return_value = ""
        lstat = Path.lstat

        def concurrent_purge(path):
            if path == self.archive and self.command.called:
                path.unlink(missing_ok=True)
            return lstat(path)

        with patch.object(Path, "lstat", concurrent_purge):
            report = self.run_agent(zerobyte_retire, role="source", apply=True, purge=True)
        self.assertNotIn("error", report)
        self.assertFalse(self.archive.exists() or self.retained.exists())
        self.assertEqual(unrelated.read_text(), "operator")

    def test_disappearing_retention_directory_blocks_key_removal_and_can_be_retried(self):
        self.save(self.archive, "retain")
        self.save(self.keys / "id", "fixture")
        self.command.side_effect = ["ssh-ed25519 YWJj", "", "ssh-ed25519 YWJj", ""]
        mkdir = Path.mkdir

        def race(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            if path == self.retained.parent:
                path.rmdir()

        with patch.object(Path, "mkdir", race):
            result = self.run_agent(zerobyte_retire, role="hub", apply=True, purge=False)
        self.assertIn("error", result)
        self.assertEqual(self.archive.read_text(), "retain")
        self.assertTrue((self.keys / "id").exists())
        self.run_agent(zerobyte_retire, role="hub", apply=True, purge=False)
        self.assertEqual(self.retained.read_text(), "retain")
        self.assertFalse(self.keys.exists())

    @patch.dict(os.environ, {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "tcp://example.invalid:2375"}, clear=True)
    def test_only_the_local_engine_can_retire_a_collector(self):
        row = {"Config": {"Labels": {zerobyte_sources.LABEL: "c" * 64}}}
        self.command.side_effect = ["a" * 64, json.dumps([row]), ""]
        result = self.run_agent(zerobyte_retire, role="source", apply=True, purge=False)
        self.assertTrue(result["collector"])
        for call in self.command.call_args_list:
            env = call.kwargs.get("env", os.environ)
            self.assertNotIn("DOCKER_CONTEXT", env)
            self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")

    def test_hub_rejects_a_non_ed25519_identity_before_removing_the_key(self):
        self.save(self.keys / "id", "fixture")
        self.command.return_value = "ssh-rsa YWJj"
        report = self.run_agent(zerobyte_retire, role="hub", apply=True, purge=True)
        self.assertIn("public key", report["error"])
        self.assertTrue((self.keys / "id").exists())

    def test_failed_docker_inventory_does_not_remove_or_disclose_the_archive(self):
        self.save(self.archive, "previous")
        self.command.side_effect = subprocess.TimeoutExpired(["docker", "private-argument"], 45)
        for module, request in ((zerobyte_retire, {"role": "source", "purge": True}),
                                (zerobyte_sources, {"catalog": {}})):
            result = self.run_agent(module, apply=True, **request)
            self.assertIn("Docker", result["error"])
            self.assertNotIn("private-argument", str(result))
        self.assertEqual(self.archive.read_text(), "previous")

    def test_missing_inventory_or_unverifiable_hub_copy_never_schedules_a_new_exporter(self):
        self.command.return_value = ""
        self.assertEqual(self.run_agent(zerobyte_sources, apply=True, catalog={})["sources"], [])
        self.assertFalse(self.run_agent(zerobyte_sources, check_copy=["periphery-data"])["standard_only"])
        self.assertTrue(all(call.args[0][1] == "ps" for call in self.command.call_args_list))

    def test_exporter_mounts_the_approved_role_files_and_local_data_without_environment_or_database(self):
        config = self.home / ".config/docker/openbao/config"
        keys = self.home / ".config/onboardrr/periphery/keys"
        for directory in (config, keys):
            directory.mkdir(parents=True)
        settings = self.home / ".config/onboardrr/platform"
        manifest = self.home / ".docker/compose/compose.lab-authentik-writer.yml"
        asset = settings / "assets/authentik-writer.cfg"
        self.save(settings / "lab-authentik-writer.env", 'ONBOARDRR_TOPOLOGY="authentik-writer"\nPRIVATE=fixture')
        self.save(manifest, "services: {}\n")
        self.save(asset, "fixture configuration")
        catalog = {"authentik-writer": {"projects": {"lab-authentik-writer": hashlib.sha256(manifest.read_bytes()).hexdigest()},
                                        "assets": {asset.name: hashlib.sha256(asset.read_bytes()).hexdigest()}, "services": {}}}
        containers = {
            "komodo-agent": {"Image": "test", "Config": {"Env": ["PERIPHERY_ROOT_DIRECTORY=/data"]}, "Mounts": [
                {"Type": "volume", "Name": "lab_periphery_data", "Destination": "/data"},
                {"Type": "bind", "Source": str(keys), "Destination": "/config/keys"}]},
            "komodo": {"Image": "test", "Mounts": [
                {"Type": "volume", "Name": "lab_komodo_keys", "Destination": "/config/keys"}]},
            "openbao": {"Mounts": [{"Type": "bind", "Source": str(config), "Destination": "/openbao/config"},
                                   {"Type": "bind", "Source": "/live-database", "Destination": "/openbao/data"}]},
        }

        def docker(args, **_kwargs):
            if args[1] == "ps":
                name = args[-1].removeprefix("name=^/").removesuffix("$")
                return name if name in containers else ""
            if args[1] == "inspect":
                return json.dumps([containers[args[-1]]])
            if args[1] == "volume":
                return json.dumps([{"Driver": "local", "Options": None}])
            self.assertEqual(args[1], "run")
            inputs = [arg for arg in args if arg.startswith("type=") and "dst=/export" not in arg]
            self.assertEqual(len(inputs), 6)
            self.assertTrue(all(arg.endswith(",readonly") for arg in inputs))
            self.assertNotIn(".env", str(inputs))
            self.assertNotIn("live-database", str(inputs))
            self.assertIn(f"type=bind,src={manifest},dst=/inputs/{manifest.name},readonly", inputs)
            self.assertIn(f"type=bind,src={asset},dst=/inputs/{asset.name},readonly", inputs)
            if "--rm" in args:
                marker = tarfile.TarInfo(".onboardrr/exported-at")
                marker.size = 11
                with tarfile.open(self.archive, "w") as archive:
                    archive.addfile(marker, io.BytesIO(f"{int(time.time())}\n".encode()))
                self.archive.chmod(0o600)
            return ""

        self.command.side_effect = docker
        report = self.run_agent(zerobyte_sources, apply=True, catalog=catalog)
        self.assertEqual(report["source_archive_status"], "fresh")
        self.assertCountEqual(report["sources"], ["periphery-data", "periphery-keys", "komodo-keys", "openbao-config",
                                                 f".onboardrr/platform/{manifest.name}", f".onboardrr/platform/{asset.name}"])
        self.assertNotIn("PRIVATE", str(report))
        runs = [call.args[0][2] for call in self.command.call_args_list if call.args[0][1] == "run"]
        self.assertEqual(runs, ["--rm", "--detach"])

    def test_nonlocal_wrong_or_missing_periphery_data_is_never_exported(self):
        volume = {"Type": "volume", "Name": "lab_periphery_data", "Destination": "/data"}
        for mounts, options in (([{**volume, "Name": "other_periphery_data"}], None),
                                ([volume], {"type": "nfs"}), ([], None), ([{**volume, "Type": "bind"}], None)):
            agent = {"Image": "test", "Config": {"Env": ["PERIPHERY_ROOT_DIRECTORY=/data"]}, "Mounts": mounts}
            self.command.side_effect = ["agent", json.dumps([agent]), json.dumps([{"Driver": "local", "Options": options}])]
            with self.subTest(mounts=mounts, options=options):
                result = self.run_agent(zerobyte_sources, catalog={}, apply=True)
                self.assertIn("error", result)
        self.assertFalse(any(call.args[0][1] == "run" for call in self.command.call_args_list))
        self.assertFalse(self.archive.exists())
