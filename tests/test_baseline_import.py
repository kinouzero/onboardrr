"""Reapply migrated Compose services without replacing a host's installed integrations."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import yaml

from onboardrr import baseline
from onboardrr.compose_templates import core_periphery_template
from onboardrr.inventory import PROFILE, SERVER_PROFILE, Inventory


class ImportedBaselineTest(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "inventory.sqlite3"
        inventory = Inventory(self.database)
        self.primary = inventory.add("zero", "zero.local", "operator", 22, SERVER_PROFILE)
        self.secondary = inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "zero.local"}))
        for operation in ("load_public_key", "agent_identity", "connect"):
            self.enterContext(patch.object(baseline.ssh, operation))
        self.remote = self.enterContext(patch.object(baseline.ssh, "script"))
        self.resolve = self.enterContext(patch.object(baseline, "resolve_deployment_images", return_value={}))
        self.enterContext(patch.object(baseline, "target_architecture", return_value="arm64"))
        self.values = self.enterContext(patch.object(baseline, "baseline_values", return_value={}))
        self.transport = self.enterContext(patch.object(baseline, "kuma_tcp_values"))
        self.enterContext(patch.object(baseline, "stored_host_ipv4", return_value="192.0.2.1"))
        self.hosts = self.enterContext(patch.object(baseline, "configured_openbao"))

    def manifest(self, *, primary=False):
        model = core_periphery_template("2.4.0")
        model["name"] = "baseline"
        model["networks"] = {"default": {"external": True, "name": "lan"}, "tls": {"external": True}}
        model["configs"] = {"filter": {"content": "local filter"}}
        socket = "zero-docker-beszel-api" if primary else "beszel_socket"
        model["volumes"][socket] = {"external": True, "name": socket if primary else "monitoring_beszel_socket"}
        services = model["services"]
        services.update({
            "docker-api": {"image": "example/docker:1", "networks": ["tls"], "configs": ["filter"],
                           "labels": {"kuma.__docker": "local-filter", "docker.stack": "baseline"}},
            "newt": {"image": "fosrl/pangolin-cli:1.0.0", "command": ["newt"],
                     "environment": {"NEWT_SECRET": "${NEWT_SECRET}"}},
            "node-exporter": {"image": "example/exporter:1"},
            "openbao-agent-compose": {"image": "example/agent:1"},
            "beszel-agent": {"image": "example/beszel:1", "volumes": [
                {"type": "volume", "source": socket, "target": "/run/docker-monitor", "read_only": True}]},
        })
        if primary:
            services["docker-api"]["volumes"] = [f"{socket}:/run/docker-monitor"]
            services["openbao-agent-komodo"] = {"image": "example/agent:1"}
        else:
            services["beszel-proxy"] = {"image": "example/proxy:1", "volumes": ["beszel_socket:/run/beszel"]}
            services["glances-agent"] = {"image": "example/glances:1", "configs": [{"source": "glances-agent"}]}
            model["configs"]["glances-agent"] = {"content": "host configuration"}
        model[baseline.PRESERVE_SERVICES] = list(services)
        return model

    def plan(self, model, kinds, *, device=None, **options):
        snapshot = {"compose": yaml.safe_dump(model), "agents": {}, "conflicts": []}
        self.remote.side_effect = [json.dumps(snapshot), '{"status":"preview"}']
        baseline.deploy_baseline(self.database, device or self.secondary, kinds, "test.pub", None, **options)
        return json.loads(self.remote.call_args.args[2])

    def test_complete_partial_and_agent_runs_keep_images_volumes_labels_and_private_settings(self):
        for primary, device in ((True, self.primary), (False, self.secondary)):
            model = self.manifest(primary=primary)
            for kinds in (("docker", "monitoring", "network"), ("network",), ("monitoring",), ()):
                with self.subTest(host=device["name"], kinds=kinds):
                    request = self.plan(model, kinds, device=device, apply=True, core_version="2.5.0")
                    self.assertEqual(request["compose"], yaml.safe_dump(model))
                    self.assertIn("NEWT_SECRET", request["required"])
                    self.assertEqual(request["baseline_values"], {})
                    expected = baseline.AGENTS | {name for kind in kinds for name in baseline.SERVICES[kind]}
                    self.assertEqual(set(request["baseline_selected"]), expected & model["services"].keys())
        self.values.assert_not_called()
        self.resolve.assert_not_called()
        self.hosts.assert_not_called()
        self.transport.assert_not_called()

    def test_mixed_install_uses_generic_values_only_for_unprotected_services(self):
        model = self.manifest()
        model[baseline.PRESERVE_SERVICES].remove("node-exporter")
        self.values.return_value = {"NODE_EXPORTER_PORT": "9100"}
        request = self.plan(model, ("monitoring",), apply=False)
        proposed = yaml.safe_load(request["compose"])
        self.assertEqual(set(self.resolve.call_args.args[0]["services"]), {"node-exporter"})
        self.assertEqual(request["baseline_values"], self.values.return_value)
        self.values.assert_called_once_with(self.secondary, {"node-exporter"})
        for name in model[baseline.PRESERVE_SERVICES]:
            self.assertEqual(proposed["services"][name], model["services"][name])
        for field in ("configs", "networks", "volumes"):
            self.assertEqual(proposed[field], model[field])

    def test_only_the_shared_beszel_mount_can_replace_the_local_proxy(self):
        model = self.manifest(primary=True)
        agent = model["services"]["beszel-agent"]
        for source in ("zero-docker-beszel-api", "some-other-socket"):
            agent["volumes"] = [f"{source}:/run/docker-monitor:ro"]
            request = self.plan(model, ("monitoring",), device=self.primary, apply=False)
            self.assertEqual("beszel-proxy" in request["baseline_selected"], source == "some-other-socket")

    def test_targeted_removal_releases_only_removed_definitions_and_keeps_shared_dependencies(self):
        model = self.manifest(primary=True)
        result = self.plan(model, ("monitoring",), device=self.primary, remove=True, apply=True)
        retained = yaml.safe_load(result["compose"])
        self.assertEqual(set(retained[baseline.PRESERVE_SERVICES]), retained["services"].keys())
        self.assertEqual(retained["volumes"], model["volumes"])
        self.assertEqual(retained["services"]["docker-api"], model["services"]["docker-api"])
        self.assertNotIn("beszel-agent", retained["services"])
        self.assertIsNone(self.plan(retained, (), device=self.primary, remove=True, apply=True)["compose"])

    def test_removing_periphery_does_not_leave_a_stale_preservation_entry(self):
        model = self.manifest()
        remote = Mock(side_effect=[
            {"manifests": {"baseline": yaml.safe_dump(model)}, "container": None, "digests": {}},
            {"status": "removed"},
        ])
        baseline.remove_periphery(remote, "lab", True)
        retained = yaml.safe_load(remote.call_args.kwargs["compose"])
        self.assertEqual(baseline.preserved_services(retained), model["services"].keys() - {"komodo-agent"})

    def test_reject_stale_duplicate_or_malformed_preservation_entries_before_apply(self):
        for marker in ("newt", ["missing"], ["newt", "newt"], [[]]):
            model = self.manifest()
            model[baseline.PRESERVE_SERVICES] = marker
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "preserve-services"):
                self.plan(model, ("network",), apply=True)
            self.assertEqual(self.remote.call_count, 1)
            self.remote.reset_mock()
