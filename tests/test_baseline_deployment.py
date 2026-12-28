"""Exercise baseline planning with the bundled templates and a disposable inventory."""

import hashlib
import json
import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import yaml

from onboardrr import baseline
from onboardrr.compose_templates import (
    core_periphery_template,
    openbao_agent_template,
    periphery_template,
)
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import PROFILE, Inventory


class BaselineDeploymentTest(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "inventory.sqlite3"
        self.device = Inventory(self.db).add("lab", "lab.local", "operator", 22, PROFILE)
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_DOCKER_API_PORT": "2380",
                                               "ONBOARDRR_MONITORING_HOST": "zero.local",
                                               "ONBOARDRR_PANGOLIN_URL": ""}))
        self.enterContext(patch.object(baseline.ssh, "load_public_key"))
        self.enterContext(patch.object(baseline.ssh, "agent_identity", return_value=nullcontext()))
        self.enterContext(patch.object(baseline.ssh, "connect", return_value=nullcontext()))
        self.remote = self.enterContext(patch.object(baseline.ssh, "script"))
        self.enterContext(patch.object(baseline, "stored_host_ipv4", return_value="192.168.1.55"))
        self.enterContext(patch.object(baseline, "target_architecture", return_value="arm64"))
        self.resolve = self.enterContext(patch.object(baseline, "resolve_deployment_images", return_value={}))
        self.bao = self.enterContext(patch.object(baseline, "configured_openbao"))
        self.newt = self.enterContext(patch.object(baseline, "configured_newt_openbao")).return_value
        self.newt.mount = "services"
        self.newt.fields_with_version.return_value = ({"ID": "fixture-id", "SECRET": "fixture-newt"}, 1)

    def plan(self, kinds=(), *, existing="", agents=None, conflicts=(), **options):
        state = {"compose": existing, "agents": agents or {}, "conflicts": conflicts}
        self.remote.side_effect = [json.dumps(state), '{"status":"preview"}']
        return baseline.deploy_baseline(self.db, self.device, kinds, "fixture.pub", None, apply=False, **options)

    def payload(self):
        return json.loads(self.remote.call_args.args[2])

    def test_partial_install_preserves_unselected_services_omitted_from_current_template(self):
        existing = {"name": "baseline", "services": {"node-exporter": {"image": "example/exporter:1.2.3"}}}
        template = baseline.load_template("baseline")
        del template["services"]["node-exporter"]
        with patch.object(baseline, "load_template", return_value=template):
            self.plan(("docker",), existing=yaml.safe_dump(existing))
        proposed = yaml.safe_load(self.payload()["compose"])
        self.assertIn("node-exporter", proposed["services"])
        self.assertEqual(proposed["services"]["node-exporter"]["image"], "example/exporter:1.2.3")

    def test_partial_removal_leaves_other_service_settings_unchanged(self):
        other = {"image": "example/newt:1", "restart": "on-failure"}
        existing = {"name": "baseline", "services": {"docker-api": {"image": "example/docker:1"}, "newt": other}}
        self.plan(("docker",), existing=yaml.safe_dump(existing), remove=True)
        self.assertEqual(yaml.safe_load(self.payload()["compose"])["services"], {"newt": other})

    def test_duplicate_agent_ownership_never_discards_the_installed_definition(self):
        original = {"name": "baseline", "services": {"openbao-agent-compose": {"image": "example/old:1"}}}
        standalone = yaml.safe_dump(openbao_agent_template())
        with self.assertRaisesRegex(ValueError, "openbao-agent-compose"):
            self.plan(existing=yaml.safe_dump(original), agents={"secrets": standalone})
        self.assertEqual(self.remote.call_count, 1)
        self.resolve.assert_not_called()

    def test_interrupted_migration_accepts_identical_copies_of_the_same_agent(self):
        agent = {"image": "example/agent:1", "volumes": ["/srv/agent:/agent:ro"]}
        services = {"openbao-agent-compose": agent}
        existing = yaml.safe_dump({"name": "baseline", "services": services})
        standalone = yaml.safe_dump({"name": "secrets", "services": {**services, "server": {"image": "server:2"}}})
        self.plan(existing=existing, agents={"secrets": standalone})
        payload = self.payload()
        proposed = yaml.safe_load(payload["compose"])
        self.assertEqual(proposed["services"]["openbao-agent-compose"]["image"], "example/agent:1")
        remaining = yaml.safe_load(payload["source_changes"]["secrets"]["compose"])
        self.assertEqual(remaining["services"], {"server": {"image": "server:2"}})

    def test_imported_explicit_writable_binds_are_hardened_without_changing_data(self):
        agent = {"volumes": ["/srv/keys:/config/keys:rw", "/var/run/docker.sock:/var/run/docker.sock:rw",
                             "/etc/localtime:/etc/localtime:rw", "data:/data:rw"]}
        baseline.harden_periphery(agent)
        keys, socket, localtime, data = agent["volumes"]
        self.assertEqual(keys, "/srv/keys:/config/keys:ro")
        self.assertTrue(socket["read_only"])
        self.assertFalse(socket["bind"]["create_host_path"])
        self.assertEqual(localtime, "/etc/localtime:/etc/localtime:ro")
        self.assertEqual(data, "data:/data:rw")

    def test_partial_network_install_keeps_monitoring_pin_and_separates_credentials(self):
        existing = "name: baseline\nservices:\n  node-exporter:\n    image: example/exporter:1.2.3\n"
        self.bao.return_value.read.return_value = ("https://gateway.example",)
        self.assertEqual(self.plan(("network",), existing=existing)["status"], "preview")
        request = self.payload()
        services = yaml.safe_load(request["compose"])["services"]
        self.assertEqual(request["baseline_selected"], ["newt"])
        self.assertEqual(services["node-exporter"]["image"], "example/exporter:1.2.3")
        self.assertEqual(set(self.resolve.call_args.args[0]["services"]), {"newt"})
        self.newt.fields_with_version.assert_called_once_with("pangolin/newt/lab", "ID", "SECRET")
        self.assertEqual(request["baseline_values"]["NEWT_SECRET"], "fixture-newt")
        self.assertEqual(request["baseline_values"]["HOST_IP"], "192.168.1.55")
        self.assertNotIn("fixture-newt", request["compose"])

    def test_only_absent_optional_monitoring_ports_receive_defaults(self):
        def read(path, field):
            if path == "beszel/AGENT_KEY":
                return ("fixture-beszel",)
            if path == "glances/PORT":
                return ("62019",)
            raise HttpStatusError("OpenBao", "read", 404)

        self.bao.return_value.read.side_effect = read
        self.plan(("monitoring",))
        values = self.payload()["baseline_values"]
        self.assertEqual((values["NODE_EXPORTER_PORT"], values["BESZEL_AGENT_PORT"]), ("9100", "45876"))
        self.assertEqual(values["GLANCES_PORT"], "62019")
        self.assertNotIn("fixture-beszel", self.payload()["compose"])
        self.bao.return_value.read.side_effect = HttpStatusError("OpenBao", "read", 403)
        with self.assertRaises(HttpStatusError):
            baseline.baseline_values(self.device, {"node-exporter"})
        with self.assertRaisesRegex(ValueError, "services/glances/PORT"):
            baseline.baseline_values(self.device, {"glances-agent"})
        self.bao.return_value.read.side_effect = HttpStatusError("OpenBao", "read", 404)
        with self.assertRaises(HttpStatusError):
            baseline.baseline_values(self.device, {"glances-agent"})

    def test_secondary_glances_agent_uses_the_local_docker_filter_and_an_inline_config(self):
        self.bao.return_value.read.side_effect = lambda path, field: ("fixture" if path == "beszel/AGENT_KEY" else "63001",)
        self.plan(("monitoring",))
        payload = self.payload()
        model = yaml.safe_load(payload["compose"])
        agent = model["services"]["glances-agent"]
        self.assertEqual(agent["environment"]["DOCKER_HOST"], "tcp://${HOST_IP}:${DOCKER_API_PORT}")
        self.assertNotIn("/var/run/docker.sock", str(agent))
        self.assertEqual(agent["configs"], [{"source": "glances-agent", "target": "/etc/glances/agent.conf"}])
        self.assertIn("webui_allowed_hosts=${HOST_IP}", model["configs"]["glances-agent"]["content"])
        self.assertIn("glances-agent", self.resolve.call_args.args[0]["services"])
        self.assertIn("glances-agent", payload["baseline_selected"])
        self.assertIn("GLANCES_PORT", payload["required"])
        self.assertNotIn("TZ", payload["required"])
        self.assertEqual(agent["labels"]["docker.stack"], "baseline")
        for manifest in (openbao_agent_template(), periphery_template(), core_periphery_template("2.4.0")):
            self.assertNotIn("configs", manifest)
            self.assertNotIn("glances-agent", manifest["services"])

    def test_monitoring_hub_keeps_its_own_listener_on_the_selected_host(self):
        with patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": ""}):
            self.assertNotIn("glances-agent", baseline.group_services({"name": "zero"}, "monitoring"))
        self.bao.return_value.read.side_effect = lambda path, field: ({
            "beszel/AGENT_KEY": "fixture", "beszel/AGENT_PORT": "45876", "node-exporter/PORT": "9100",
        }[path],)
        self.device["host"] = "192.0.2.41"
        for hub in ("lab", "lab.local", "Lab.Local.", self.device["host"]):
            with self.subTest(hub=hub), patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": hub}):
                self.plan(("monitoring",))
                payload = self.payload()
                model = yaml.safe_load(payload["compose"])
                self.assertIn("beszel-agent", model["services"])
                self.assertNotIn("glances-agent", model["services"])
                self.assertNotIn("configs", model)
                self.assertNotIn("GLANCES_PORT", payload["baseline_values"])

    def test_partial_install_preserves_glances_config_and_retirement_only_removes_unused_configs(self):
        shared = {"glances-agent": {"content": "custom"}, "other": {"content": "keep"}}
        model = {"name": "baseline", "configs": shared, "services": {
            "glances-agent": {"image": "example/glances:1", "configs": [{"source": "glances-agent"}]},
            "custom": {"image": "example/custom:2", "configs": ["other"]},
        }}
        self.plan(("docker",), existing=yaml.safe_dump(model))
        self.assertEqual(yaml.safe_load(self.payload()["compose"])["configs"], shared)
        self.plan(("monitoring",), existing=yaml.safe_dump(model), remove=True)
        self.assertEqual(yaml.safe_load(self.payload()["compose"])["configs"], {"other": shared["other"]})
        model["services"]["custom"]["configs"].append("glances-agent")
        self.plan(("monitoring",), existing=yaml.safe_dump(model), remove=True)
        self.assertEqual(yaml.safe_load(self.payload()["compose"])["configs"], shared)
        with self.assertRaisesRegex(ValueError, "conflicting Compose configs"):
            self.plan(("monitoring",), existing=yaml.safe_dump(model))

    def test_partial_install_rejects_malformed_or_undeclared_config_sources(self):
        for configs in (None, {}, [{"source": []}], ["missing"]):
            with self.subTest(configs=configs), self.assertRaisesRegex(ValueError, "Compose configs"):
                current = {"services": {"custom": {"image": "example:1", "configs": configs}}}
                self.plan(("docker",), existing=yaml.safe_dump(current))
        self.resolve.assert_not_called()

    def test_invalid_inputs_never_reach_the_deployment_worker(self):
        for port in ("65536", "0", "２", "9100\n", ""):
            with self.subTest(port=port):
                self.bao.return_value.read.return_value = (port,)
                with self.assertRaisesRegex(ValueError, "NODE_EXPORTER_PORT"):
                    baseline.baseline_values(self.device, {"node-exporter"})
        self.bao.return_value = None
        with self.assertRaisesRegex(ValueError, "OpenBao"):
            self.plan(("network",))
        self.assertEqual(self.remote.call_count, 1)

    def test_merge_agents_preserves_existing_keys_and_schedules_only_moved_source_changes(self):
        source = openbao_agent_template()
        source["services"]["openbao"] = {"image": "example/server:1"}
        original = yaml.safe_dump(source)
        self.plan(agents={"openbao": original}, core_version="2.4.0", require_agents=True)
        request = self.payload()
        model = yaml.safe_load(request["compose"])
        self.assertEqual(set(model["services"]), baseline.AGENTS)
        self.assertTrue(baseline.local_periphery_volume(model, "lab"))
        self.assertTrue(model["services"]["komodo-agent"]["image"].endswith(":2.4.0"))
        change = request["source_changes"]["openbao"]
        self.assertEqual(change["digest"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual(yaml.safe_load(change["compose"])["services"], {"openbao": {"image": "example/server:1"}})
        self.assertFalse(request["apply"])

    def test_conflicts_missing_agents_and_foreign_storage_block_before_version_resolution(self):
        self.assertEqual(self.plan()["status"], "skipped")
        missing = self.plan(require_agents=True)
        self.assertIn("openbao-agent-compose", missing["blockers"][0])
        conflict = self.plan(("network",), conflicts=["newt"])
        self.assertIn("newt", conflict["blockers"][0])
        foreign = core_periphery_template("2.4.0")
        foreign["volumes"]["periphery_data"]["name"] = "peer_periphery_data"
        rejected = self.plan(existing=yaml.safe_dump(foreign))
        self.assertIn("localize-storage", rejected["blockers"][0])
        self.resolve.assert_not_called()
        self.bao.assert_not_called()

    def test_removing_monitoring_keeps_periphery_data_and_drops_the_beszel_socket(self):
        current = core_periphery_template("2.4.0")
        current["name"] = "baseline"
        current["services"].update({name: {"image": "example/agent:1"} for name in baseline.SERVICES["monitoring"]})
        current["volumes"]["beszel_socket"] = {"driver": "local"}
        current["configs"] = {"glances-agent": {"content": "unused"}}
        self.plan(("monitoring",), existing=yaml.safe_dump(current), remove=True)
        retained = yaml.safe_load(self.payload()["compose"])
        self.assertEqual(set(retained["services"]), {"komodo-agent"})
        self.assertEqual(set(retained["volumes"]), {"periphery_data"})
        self.assertNotIn("configs", retained)
        self.plan(existing=yaml.safe_dump(current), remove=True)
        self.assertIsNone(self.payload()["compose"])
        self.resolve.assert_not_called()

    def test_import_cannot_disguise_a_network_volume_as_local_external_storage(self):
        source = core_periphery_template("2.4.0")
        source["volumes"]["periphery_data"]["driver_opts"] = {"type": "nfs", "device": ":/data"}
        with self.assertRaisesRegex(ValueError, "localize-storage"):
            self.plan(agents={"komodo": yaml.safe_dump(source)})
        self.assertEqual(self.remote.call_count, 1)
        self.resolve.assert_not_called()

    def test_core_upgrade_preserves_the_existing_external_volume(self):
        source = core_periphery_template("2.4.0")
        volume = {"external": True, "name": "lab_periphery_data"}
        source["volumes"]["periphery_data"] = volume
        self.plan(existing=yaml.safe_dump(source), core_version="2.4.1")
        planned = yaml.safe_load(self.payload()["compose"])
        self.assertEqual(planned["volumes"]["periphery_data"], volume)
        self.assertTrue(planned["services"]["komodo-agent"]["image"].endswith(":2.4.1"))

    @patch("onboardrr.linux.run_ssh_probe")
    def test_ip_sync_rejects_non_lan_addresses_and_propagates_worker_errors(self, probe):
        with self.assertRaises(ValueError):
            baseline.sync_baseline_ipv4(self.device, None, "8.8.8.8")
        probe.assert_not_called()
        probe.side_effect = [{"error": "Pending migration"}, {"updated": ["newt"]}]
        with self.assertRaisesRegex(ValueError, "Pending migration"):
            baseline.sync_baseline_ipv4(self.device, None, "192.168.1.89")
        result = baseline.sync_baseline_ipv4(self.device, None, "192.168.1.89")
        self.assertEqual(result["updated"], ["newt"])
        self.assertEqual(probe.call_args.kwargs["payload"], {"name": "lab", "stack": "baseline",
                                                            "sync_ip": "192.168.1.89"})

    def test_existing_malformed_baseline_never_reaches_deployment(self):
        for invalid in ("services: [", "services: []", "services:\n  node-exporter: invalid"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Compose manifest"):
                self.plan(("docker",), existing=invalid)
        self.resolve.assert_not_called()

    def test_undeclared_imported_volume_stops_before_touching_the_old_manifest(self):
        source = core_periphery_template("2.4.0")
        del source["volumes"]["periphery_data"]
        with self.assertRaisesRegex(ValueError, "volume"):
            self.plan(agents={"komodo": yaml.safe_dump(source)})
        self.assertEqual(self.remote.call_count, 1)
        self.resolve.assert_not_called()

    def test_import_rejects_malformed_volume_metadata_and_missing_or_ambiguous_data_mounts(self):
        source = core_periphery_template("2.4.0")
        source["volumes"]["periphery_data"] = "local"
        with self.assertRaisesRegex(ValueError, "volume definition"):
            self.plan(agents={"komodo": yaml.safe_dump(source)})
        for field in ("environment", "volumes", "duplicate", "short"):
            with self.subTest(field=field):
                source = core_periphery_template("2.4.0")
                agent = source["services"]["komodo-agent"]
                if field in {"duplicate", "short"}:
                    root = agent["environment"]["PERIPHERY_ROOT_DIRECTORY"]
                    agent["volumes"].append(f"/other:{root}:ro" if field == "short" else
                                            {"type": "bind", "source": "/other", "target": root})
                else:
                    del agent[field]
                result = self.plan(existing=yaml.safe_dump(source))
                self.assertEqual(result["status"], "blocked")
                self.assertIn("localize-storage", result["blockers"][0])
        self.resolve.assert_not_called()

    def test_edited_template_cannot_rename_the_project_or_omit_a_selected_service(self):
        for change in ("name", "missing"):
            model = baseline.load_template("baseline")
            if change == "name":
                model["name"] = "foreign"
            else:
                del model["services"]["docker-api"]
            with (self.subTest(change=change), patch.object(baseline, "load_template", return_value=model),
                  self.assertRaisesRegex(ValueError, "baseline template")):
                self.plan(("docker",))
        self.resolve.assert_not_called()

    def test_interrupted_periphery_removal_requires_a_matching_project_service_and_host(self):
        for field in ("project", "container", "host"):
            source = core_periphery_template("2.4.0")
            source["name"] = "other" if field == "project" else "baseline"
            agent = source["services"]["komodo-agent"]
            if field == "container":
                agent["container_name"] = "other"
            if field == "host":
                agent["environment"]["PERIPHERY_CONNECT_AS"] = "other"
            snapshot = {"manifests": {"baseline": yaml.safe_dump(source)}, "container": None, "digests": {}}
            remote = Mock(return_value=snapshot)
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, "Periphery"):
                    baseline.remove_periphery(remote, "lab", True)
                remote.assert_called_once_with(periphery=True, read=True)

    def test_core_periphery_without_an_outbound_identity_can_be_retired_after_interruption(self):
        source = {**core_periphery_template("2.4.0"), "name": "baseline"}
        remote = Mock(side_effect=[
            {"manifests": {"baseline": yaml.safe_dump(source)}, "container": None, "digests": {"baseline": "expected"}},
            {"status": "removed"},
        ])
        self.assertEqual(baseline.remove_periphery(remote, "lab", True)["status"], "removed")
        remote.assert_called_with(periphery=True, apply=True, project="baseline", compose=None,
                                  container=None, digests={"baseline": "expected"})

    def test_ambiguous_periphery_removal_is_refused_before_connecting(self):
        for kinds, remove in ((("periphery",), False), (("periphery", "network"), True)):
            with self.subTest(kinds=kinds), self.assertRaisesRegex(ValueError, "by itself"):
                self.plan(kinds, remove=remove)
        self.remote.assert_not_called()

    def test_standalone_agent_import_preserves_the_local_volume_and_normalizes_bridge_mode(self):
        source = core_periphery_template("2.4.0")
        source["services"]["komodo-agent"]["network_mode"] = "bridge"
        source["volumes"]["periphery_data"]["name"] = "lab_periphery_data"
        self.plan(agents={"komodo": yaml.safe_dump(source), "secrets": "services: {openbao: {image: backup:1}}"})
        request = self.payload()
        model = yaml.safe_load(request["compose"])
        self.assertNotIn("network_mode", model["services"]["komodo-agent"])
        self.assertEqual(model["volumes"]["periphery_data"], {"external": True, "name": "lab_periphery_data"})
        self.assertEqual(set(request["source_changes"]), {"komodo"})
        self.assertIsNone(request["source_changes"]["komodo"]["compose"])

    def test_outbound_periphery_does_not_inherit_the_core_agent_version(self):
        from onboardrr.compose_templates import periphery_template, resolve_values

        current = resolve_values(periphery_template(), {"HOSTNAME": "lab", "KOMODO_VERSION": "2.4.0"})
        self.plan(agents={"komodo": yaml.safe_dump(current)}, core_version="2.4.1")
        definition = yaml.safe_load(self.payload()["compose"])["services"]["komodo-agent"]
        self.assertTrue(definition["image"].endswith(":2.4.0"))
        self.assertNotIn("PERIPHERY_PASSKEYS", definition["environment"])

    def test_unsafe_agent_options_block_import_before_version_resolution(self):
        for settings in (
            {"volumes": ["/var/run/docker.sock:/var/run/docker.sock:invalid"]},
            {"volumes": [{"type": "bind", "target": "/config/keys", "bind": "invalid"}]},
            {"volumes": [], "cap_drop": "ALL"},
            {"volumes": [], "security_opt": "invalid"},
        ):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "Periphery"):
                baseline.harden_periphery(settings)

    @patch("onboardrr.zerobyte.sync_if_available", return_value={"status": "unavailable"})
    def test_apply_retry_records_only_running_groups_and_rechecks_host_identity(self, backup):
        from onboardrr.runs import STEPS, RunStore

        runs = RunStore(self.db)
        identifier = runs.open("lab")["id"]
        for step in STEPS[:STEPS.index(baseline.STEP)]:
            runs.complete_step(identifier, step)
        state = json.dumps({"compose": "", "agents": {}})
        self.remote.side_effect = [
            state, '{"error":"previous deployment restored"}',
            state, '{"status":"running"}',
            state, '{"status":"running"}',
        ]
        self.bao.return_value.read.side_effect = HttpStatusError("OpenBao", "read", 404)

        def apply(kinds):
            return baseline.deploy_baseline(self.db, self.device, kinds, "test.pub", "known", apply=True)

        with self.assertRaisesRegex(ValueError, "restored"):
            apply(("docker",))
        self.assertFalse(runs.component_completed(identifier, "docker-proxy"))
        backup.assert_not_called()
        self.assertEqual([op.args for op in self.bao.return_value.create.call_args_list], [
            ("lab/HOSTNAME", {"value": "lab"}), ("lab/IP", {"value": "192.168.1.55"}),
        ])
        values = {"lab/HOSTNAME": "lab", "lab/IP": "192.168.1.55", "beszel/AGENT_KEY": "fixture",
                  "beszel/AGENT_PORT": "45876", "glances/PORT": "61208", "node-exporter/PORT": "9100",
                  "pangolin/URL": "https://gateway.example"}
        self.bao.return_value.read.side_effect = lambda path, field: (values[path],)
        result = apply(("docker",))
        self.assertEqual(result["zerobyte"]["status"], "unavailable")
        self.assertTrue(runs.component_completed(identifier, "docker-proxy"))
        self.assertEqual(runs.latest("lab")["next_step"], baseline.STEP)
        apply(("monitoring", "network"))
        self.assertEqual(runs.latest("lab")["next_step"], "pangolin")
        self.assertEqual(self.bao.return_value.create.call_count, 2)
        self.assertEqual(backup.call_count, 2)

    def test_conflicting_agent_networks_or_volumes_block_migration_before_resolving_images(self):
        def manifest(kind, service, source):
            mount = {"type": "volume", "source": "shared", "target": "/data"}
            spec = {"image": "example/agent:1", kind: ["default", "shared"] if kind == "networks" else [mount]}
            return yaml.safe_dump({"services": {service: spec}, kind: {"shared": {"name": source}}})

        for kind in ("networks", "volumes"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "conflicting Docker " + kind):
                self.plan(existing=manifest(kind, "openbao-agent-compose", "local"),
                          agents={"secrets": manifest(kind, "openbao-agent-komodo", "remote")})
        self.resolve.assert_not_called()

    def test_empty_newt_endpoint_stops_before_disclosing_credentials_to_worker(self):
        self.bao.return_value.read.return_value = ("",)
        with self.assertRaisesRegex(ValueError, "PANGOLIN_ENDPOINT") as error:
            self.plan(("network",))
        self.assertNotIn("fixture-newt", str(error.exception))
        self.assertEqual(self.remote.call_count, 1)
        self.assertTrue(self.payload()["read"])

    @patch("onboardrr.zerobyte.sync_if_available", return_value={"status": "scheduled"})
    def test_standalone_refresh_checks_backups_without_starting_a_provisioning_run(self, backup):
        self.bao.return_value = None
        self.remote.side_effect = [json.dumps({"compose": "", "agents": {}}), '{"status":"running"}']
        result = baseline.deploy_baseline(self.db, self.device, ("docker",), "test.pub", "known", apply=True)
        self.assertEqual(result["zerobyte"]["status"], "scheduled")
        self.assertIsNone(baseline.RunStore(self.db).latest("lab"))
        backup.assert_called_once()
