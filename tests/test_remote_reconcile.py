import io
import json
import os
import runpy
import unittest
from base64 import b64encode
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from onboardrr.compose_templates import periphery_template, resolve_values
from onboardrr.remote import reconcile


class OutboundRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.folder = self.home / ".docker/compose"
        self.manifest = self.folder / "compose.komodo.yml"
        self.key = self.home / ".config/onboardrr/periphery/keys/periphery.key"
        self.request = {
            "device": "lab", "device_id": "lab-id", "local_mode": True,
            "compose": resolve_values(periphery_template(), {
                "HOSTNAME": "lab", "KOMODO_VERSION": "2.4.0", "URL_KOMODO": "https://example.org",
                "PERIPHERY_CORE_PUBLIC_KEYS": "fixture",
            }),
        }
        self.service = self.request["compose"]["services"]["komodo-agent"]
        self.running = False
        self.containers = ""
        self.network = ""
        self.owner = "lab-id"
        self.network_type = "bridge local"
        self.root = "/share/docker/komodo/data/lab"
        self.volume = {"Driver": "local", "Options": None}
        self.environment = {**self.service["environment"], "PERIPHERY_ROOT_DIRECTORY": self.root}
        self.labels = {
            "com.docker.compose.project": "baseline", "com.docker.compose.service": "komodo-agent",
            "com.docker.compose.project.config_files": str(self.folder / "compose.baseline.yml"),
        }
        self.generated = 0
        self.enterContext(patch.object(reconcile.subprocess, "check_output", side_effect=self.probe))
        self.start = self.enterContext(patch.object(reconcile.subprocess, "run", side_effect=self.launch))

    def probe(self, argv, **kwargs):
        if argv[0] == "openssl":
            if argv[1] == "genpkey":
                self.generated += 1
                return b"fixture-private"
            self.assertEqual(Path(argv[argv.index("-in") + 1]), self.key)
            return b"fixture-public"
        self.assertEqual(argv[0], "docker")
        if argv[1] == "ps":
            return self.containers
        if argv[1] == "network":
            if argv[2] == "create":
                self.network = "a" * 64
            if argv[2] == "inspect":
                return self.network_type if "Driver" in argv[-2] else self.owner
            return self.network
        if argv[1] == "volume":
            return json.dumps([self.volume])
        if argv[1] == "inspect":
            return {
                "{{json .Mounts}}": json.dumps([
                    {"Type": "volume", "Name": getattr(self, "volume_name", "lab_periphery_data"), "Destination": self.root},
                    {"Type": "bind", "Source": str(getattr(self, "key_source", self.key.parent)),
                     "Destination": "/config/keys"},
                ]),
                "{{json .Config.Labels}}": json.dumps(self.labels),
                "{{.Config.Image}}": self.service["image"],
                "{{json .HostConfig.PortBindings}}": "{}",
                "{{json .Config.Env}}": json.dumps([f"{key}={value}" for key, value in self.environment.items()]),
                "{{.State.Running}}": json.dumps(self.running),
            }[argv[3]]
        self.assertIn("version", argv)
        return "2.4.0"

    def launch(self, argv, **kwargs):
        self.running = True

    def recover(self, action, **kwargs):
        return reconcile.recover_outbound({**self.request, "action": action, **kwargs})

    def test_local_bootstrap_resolves_volume_before_start_and_pins_staged_identity(self):
        self.assertIsNone(self.recover("inspect")["public_key"])
        self.assertFalse(self.manifest.exists())
        staged = self.recover("stage")
        self.assertEqual(self.recover("stage"), staged)
        self.assertEqual(self.generated, 1)
        self.assertEqual(staged["owned_network"], self.network)
        model = json.loads(self.manifest.read_text())
        service = model["services"]["komodo-agent"]
        mount, = [item for item in service["volumes"] if isinstance(item, dict) and item["type"] == "volume"]
        self.assertEqual(model["volumes"][mount["source"]]["name"], "lab_periphery_data")
        self.assertEqual(mount["target"], self.root)
        self.assertEqual(service["environment"]["PERIPHERY_ROOT_DIRECTORY"], mount["target"])
        with self.assertRaisesRegex(ValueError, "changed before startup"):
            self.recover("start", agent_public_key="different")
        self.start.assert_not_called()
        self.assertTrue(self.recover("start", agent_public_key=staged["public_key"])["running"])
        self.assertEqual(self.start.call_args.args[0], ["docker", "compose", "-f", str(self.manifest), "up", "-d"])

    @patch.dict(os.environ, {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "tcp://example.invalid:2375",
                             "COMPOSE_PROJECT_NAME": "other", "COMPOSE_REMOVE_ORPHANS": "true"}, clear=True)
    def test_docker_probes_and_start_are_pinned_to_the_host_engine(self):
        staged = self.recover("stage")
        self.recover("start", agent_public_key=staged["public_key"])
        probes = [call for call in reconcile.subprocess.check_output.call_args_list if call.args[0][0] == "docker"]
        self.assertTrue(probes)
        for call in [*probes, self.start.call_args]:
            env = call.kwargs.get("env", os.environ)
            self.assertEqual(env.get("DOCKER_HOST"), "unix:///var/run/docker.sock")
            self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertEqual(self.start.call_args.kwargs["env"]["COMPOSE_REMOVE_ORPHANS"], "false")
        self.assertNotIn("COMPOSE_PROJECT_NAME", self.start.call_args.kwargs["env"])

    def test_interrupted_stage_repairs_only_the_managed_unresolved_volume_target(self):
        staged = self.recover("stage")
        model = json.loads(self.manifest.read_text())
        agent = model["services"]["komodo-agent"]
        mount, = [item for item in agent["volumes"] if isinstance(item, dict) and item["type"] == "volume"]
        mount["target"] = "${KOMODO_PERIPHERY_ROOT_DIRECTORY}"
        agent["labels"]["operator"] = "preserve"
        self.manifest.write_text(json.dumps(model))
        self.recover("inspect")
        self.assertEqual(json.loads(self.manifest.read_text()), model)
        with self.assertRaisesRegex(ValueError, "stage"):
            self.recover("start", agent_public_key=staged["public_key"])
        self.start.assert_not_called()
        self.assertEqual(self.recover("stage"), staged)
        mount["target"] = self.root
        self.assertEqual(json.loads(self.manifest.read_text()), model)
        mount["target"] = "/other/data"
        self.manifest.write_text(json.dumps(model))
        with self.assertRaisesRegex(ValueError, "differs"):
            self.recover("stage")
        self.assertEqual(json.loads(self.manifest.read_text()), model)

    def install_baseline(self):
        self.folder.mkdir(parents=True)
        (self.folder / "compose.baseline.yml").write_text("services: {}\n")
        self.key = self.home / ".config/docker/komodo-periphery-keys/periphery.key"
        self.key.parent.mkdir(parents=True)
        self.key.write_bytes(b"fixture")
        self.key.chmod(0o600)
        self.containers, self.network, self.owner = "agent-id", "b" * 64, "another-device"

    def test_recovers_the_existing_agent_without_claiming_a_shared_network_or_rewriting_keys(self):
        self.install_baseline()
        staged = self.recover("stage", nas=True, local_storage=False)
        self.assertIsNone(staged["owned_network"])
        self.assertEqual(staged["public_key"], b64encode(b"fixture-public").decode())
        self.assertEqual(self.generated, 0)
        for _ in range(2):
            self.assertTrue(self.recover("start", agent_public_key=staged["public_key"])["running"])
        self.assertEqual(self.start.call_count, 1)
        self.assertEqual(self.start.call_args.args[0], ["docker", "start", "agent-id"])
        self.assertEqual(self.key.read_bytes(), b"fixture")
        self.assertFalse(self.manifest.exists())

    def test_matching_manifest_cannot_authorize_starting_with_a_foreign_data_volume(self):
        staged = self.recover("stage")
        self.containers = "agent-id"
        self.labels.update({"com.docker.compose.project": "komodo",
                            "com.docker.compose.project.config_files": str(self.manifest)})
        self.volume_name = "unrelated_periphery_data"
        with self.assertRaisesRegex(ValueError, "data volume"):
            self.recover("start", agent_public_key=staged["public_key"])
        self.start.assert_not_called()
        self.volume_name = "lab_periphery_data"
        self.assertTrue(self.recover("start", agent_public_key=staged["public_key"])["running"])

    def test_recovery_refuses_foreign_or_inconsistent_runtime_state(self):
        self.install_baseline()
        for mapping, change, reason in (
            (self.volume, {"Options": {"type": "nfs"}}, "local Docker storage"),
            (self.labels, {"com.docker.compose.project": "foreign"}, "expected outbound"),
            (self.environment, {"PERIPHERY_CONNECT_AS": "other"}, "different outbound settings"),
        ):
            with self.subTest(reason=reason), patch.dict(mapping, change), self.assertRaisesRegex(ValueError, reason):
                self.recover("stage")
        self.network_type = "overlay swarm"
        with self.assertRaisesRegex(ValueError, "local bridge"):
            self.recover("stage")
        self.assertEqual(self.generated, 0)
        self.start.assert_not_called()

    def test_refuses_unsafe_workspace_or_readable_key_before_staging(self):
        self.folder.parent.mkdir()
        self.folder.symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Compose directory"):
            self.recover("stage")
        self.folder.unlink()
        self.key.parent.mkdir(parents=True)
        self.key.touch()
        self.key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "must be private"):
            self.recover("stage")
        self.assertFalse(self.manifest.exists())
        self.assertEqual(self.generated, 0)

    def test_primary_nas_local_recovery_rejects_a_workspace_link_to_an_unrelated_folder(self):
        elsewhere = self.home / "unrelated"
        elsewhere.mkdir()
        self.folder.parent.mkdir()
        self.folder.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Compose"):
            self.recover("stage", nas=True, local_storage=True)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertFalse(self.key.exists())
        self.assertFalse(self.network)

    def test_primary_nas_can_use_its_local_compose_share_without_mounting_network_storage(self):
        share = self.home / "local-share"
        share.mkdir()
        self.folder.parent.mkdir()
        self.folder.symlink_to(share, target_is_directory=True)
        resolve = Path.resolve

        def local_share(path, *args, **kwargs):
            return resolve(share if path == Path("/share/compose") else path, *args, **kwargs)

        with patch.object(Path, "resolve", local_share):
            staged = self.recover("stage", nas=True, local_storage=True)
            self.assertEqual(self.recover("stage", nas=True, local_storage=True), staged)
        self.assertTrue(self.folder.is_symlink())
        self.assertTrue((share / self.manifest.name).is_file())
        self.assertEqual(self.generated, 1)

    def test_primary_nas_rechecks_staged_storage_before_starting_a_legacy_deployment(self):
        share = self.home / "share"
        request = {"nas": True, "local_storage": True, "local_mode": False}
        self.service["volumes"] = ["${PERIPHERY_DATA_MOUNT}"]
        self.request["compose"].pop("volumes", None)
        with patch.object(reconcile, "nas_storage", partial(reconcile.nas_storage, share=share)):
            with self.assertRaisesRegex(ValueError, "local docker share"):
                self.recover("stage", **request)
            self.assertFalse(self.key.exists())
            share.mkdir()
            staged = self.recover("stage", **request)
            data = share / "komodo/data/lab"
            mount, = json.loads(self.manifest.read_text())["services"]["komodo-agent"]["volumes"]
            self.assertEqual(mount, {"type": "bind", "source": str(data), "target": str(data),
                                     "bind": {"create_host_path": False}})
            data.rmdir()
            with self.assertRaisesRegex(ValueError, "not been prepared"):
                self.recover("start", agent_public_key=staged["public_key"], **request)
        self.start.assert_not_called()
        self.assertFalse(data.exists())

    def test_secondary_nas_legacy_recovery_uses_the_verified_export_without_replacing_its_contents(self):
        share = self.home / "share"
        data = share / "komodo/data/lab"
        data.mkdir(parents=True)
        existing = data / "retained"
        existing.write_text("unchanged")
        request = {"nas": True, "local_storage": False, "local_mode": False, "nfs_source": "192.0.2.1:/lab"}
        self.service["volumes"] = ["${PERIPHERY_DATA_MOUNT}"]
        with (
            patch.object(reconcile, "nas_storage", partial(reconcile.nas_storage, share=share)),
            patch.object(Path, "read_text", return_value=f"192.0.2.1:/lab {data.resolve()} nfs4 rw 0 0\n"),
        ):
            self.recover("stage", **request)
        model = json.loads(self.manifest.read_text())
        mount, = model["services"]["komodo-agent"]["volumes"]
        self.assertEqual(mount["target"], str(data))
        self.assertTrue(mount["volume"]["nocopy"])
        self.assertEqual(model["volumes"][mount["source"]]["driver_opts"],
                         {"type": "nfs", "o": "addr=192.0.2.1,nfsvers=4,rw", "device": ":/lab"})
        self.assertEqual(existing.read_text(), "unchanged")

    def test_baseline_accepts_the_original_managed_key_directory(self):
        original = self.key
        self.install_baseline()
        original.parent.mkdir(parents=True)
        self.key.rename(original)
        self.key = original
        staged = self.recover("stage")
        self.assertEqual(staged["public_key"], b64encode(b"fixture-public").decode())
        self.assertEqual(self.key.read_bytes(), b"fixture")
        self.assertEqual(self.generated, 0)
        self.assertFalse(self.manifest.exists())

    def test_recovery_rejects_a_redirected_parent_of_the_baseline_key_directory(self):
        self.install_baseline()
        parent = self.key.parent.parent
        elsewhere = self.home / "other"
        parent.rename(elsewhere)
        parent.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "directory|key"):
            self.recover("stage")
        self.assertEqual(self.generated, 0)
        self.start.assert_not_called()

    def test_recovery_does_not_pair_a_leftover_key_when_the_container_uses_another_directory(self):
        self.install_baseline()
        self.key_source = self.home / "unrelated"
        self.key = self.home / ".config/onboardrr/periphery/keys/periphery.key"
        self.key.parent.mkdir(parents=True)
        self.key.write_bytes(b"old-fixture")
        self.key.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "key|deployment"):
            self.recover("stage")
        self.assertEqual(self.key.read_bytes(), b"old-fixture")
        self.assertEqual(self.generated, 0)
        self.start.assert_not_called()

    def test_refuses_ambiguous_networks_or_containers_before_writing_files(self):
        for field in ("containers", "network"):
            with (self.subTest(field=field), patch.object(self, field, "first second"),
                  self.assertRaisesRegex(ValueError, "Multiple containers|Several Docker networks")):
                self.recover("stage")
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.key.exists())

    def test_preserves_local_dns_and_restart_policy_but_refuses_a_different_image(self):
        self.recover("stage")
        model = json.loads(self.manifest.read_text())
        agent = model["services"]["komodo-agent"]
        agent.update(dns=["192.0.2.1"], restart="unless-stopped")
        self.manifest.write_text(json.dumps(model))
        self.recover("stage", docker_host_ip="192.0.2.12")
        updated = json.loads(self.manifest.read_text())["services"]["komodo-agent"]
        self.assertEqual(updated["dns"], agent["dns"])
        self.assertEqual(updated["restart"], "unless-stopped")
        agent["dns"] = []
        self.manifest.write_text(json.dumps(model))
        with self.assertRaisesRegex(ValueError, "DNS settings"):
            self.recover("stage")
        self.assertEqual(json.loads(self.manifest.read_text()), model)
        agent["dns"] = updated["dns"]
        agent["image"] = "foreign/example:1.0"
        self.manifest.write_text(json.dumps(model))
        with self.assertRaisesRegex(ValueError, "differs from the expected setup"):
            self.recover("stage")
        self.assertEqual(json.loads(self.manifest.read_text()), model)


class HostReadinessTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.request = {"device": "lab", "device_id": "lab-id", "periphery": False, "nfs_source": "nas:/lab"}

    def test_group_writable_directory_requires_a_private_operator_group(self):
        self.home.chmod(0o770)
        operator = SimpleNamespace(pw_name="operator", pw_gid=self.home.stat().st_gid)
        with (patch.object(reconcile.pwd, "getpwuid", return_value=operator),
              patch.object(reconcile.pwd, "getpwall", return_value=[operator]),
              patch.object(reconcile.grp, "getgrgid", return_value=SimpleNamespace(gr_mem=[])) as group):
            self.assertTrue(reconcile.operator_directory(self.home))
            group.return_value.gr_mem.append("other")
            self.assertFalse(reconcile.operator_directory(self.home))
            operator.pw_gid += 1
            group.reset_mock()
            self.assertFalse(reconcile.operator_directory(self.home))
            group.assert_not_called()
            self.home.chmod(0o777)
            self.assertFalse(reconcile.operator_directory(self.home))

    def test_worker_refuses_unsafe_recovery_and_malformed_mount_reports_without_echoing_input(self):
        for request, output, expected in (
            ({"action": "unknown"}, None, {"error": "Unsupported outbound recovery action."}),
            (self.request, "invalid-fixture", {"ready": False}),
            (self.request, "null", {"ready": False}),
            ({**self.request, "nas": True, "periphery": True, "local_storage": False,
              "device": "../fixture"}, None, {"error": "Invalid NAS device name."}),
        ):
            with (
                self.subTest(request=request, output=output),
                patch("sys.stdin", io.StringIO(json.dumps(request))),
                patch("subprocess.check_output", return_value=output) as probe,
                redirect_stdout(io.StringIO()) as reply,
            ):
                runpy.run_path(reconcile.__file__, run_name="__main__")
            self.assertEqual(json.loads(reply.getvalue()), expected)
            if output is None:
                probe.assert_not_called()

    def test_local_mode_verifies_cli_then_requires_exactly_one_managed_agent(self):
        request = {**self.request, "local_mode": True}
        with patch.object(reconcile, "output", side_effect=["29.0", "", "29.0", "5.0"]):
            self.assertFalse(reconcile.inspect(request)["ready"])
            self.assertTrue(reconcile.inspect(request)["ready"])
        path = str(self.home / ".docker/compose/compose.baseline.yml")
        for row, expected in (("", False), ("one\ntwo", False), ("unmanaged", False),
                              (f"agent\tkomodo-agent\tbaseline\t{path}", True),
                              (f"agent\tother\tbaseline\t{path}", False),
                              (f"agent\tkomodo-agent\tkomodo\t{path}", False),
                              ("agent\tkomodo-agent\tbaseline\t/other", False)):
            with self.subTest(row=row), patch.object(reconcile, "output", return_value=row) as docker:
                result = reconcile.inspect({**request, "periphery": True})
                docker.assert_called_once()
                self.assertEqual(result["ready"], expected)
                self.assertEqual(result.get("periphery_absent", False), not row)

    def test_legacy_linux_requires_active_and_persistent_mount_before_claiming_the_bridge(self):
        mount = json.dumps({"filesystems": [{"source": "nas:/lab", "fstype": "nfs4"}]})
        network = {"Name": "lab", "Id": "id", "Driver": "bridge", "Scope": "local",
                   "Labels": {"onboardrr.device-id": "lab-id"}}
        with patch.object(reconcile, "output", side_effect=[mount, '{"filesystems":[]}']):
            self.assertFalse(reconcile.inspect(self.request)["ready"])
        with patch.object(reconcile, "output", side_effect=[mount, mount, "29.0", "5.0", json.dumps([network])]):
            report = reconcile.inspect(self.request)
        self.assertTrue(report["ready"])
        self.assertEqual(report["owned_network"], "id")

    def test_primary_nas_creates_only_real_directories_and_secondary_checks_the_exact_export(self):
        share = self.home / "storage area"
        share.mkdir()
        data = reconcile.nas_storage(self.request, share=share, create=True)
        self.assertEqual(data, share / "komodo/data/lab")
        self.assertTrue(data.is_dir())
        request = {**self.request, "nas": True, "local_storage": False}
        target = str(data.resolve()).replace(" ", r"\040")
        mounts = f"nas:/lab {target} nfs4 rw 0 0\n"
        with (patch.object(reconcile, "nas_storage", return_value=data),
              patch.object(Path, "read_text", return_value=mounts),
              patch.object(reconcile, "output", side_effect=["29.0", "5.0"])):
            self.assertTrue(reconcile.inspect(request)["ready"])
            with self.assertRaisesRegex(ValueError, "primary NAS share"):
                reconcile.inspect({**request, "nfs_source": "nas:/other"})
        data.rmdir()
        data.symlink_to(share, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directory"):
            reconcile.nas_storage(self.request, share=share, create=True)

    def test_primary_nas_rejects_an_unrelated_compose_symlink_and_invalid_device(self):
        request = {**self.request, "nas": True, "local_storage": True}
        with self.assertRaisesRegex(ValueError, "Invalid NAS"):
            reconcile.nas_storage({**request, "device": "../other"}, share=self.home)
        compose = self.home / ".docker/compose"
        compose.parent.mkdir()
        compose.symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "outside its local share"):
            reconcile.check_nas_mounts(request, self.home)
