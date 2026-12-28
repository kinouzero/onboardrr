"""Retire local Periphery without stopping unrelated services or touching storage."""

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import yaml

from onboardrr import baseline
from onboardrr.compose_templates import periphery_template, resolve_values
from onboardrr.inventory import NAS_PROFILE, PROFILE
from onboardrr.platform_stacks import platform_compose
from onboardrr.remote import platform_stack as worker


class LocalPeripheryRetirementTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / ".docker/compose"
        self.folder.mkdir(parents=True)
        self.target = self.folder / "compose.baseline.yml"
        self.standalone = self.folder / "compose.komodo.yml"
        self.settings = self.home / ".config/onboardrr/platform/baseline.env"
        self.settings.parent.mkdir(parents=True)
        worker.atomic_file(self.settings, 'HOSTNAME="lab"\n')
        self.device = {"name": "lab", "id": "device", "profile": PROFILE}
        self.agent = resolve_values(periphery_template(), {"HOSTNAME": "lab", "KOMODO_VERSION": "2.3.4"})
        self.model = {**self.agent, "name": "baseline", "services": {
            **self.agent["services"], "openbao-agent-compose": {"image": "openbao:2.7.2"},
            "openbao-agent-komodo": {"image": "openbao:2.7.2"}, "newt": {"image": "newt:1.0.0"},
        }}
        worker.atomic_file(self.target, platform_compose(self.model))
        self.container = {
            "Name": "/komodo-agent", "Id": "a" * 64,
            "Config": {
                "Image": self.agent["services"]["komodo-agent"]["image"],
                "Env": ["PERIPHERY_CONNECT_AS=lab", "PERIPHERY_ROOT_DIRECTORY=/data"],
                "Labels": {
                    "com.docker.compose.project": "baseline", "com.docker.compose.service": "komodo-agent",
                    "com.docker.compose.project.config_files": str(self.target),
                },
            },
            "Mounts": [{"Type": "volume", "Name": "lab_periphery_data", "Destination": "/data"}],
        }
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(worker, "compose_cli", return_value=["docker", "compose"]))
        self.enterContext(patch.object(worker.subprocess, "check_output", side_effect=self.inspect))
        self.runner = self.enterContext(patch.object(worker.subprocess, "run", side_effect=self.remove))
        self.enterContext(patch.object(baseline.ssh, "load_public_key"))
        self.enterContext(patch.object(baseline.ssh, "agent_identity", return_value=nullcontext()))
        self.enterContext(patch.object(baseline.ssh, "connect", return_value=nullcontext()))
        self.enterContext(patch.object(baseline.ssh, "script", side_effect=self.dispatch))

    def inspect(self, command, **options):
        if command[1] == "ps":
            return self.container["Id"] if self.container else ""
        self.assertEqual(command[1:], ["inspect", "--type", "container", self.container["Id"]])
        return json.dumps([self.container])

    def remove(self, command, **options):
        self.assertEqual(options["env"]["DOCKER_HOST"], "unix:///var/run/docker.sock")
        self.assertEqual(command, ["docker", "rm", "--force", self.container["Id"]])
        self.container = None

    def dispatch(self, client, script, payload, **options):
        self.assertEqual(script, "platform_stack.py")
        self.assertEqual(options["entware"], self.device["profile"] == NAS_PROFILE)
        return json.dumps(worker.deploy(json.loads(payload)))

    def retire(self, apply=True):
        return baseline.deploy_baseline(self.home / "db", self.device, ("periphery",), "fixture.pub",
                                        "fixture_hosts", remove=True, apply=apply)

    def test_preview_removal_and_retry_preserve_other_services_settings_and_volumes(self):
        before = self.target.read_text()
        self.assertEqual(self.retire(False)["status"], "preview")
        self.runner.assert_not_called()
        self.assertEqual(self.target.read_text(), before)
        self.assertEqual(self.retire()["status"], "removed")
        expected = yaml.safe_load(before)
        del expected["services"]["komodo-agent"]
        self.assertEqual(yaml.safe_load(self.target.read_text()), expected)
        self.assertEqual(self.settings.read_text(), 'HOSTNAME="lab"\n')
        self.assertEqual(self.retire()["status"], "absent")
        self.runner.assert_called_once()

    def test_nas_removes_standalone_agent_and_keeps_unrelated_baseline(self):
        self.device["profile"] = NAS_PROFILE
        self.container["Config"]["Labels"].update({
            "com.docker.compose.project": "komodo",
            "com.docker.compose.project.config_files": str(self.standalone),
        })
        worker.atomic_file(self.standalone, json.dumps(self.agent))
        self.model["services"].pop("komodo-agent")
        before = platform_compose(self.model)
        worker.atomic_file(self.target, before)
        self.assertEqual(self.retire()["project"], "komodo")
        self.assertFalse(self.standalone.exists())
        self.assertEqual(self.target.read_text(), before)
        self.assertTrue(self.settings.exists())

    def test_interrupted_removal_completes_manifest_cleanup(self):
        self.container = None
        self.assertEqual(self.retire()["status"], "removed")
        self.assertNotIn("komodo-agent", yaml.safe_load(self.target.read_text())["services"])
        self.runner.assert_not_called()

    def test_conflicting_manifests_and_foreign_volume_are_preserved(self):
        before = self.target.read_bytes()
        worker.atomic_file(self.standalone, json.dumps(self.agent))
        with self.assertRaisesRegex(ValueError, "single local"):
            self.retire()
        self.standalone.unlink()
        self.container["Mounts"][0]["Name"] = "elsewhere_periphery_data"
        with self.assertRaisesRegex(ValueError, "local project"):
            self.retire()
        self.assertEqual(self.target.read_bytes(), before)
        self.runner.assert_not_called()

    def test_legacy_deployment_requires_separate_ownership_check(self):
        self.container["Config"]["Labels"].update({
            "com.docker.compose.project": "komodo",
            "com.docker.compose.project.config_files": str(self.folder / "lab/docker-compose.komodo.yml"),
        })
        result = self.retire()
        self.assertTrue(result["legacy_periphery"])
        self.assertEqual(result["status"], "blocked")
        self.runner.assert_not_called()

    def test_replaced_container_is_never_removed_by_name(self):
        def replace(**fields):
            response = worker.deploy({"name": "lab", "stack": "baseline", **fields})
            self.container["Id"] = "b" * 64
            return response

        with self.assertRaisesRegex(ValueError, "changed"):
            baseline.remove_periphery(replace, "lab", True)
        self.runner.assert_not_called()

    def test_failed_postcondition_preserves_the_manifest(self):
        before = self.target.read_bytes()
        self.runner.side_effect = None
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.retire()
        self.assertEqual(self.target.read_bytes(), before)
