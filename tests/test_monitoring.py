import fcntl
import json
import os
import runpy
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import yaml

from onboardrr.inventory import PROFILE, Inventory
from onboardrr.monitoring import (
    Beszel,
    Monitoring,
    compose_source,
    configured_monitoring,
    monitoring_registration,
    monitoring_variables,
    retire_compose,
    variable_bindings,
    watcher_prefix,
)
from onboardrr.remote import monitoring as hub
from onboardrr.remote.monitoring import (
    PROMETHEUS_PATH,
    edit_prometheus,
    execute,
    prometheus_source,
    validate_target,
)
from onboardrr.retirement import retire_baseline, retirement_plan

PORTS = (2380, 9100, 45876)
DEVICE = {"name": "lab-pi", "host": "192.168.1.42"}
ADDRESS = DEVICE["host"]
ADDRESS_KEY = "LAB_PI_IP"
VARIABLES = [
    {"name": ADDRESS_KEY, "value": ADDRESS},
    {"name": "DOCKER_API_PORT", "value": "2380"},
    {"name": "NODE_EXPORTER_PORT", "value": "9100"},
    {"name": "BESZEL_AGENT_PORT", "value": "45876"},
]
ENVIRONMENT = "DOCKER_API_PORT=[[DOCKER_API_PORT]]\n"
BOUND_ENVIRONMENT = ENVIRONMENT + "LAB_PI_IP=[[LAB_PI_IP]]\n"
REQUEST = {"name": DEVICE["name"], "address": ADDRESS, "ports": PORTS, "watcher": watcher_prefix(DEVICE["name"])}
COMPOSE = """
services:
  dozzle:
    environment:
      DOZZLE_REMOTE_HOST: tcp://${PEER_IP}:2380|peer # keep existing hosts
  wud:
    environment:
      WUD_WATCHER_PEER_HOST: ${PEER_IP}
      WUD_WATCHER_PEER_PORT: "2380"
    restart: always
  prometheus:
    image: prom/prometheus:v3
"""
PROMETHEUS = """global:
  scrape_interval: 15s
scrape_configs:
  - job_name: peer
    static_configs:
      - targets: ['192.168.1.90:9100'] # peer target
rule_files: []
"""
READY_HOST = {"beszel_agent": True, "docker_api": True, "node_exporter": True}
NEW = {**READY_HOST, "wud": False, "dozzle": False, "prometheus": False}
REGISTERED = dict.fromkeys(NEW, True)
IDENTIFIER = "1" * 24


def central_stack(contents, environment=ENVIRONMENT):
    return {"_id": {"$oid": IDENTIFIER},
            "config": {"file_contents": contents, "project_name": "monitoring", "environment": environment}}


class HubReconciliationTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.docker = self.enterContext(patch.object(hub, "docker"))
        self.sleep = self.enterContext(patch.object(hub.time, "sleep"))
        self.target = f"{ADDRESS}:9100"
        self.labels = {"com.docker.compose.service": "prometheus", "com.docker.compose.project": "hub"}
        self.mount = {"Destination": PROMETHEUS_PATH, "RW": True}
        self.container = {"Id": "server", "Config": {"Labels": self.labels},
                          "State": {"Running": True}, "Mounts": [self.mount]}
        self.configured = prometheus_source(PROMETHEUS, DEVICE["name"], self.target)

    def reconcile(self, **options):
        return hub.reconcile_prometheus("hub", DEVICE["name"], self.target, **options)

    def inspect(self, disk, active, *following):
        self.docker.side_effect = [json.dumps([self.container]).encode(), disk.encode(), self.live(active), *following]

    @staticmethod
    def live(config):
        return json.dumps({"data": {"yaml": config}}).encode()

    def test_preview_distinguishes_saved_and_loaded_targets_without_writing(self):
        for disk, active, expected in ((PROMETHEUS, PROMETHEUS, (False, False)),
                                       (self.configured, PROMETHEUS, (False, True)),
                                       (self.configured, self.configured, (True, True))):
            with self.subTest(expected=expected):
                self.inspect(disk, active)
                self.assertEqual(self.reconcile(apply=False, node_ready=False), expected)
        self.assertFalse((Path.home() / ".local").exists())

    def test_pending_reload_converges_then_repeating_apply_is_read_only(self):
        self.inspect(self.configured, PROMETHEUS, b"", self.live(PROMETHEUS), self.live(self.configured))
        self.assertEqual(self.reconcile(apply=True, node_ready=True), (True, True))
        self.docker.assert_any_call("kill", "--signal", "HUP", "server")
        self.sleep.assert_called_once()
        self.inspect(self.configured, self.configured)
        self.assertEqual(self.reconcile(apply=True, node_ready=False), (True, True))
        self.assertFalse(list(hub.private_state().glob("*.yml")))

    def test_offline_node_blocks_enrollment_but_can_be_removed(self):
        self.inspect(PROMETHEUS, PROMETHEUS)
        with self.assertRaisesRegex(ValueError, "Node Exporter"):
            self.reconcile(apply=True, node_ready=False)
        with patch.object(hub, "edit_prometheus") as edit:
            self.inspect(self.configured, self.configured)
            self.assertEqual(self.reconcile(apply=True, node_ready=False, remove=True), (True, True))
            edit.assert_called_once_with("server", DEVICE["name"], self.target,
                                         self.configured, PROMETHEUS, present=False)

    def test_conflicting_update_and_untrusted_state_block_writes(self):
        state = hub.private_state()
        lock = state / "prometheus.lock"
        lock.touch(mode=0o600)
        with lock.open("rb") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "in progress"):
                self.reconcile(apply=True, node_ready=True)
        lock.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "lock is invalid"):
            self.reconcile(apply=True, node_ready=True)
        state.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "must be private"):
            self.reconcile(apply=True, node_ready=True)
        self.docker.assert_not_called()

    def test_hub_requires_the_expected_running_container_and_writable_mount(self):
        for overrides, reason in (({"Mounts": []}, "writable"), ({"Mounts": [self.mount] * 2}, "writable"),
                                  ({"State": {"Running": False}}, "stopped"),
                                  ({"Config": {"Labels": {}}}, "project")):
            with self.subTest(reason=reason):
                self.docker.side_effect = [json.dumps([{**self.container, **overrides}]).encode()]
                with self.assertRaisesRegex(ValueError, reason):
                    self.reconcile(apply=True, node_ready=True)

    def test_concurrent_file_change_preserves_the_other_edit_and_cleans_validation_file(self):
        temp = "/tmp/onboardrr-prometheus.validation"
        self.docker.side_effect = [temp.encode(), b"", b"", b"# operator edit", b""]
        with self.assertRaisesRegex(ValueError, "concurrently"):
            edit_prometheus("server", "lab", self.target, PROMETHEUS, self.configured)
        self.assertEqual([call.args[-1] for call in self.docker.call_args_list if call.kwargs.get("data")], [temp])
        self.assertIn("rm", self.docker.call_args.args)
        self.assertFalse((Path.home() / ".local").exists())

    def test_failed_reload_does_not_restore_over_a_later_operator_edit(self):
        temp = b"/tmp/onboardrr-prometheus.validation"
        self.docker.side_effect = [temp, b"", b"", PROMETHEUS.encode(), b"", b"# operator edit", b""]
        with (
            patch.object(hub, "reload_prometheus", side_effect=ValueError("reload failed")),
            self.assertRaisesRegex(ValueError, "concurrently"),
        ):
            edit_prometheus("server", "lab", self.target, PROMETHEUS, self.configured)
        writes = [call.kwargs["data"] for call in self.docker.call_args_list
                  if call.args[-1] == PROMETHEUS_PATH and "data" in call.kwargs]
        self.assertEqual(writes, [self.configured.encode()])
        self.assertIn("rm", self.docker.call_args.args)

    def test_invalid_api_response_and_stale_reload_are_distinct_errors(self):
        self.docker.return_value = b'{"data":{}}'
        with self.assertRaisesRegex(ValueError, "invalid active"):
            hub.active_prometheus("server", "lab", self.target)
        self.docker.return_value = self.live(PROMETHEUS)
        with self.assertRaisesRegex(ValueError, "did not load"):
            hub.reload_prometheus("server", "lab", self.target)

    def test_failed_write_leaves_unchanged_config_alone_and_retry_reuses_private_backup(self):
        temp = b"/tmp/onboardrr-prometheus.validation"
        original = PROMETHEUS.encode()
        self.docker.side_effect = [
            temp, b"", b"", original, ValueError("write rejected"), original, b"",
            temp, b"", b"", original, b"", b"", self.live(self.configured), b"",
        ]
        with self.assertRaisesRegex(ValueError, "write rejected"):
            edit_prometheus("server", DEVICE["name"], self.target, PROMETHEUS, self.configured)
        backup, = hub.private_state().glob("*.yml")
        previous = backup.stat().st_ino
        edit_prometheus("server", DEVICE["name"], self.target, PROMETHEUS, self.configured)
        self.assertEqual(backup.stat().st_ino, previous)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(sum(call.args[0] == "kill" for call in self.docker.call_args_list), 1)

    def test_validation_never_writes_or_unlinks_an_unexpected_temporary_path(self):
        self.docker.return_value = b"/etc/prometheus/prometheus.yml"
        with self.assertRaisesRegex(ValueError, "validation file path"):
            edit_prometheus("server", DEVICE["name"], self.target, PROMETHEUS, self.configured)
        self.docker.assert_called_once()

    def test_optional_container_must_be_identifiable_and_running(self):
        stopped = {**self.container, "State": {"Running": False}}
        self.docker.side_effect = [b"one", b"[]", b"one", json.dumps([stopped]).encode()]
        with self.assertRaisesRegex(ValueError, "unavailable"):
            hub.inspect_container("ignored", "prometheus", "hub", required=False)
        self.assertIsNone(hub.inspect_container("ignored", "prometheus", "hub", required=False))

    def test_prometheus_only_probes_the_selected_endpoint_and_removes_offline(self):
        request = {**REQUEST, "project": "hub", "components": ["prometheus"], "ports": [None, 9100, None]}
        with (
            patch.object(hub, "health", return_value=True) as health,
            patch.object(hub.socket, "create_connection") as connect,
        ):
            self.inspect(self.configured, PROMETHEUS)
            self.assertEqual(execute(request), {"prometheus": False, "prometheus_configured": True, "node_exporter": True})
            self.inspect(PROMETHEUS, self.configured, b"", self.live(PROMETHEUS))
            self.assertEqual(execute({**request, "apply": True, "retire": ["prometheus"]}), {"prometheus": True})
            health.assert_called_once_with(ADDRESS, PORTS[1], "/metrics", b"# HELP")
            connect.assert_not_called()

    def test_ambiguous_scrape_jobs_cannot_be_changed(self):
        for source in ("[]", "scrape_configs: {}", "scrape_configs: [job]", "scrape_configs: [{job_name: peer}]",
                       "scrape_configs: []\nscrape_configs: []"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                prometheus_source(source, DEVICE["name"], self.target)

    def test_prometheus_never_modifies_a_scrape_list_reused_by_another_yaml_field(self):
        for remove, source in ((False, PROMETHEUS), (True, self.configured)):
            shared = source.replace("scrape_configs:", "scrape_configs:\n  &jobs") + "other: *jobs\n"
            with self.subTest(remove=remove), self.assertRaisesRegex(ValueError, "preservation"):
                prometheus_source(shared, DEVICE["name"], self.target, remove=remove)

    def test_prometheus_requires_an_exact_target_in_a_list_before_confirming_enrollment(self):
        for groups in (None, ["invalid"], [{"targets": self.target + "0"}], [{"targets": [self.target + "0"]}]):
            source = yaml.safe_dump({"scrape_configs": [{"job_name": DEVICE["name"], "static_configs": groups}]})
            with self.subTest(groups=groups), self.assertRaisesRegex(ValueError, "targets"):
                prometheus_source(source, DEVICE["name"], self.target)

    def test_target_validation_stops_before_probing_untrusted_endpoints(self):
        with patch.object(hub, "health") as health:
            for name, port in (("bad/host", 2380), ("lab", 65536), ("lab", True)):
                with self.subTest(name=name, port=port), self.assertRaises(ValueError):
                    execute({**REQUEST, "name": name, "ports": [port, None, None], "components": ["wud"]})
            health.assert_not_called()
        self.docker.assert_not_called()

    def test_optional_services_may_be_absent_but_must_be_unambiguous(self):
        request = {**REQUEST, "project": "hub", "components": ["wud"], "retire": ["wud-host"]}
        self.docker.return_value = b""
        self.assertEqual(execute(request), {"wud": False})
        self.docker.return_value = b"one\ntwo\n"
        with self.assertRaisesRegex(ValueError, "multiple wud"):
            execute(request)

    @patch.object(hub.socket, "create_connection", side_effect=TimeoutError)
    @patch.object(hub.http.client, "HTTPConnection")
    def test_unreachable_endpoints_are_reported_individually(self, connection, _connect):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b"OK"
        self.docker.return_value = b""
        request = {**REQUEST, "project": "hub", "components": ["wud", "beszel"]}
        self.assertEqual(execute(request), {"wud": False, "docker_api": True, "beszel_agent": False})
        connection.return_value.request.side_effect = TimeoutError
        self.assertFalse(execute(request)["docker_api"])
        self.assertEqual(connection.return_value.close.call_count, 2)


class MonitoringTest(unittest.TestCase):
    def test_failed_prometheus_reload_restores_the_original_configuration(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        original = "scrape_configs: []\n"
        desired = "scrape_configs: [{job_name: lab}]\n"
        temp = "/tmp/onboardrr-prometheus.fixture"
        writes = {}

        def docker(*args, data=None):
            if "mktemp" in args:
                return temp.encode()
            if "cat" in args:
                return writes.get(PROMETHEUS_PATH, [original])[-1].encode()
            if data:
                writes.setdefault(args[-1], []).append(data.decode())
            return b""

        with (patch("onboardrr.remote.monitoring.private_state", return_value=root),
              patch("onboardrr.remote.monitoring.docker", side_effect=docker) as command,
              patch("onboardrr.remote.monitoring.reload_prometheus",
                    side_effect=[ValueError("Reload failed."), None]) as reload,
              self.assertRaisesRegex(ValueError, "Reload failed")):
            edit_prometheus("hub", "lab", "192.168.1.42:9100", original, desired)
        self.assertEqual(writes, {temp: [desired], PROMETHEUS_PATH: [desired, original]})
        self.assertEqual([call.kwargs["present"] for call in reload.call_args_list], [True, False])
        self.assertIn("rm", command.call_args.args)
        backup, = root.glob("prometheus-*.yml")
        self.assertEqual(backup.read_text(), original)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_remote_wud_and_dozzle_read_their_deployed_endpoints_without_touching_prometheus(self):
        records = [
            {"Config": {"Env": [f"{REQUEST['watcher']}_HOST={ADDRESS}", f"{REQUEST['watcher']}_PORT=2380",
                                f"{REQUEST['watcher']}_CRON=0 * * * *"]}},
            {"Config": {"Env": [f"DOZZLE_REMOTE_HOST=tcp://{ADDRESS}:2380|lab-pi"]}},
        ]
        request = {**REQUEST, "project": "monitoring", "components": ["wud", "dozzle"]}
        with (patch("onboardrr.remote.monitoring.inspect_container", side_effect=records),
              patch("onboardrr.remote.monitoring.health", return_value=True) as health,
              patch("onboardrr.remote.monitoring.reconcile_prometheus") as prometheus):
            self.assertEqual(execute(request), {"docker_api": True, "wud": True, "dozzle": True})
        health.assert_called_once_with(ADDRESS, 2380, "/_ping", b"OK")
        prometheus.assert_not_called()

    @patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "core", "ONBOARDRR_BESZEL_URL": "https://beszel.example"})
    @patch("onboardrr.monitoring.Monitoring")
    @patch("onboardrr.monitoring.configured_openbao")
    @patch("onboardrr.monitoring.Beszel")
    def test_monitoring_uses_canonical_beszel_password(self, beszel, openbao, monitoring):
        controller, services = Mock(), Mock()
        controller.fields_with_version.return_value = ({"beszel_identity": "test@example.org"}, 1)
        services.read.return_value = ("fixture-password",)
        openbao.side_effect = [controller, services]
        with TemporaryDirectory() as directory:
            enroll = configured_monitoring(Mock(), Path(directory) / "inventory")
            enroll(DEVICE, apply=True, component="beszel")
        services.read.assert_called_once_with("beszel/PASSWORD", "value")
        beszel.assert_called_once_with("https://beszel.example", "test@example.org", "fixture-password")
        monitoring.return_value.run.assert_called_once_with(DEVICE, apply=True, ipv4=None, component="beszel")

    def test_compose_preserves_peers_and_comments_and_repeats_without_edits(self):
        desired, changed = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        data = yaml.safe_load(desired)["services"]
        self.assertIn("# keep existing hosts", desired)
        self.assertEqual(data["wud"]["environment"]["WUD_WATCHER_PEER_HOST"], "${PEER_IP}")
        self.assertEqual(data["wud"]["environment"][REQUEST["watcher"] + "_HOST"], "${LAB_PI_IP}")
        self.assertEqual(data["wud"]["environment"][REQUEST["watcher"] + "_PORT"], "${DOCKER_API_PORT}")
        self.assertEqual(data["wud"]["environment"][REQUEST["watcher"] + "_CRON"], "0 */6 * * *")
        self.assertIn(REQUEST["watcher"] + "_CRON: 0 */6 * * *\n", desired)
        self.assertIn(REQUEST["watcher"] + "_HOST: ${LAB_PI_IP}\n", desired)
        self.assertIn("DOZZLE_REMOTE_HOST: tcp://${PEER_IP}:2380|peer,", desired)
        self.assertIn("tcp://${LAB_PI_IP}:${DOCKER_API_PORT}|lab-pi", data["dozzle"]["environment"]["DOZZLE_REMOTE_HOST"])
        self.assertEqual(data["prometheus"], yaml.safe_load(COMPOSE)["services"]["prometheus"])
        self.assertEqual(changed, {"wud", "dozzle"})
        self.assertEqual(compose_source(desired, REQUEST, ADDRESS_KEY), (desired, set()))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            compose_source(desired, REQUEST, "OTHER_IP")

    def test_existing_wud_watcher_gets_a_schedule_without_changing_dozzle(self):
        desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        cron = f"      {REQUEST['watcher']}_CRON: 0 */6 * * *\n"
        self.assertEqual(compose_source(desired.replace(cron, ""), REQUEST, ADDRESS_KEY), (desired, {"wud"}))
        custom = desired.replace(cron, cron.replace("*/6", "*/12"))
        self.assertEqual(compose_source(custom, REQUEST, ADDRESS_KEY), (custom, set()))

    def test_wud_can_enroll_again_after_retiring_the_last_watcher(self):
        source = "services:\n  wud:\n    environment: {} # keep\n    restart: always\n"
        enrolled, changed = compose_source(source, REQUEST, ADDRESS_KEY, ("wud",))
        self.assertEqual(changed, {"wud"})
        self.assertIn("# keep", enrolled)
        retired, _, _ = retire_compose(enrolled, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY,
                                       {"wud-host", "wud-port", "wud-cron"})
        self.assertEqual(retired, source)
        self.assertEqual(compose_source(retired, REQUEST, ADDRESS_KEY, ("wud",)), (enrolled, changed))

    def test_wud_rejects_environments_that_cannot_receive_an_inline_entry(self):
        for value in ("{environment: {}}", "{environment: [WUD_LOG_LEVEL=info]}"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                compose_source("services:\n  wud: " + value, REQUEST, ADDRESS_KEY, ("wud",))

    def test_monitoring_changes_do_not_propagate_to_services_sharing_yaml_anchors(self):
        for service, key, owned in (
            ("wud", "WUD_WATCHER_PEER_HOST", {"wud-host", "wud-port", "wud-cron"}),
            ("dozzle", "DOZZLE_REMOTE_HOST", {"dozzle"}),
        ):
            enrolled, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY, (service,))
            for remove, source in ((False, COMPOSE), (True, enrolled)):
                shared = source.replace(f"      {key}:", f"      &settings\n      {key}:")
                shared += "  peer:\n    environment: *settings\n"
                with self.subTest(service=service, remove=remove), self.assertRaisesRegex(ValueError, "preservation"):
                    if remove:
                        retire_compose(shared, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY, owned)
                    else:
                        compose_source(shared, REQUEST, ADDRESS_KEY, (service,))

    def test_retirement_refuses_wud_layouts_it_cannot_edit_safely(self):
        key = REQUEST["watcher"] + "_HOST"
        for environment, watcher, error in (
            ("environment", f'"{key}"', "inline mapping"),
            ('"environment"', key, "unsupported format"),
        ):
            source = f"services:\n  wud:\n    {environment}:\n      {watcher}: " + "${LAB_PI_IP}\n"
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, error):
                retire_compose(source, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY, {"wud-host"})

    def test_flow_style_dozzle_round_trip_preserves_the_peer_and_yaml_quotes(self):
        source = 'services:\n  dozzle:\n    environment: {DOZZLE_REMOTE_HOST: "tcp://peer:2380|peer"}'
        enrolled, changed = compose_source(source, REQUEST, ADDRESS_KEY, ("dozzle",))
        self.assertEqual(changed, {"dozzle"})
        self.assertEqual(compose_source(enrolled, REQUEST, ADDRESS_KEY, ("dozzle",)), (enrolled, set()))
        retired, _, _ = retire_compose(enrolled, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY, {"dozzle"})
        self.assertEqual(retired, source)

    def test_dozzle_enrollment_and_retirement_refuse_conflicts_and_duplicate_aliases(self):
        entry = "tcp://192.168.1.63:2380|lab-pi"
        for value in (entry, f"{entry},{entry}", "[invalid]"):
            source = "services:\n  dozzle:\n    environment:\n      DOZZLE_REMOTE_HOST: " + value
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    compose_source(source, REQUEST, ADDRESS_KEY, ("dozzle",))
                with self.assertRaises(ValueError):
                    retire_compose(source, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY, {"dozzle"})

    def test_retirement_checks_only_the_owned_wud_schedule_at_runtime(self):
        prefix = REQUEST["watcher"]
        env = [f"{prefix}_HOST={ADDRESS}", f"{prefix}_PORT=2380"]
        request = {**REQUEST, "project": "monitoring", "retire": ["wud-cron"]}
        runtime = {"Config": {"Env": env}}
        with patch("onboardrr.remote.monitoring.inspect_container", return_value=runtime):
            self.assertFalse(execute(request)["wud"])
            env.append(f"{prefix}_CRON=0 */6 * * *")
            self.assertTrue(execute(request)["wud"])

    def test_unquotes_existing_variables_without_redeploying_unchanged_services(self):
        desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        quoted = desired.replace(
            "_HOST: ${LAB_PI_IP}", '_HOST: "${LAB_PI_IP}"'
        ).replace(
            "_PORT: ${DOCKER_API_PORT}", '_PORT: "${DOCKER_API_PORT}"'
        ).replace(
            "DOZZLE_REMOTE_HOST: tcp", 'DOZZLE_REMOTE_HOST: "tcp'
        ).replace("|lab-pi #", '|lab-pi" #')
        self.assertEqual(compose_source(quoted, REQUEST, ADDRESS_KEY), (desired, set()))

    def test_live_literal_entries_migrate_and_unrelated_values_are_preserved(self):
        desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        current = desired.replace("${LAB_PI_IP}", ADDRESS).replace("${DOCKER_API_PORT}", "2380")
        self.assertEqual(compose_source(current, REQUEST, ADDRESS_KEY), (desired, {"wud", "dozzle"}))
        with self.assertRaisesRegex(ValueError, "conflicts"):
            compose_source(current, {**REQUEST, "address": "192.168.1.43"}, ADDRESS_KEY)

    def test_komodo_variables_supply_monitoring_endpoint_and_bindings(self):
        komodo = Mock()
        komodo._request.return_value = VARIABLES
        self.assertEqual(monitoring_variables(komodo, DEVICE["name"], None), (ADDRESS_KEY, ADDRESS, PORTS))
        with self.assertRaisesRegex(ValueError, "does not match"):
            monitoring_variables(komodo, DEVICE["name"], "192.168.1.43")
        komodo._request.return_value = VARIABLES[1:]
        with self.assertRaisesRegex(ValueError, "LAB_PI_IP"):
            monitoring_variables(komodo, DEVICE["name"], None)
        self.assertEqual(variable_bindings(ENVIRONMENT, ADDRESS_KEY, "DOCKER_API_PORT"), BOUND_ENVIRONMENT)
        with self.assertRaisesRegex(ValueError, "Bind LAB_PI_IP"):
            variable_bindings("LAB_PI_IP=192.168.1.43", ADDRESS_KEY)

    def test_monitoring_resolves_openbao_address_and_ports_for_published_aliases(self):
        komodo = Mock()
        hosts, services = Mock(), Mock()
        hosts.read.return_value = (ADDRESS,)
        services.read.side_effect = [("27350",), ("9100",), ("45876",)]
        komodo._request.side_effect = [[], [ADDRESS_KEY, *(item["name"] for item in VARIABLES[1:])]]
        with (
            patch.dict("os.environ", {"ONBOARDRR_BAO_URL": "https://bao.example"}),
            patch("onboardrr.monitoring.configured_openbao", side_effect=[hosts, services]),
        ):
            self.assertEqual(monitoring_variables(komodo, DEVICE["name"], None, device=DEVICE),
                             (ADDRESS_KEY, ADDRESS, (27350, 9100, 45876)))
        hosts.read.assert_called_once_with("lab-pi/IP", "value")
        self.assertEqual([call.args for call in services.read.call_args_list], [
            ("docker/API_PORT", "value"), ("node-exporter/PORT", "value"), ("beszel/AGENT_PORT", "value"),
        ])

    def test_monitoring_requires_a_komodo_alias_for_the_openbao_port(self):
        komodo = Mock()
        komodo._request.side_effect = [[VARIABLES[0], *VARIABLES[2:]], []]
        with (
            patch.dict("os.environ", {"ONBOARDRR_BAO_URL": "https://bao.example"}),
            patch("onboardrr.monitoring.configured_openbao") as openbao,
            self.assertRaisesRegex(ValueError, "DOCKER_API_PORT"),
        ):
            monitoring_variables(komodo, DEVICE["name"], None, device=DEVICE)
        openbao.assert_not_called()

    def test_prometheus_adds_only_the_selected_job_and_refuses_an_existing_conflict(self):
        result = prometheus_source(PROMETHEUS, "lab-pi", f"{ADDRESS}:9100")
        self.assertIn("# peer target", result)
        data = yaml.safe_load(result)
        self.assertEqual(data["scrape_configs"][-1]["job_name"], "lab-pi")
        self.assertEqual(data["rule_files"], [])
        self.assertEqual(prometheus_source(result, "lab-pi", f"{ADDRESS}:9100"), result)
        with self.assertRaisesRegex(ValueError, "different targets"):
            prometheus_source(result, "lab-pi", "192.168.1.43:9100")

    def test_prometheus_removal_preserves_peers_and_detects_an_edited_job(self):
        target = f"{ADDRESS}:9100"
        desired = prometheus_source(PROMETHEUS, "lab-pi", target)
        self.assertEqual(prometheus_source(desired, "lab-pi", target, remove=True), PROMETHEUS)
        edited = desired.replace(f"- {target}", f"- {target}\n      - 192.168.1.99:9100")
        with self.assertRaisesRegex(ValueError, "differs"):
            prometheus_source(edited, "lab-pi", target, remove=True)
        empty = "scrape_configs: []\n"
        single = prometheus_source(empty, "lab-pi", target)
        self.assertEqual(yaml.safe_load(prometheus_source(single, "lab-pi", target, remove=True)),
                         yaml.safe_load(empty))

    def test_retirement_removes_only_owned_entries_and_preserves_a_binding_used_elsewhere(self):
        contents, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        contents += '  another:\n    environment:\n      HOST: ${LAB_PI_IP}\n'
        retired, environment, changed = retire_compose(
            contents, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY, {"dozzle": True, "wud-host": True, "binding": True},
        )
        data = yaml.safe_load(retired)["services"]
        self.assertIn(REQUEST["watcher"] + "_PORT", data["wud"]["environment"])
        self.assertEqual(data["dozzle"]["environment"]["DOZZLE_REMOTE_HOST"], "tcp://${PEER_IP}:2380|peer")
        self.assertIn("# keep existing hosts", retired)
        self.assertEqual(environment, BOUND_ENVIRONMENT)
        self.assertEqual(changed, {"wud", "dozzle"})

    def test_only_explicit_legacy_retirement_removes_exact_literal_endpoints(self):
        contents, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        contents = contents.replace("${LAB_PI_IP}", ADDRESS).replace("${DOCKER_API_PORT}", "2380")
        owns = {"dozzle", "wud-host", "wud-port", "wud-cron"}
        with self.assertRaisesRegex(ValueError, "differs"):
            retire_compose(contents, ENVIRONMENT, REQUEST, ADDRESS_KEY, owns)
        retired, _, _ = retire_compose(contents, ENVIRONMENT, {**REQUEST, "legacy": True}, ADDRESS_KEY, owns)
        self.assertEqual(retired, COMPOSE)

    def test_enrollment_ownership_drives_retirement_even_when_the_device_is_offline(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab-pi", ADDRESS, "operator", 22, PROFILE)
            komodo, beszel = Mock(), Mock()
            beszel.service.host, beszel.service.port = "beszel.example", None
            beszel.enroll.return_value = "fixture"
            beszel.system.side_effect = [None, {"id": "fixture"}]
            monitoring = Monitoring(komodo, "hub.example", "zero-monitoring", beszel, database)
            desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
            deployed = central_stack(desired, BOUND_ENVIRONMENT)
            cleaned, _, _ = retire_compose(desired, BOUND_ENVIRONMENT, REQUEST, ADDRESS_KEY,
                                           {"wud-host", "wud-port", "wud-cron", "binding", "dozzle"})
            komodo._request.side_effect = [
                VARIABLES, central_stack(COMPOSE), central_stack(COMPOSE), deployed, {"success": True},
                deployed, deployed, central_stack(cleaned), {"success": True},
            ]
            live = {**NEW, "prometheus_configured": False}
            retirement_before = {"wud": True, "dozzle": True, "prometheus": False}
            retirement_after = {"wud": False, "dozzle": False, "prometheus": True}
            with (
                patch.object(monitoring, "hub", side_effect=[live, REGISTERED, retirement_before, retirement_after]),
                patch("onboardrr.monitoring.wait_update"),
            ):
                monitoring.run(device, apply=True)
                receipt = monitoring_registration(database, device["id"])
                self.assertEqual(receipt["owned"], {"binding": True, "wud-host": True, "wud-port": True, "dozzle": True,
                                                   "wud-cron": True, "beszel": "fixture", "prometheus": True})
                self.assertEqual(retirement_plan(database, "lab-pi")["monitoring"]["status"], "pending")
                outcome = retire_baseline(database, device, komodo, monitoring=monitoring.retire)
                self.assertEqual(outcome["monitoring"]["status"], "removed")
                self.assertIsNone(monitoring_registration(database, device["id"]))
                self.assertNotIn("monitoring", retire_baseline(database, device, komodo, monitoring=monitoring.retire))
            beszel.retire.assert_called_once_with("fixture", "lab-pi", ADDRESS, 45876)

    def test_retirement_retries_after_compose_was_saved_but_reload_failed(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab-pi", ADDRESS, "operator", 22, PROFILE)
            komodo, beszel = Mock(), Mock()
            beszel.service.host, beszel.service.port = "beszel.example", None
            monitoring = Monitoring(komodo, "hub.example", "zero-monitoring", beszel, database)
            stack = central_stack(COMPOSE)
            receipt = {"scope": monitoring.scope(stack), "address": ADDRESS, "ports": list(PORTS),
                       "owned": {"wud-host": True, "wud-port": True, "dozzle": True}}
            monitoring.save(device, receipt)
            komodo._request.side_effect = [stack, {"success": True}, stack, {"success": True}]
            active = {"wud": True, "dozzle": True}
            stopped = {"wud": False, "dozzle": False}
            with (
                patch.object(monitoring, "hub", side_effect=[active, active, stopped]),
                patch("onboardrr.monitoring.wait_update", side_effect=[ValueError("deployment failed"), None]),
            ):
                with self.assertRaisesRegex(ValueError, "deployment failed"):
                    retire_baseline(database, device, komodo, monitoring=monitoring.retire)
                self.assertEqual(monitoring_registration(database, device["id"]), receipt)
                self.assertEqual(retire_baseline(database, device, komodo, monitoring=monitoring.retire)
                                 ["monitoring"]["status"], "removed")
            self.assertTrue(all(call.args[0] != "/write" for call in komodo._request.call_args_list))

    def test_apply_updates_only_wud_and_dozzle_and_reuses_an_existing_registration(self):
        komodo = Mock()
        beszel = Mock()
        monitoring = Monitoring(komodo, "hub.example", "zero-monitoring", beszel)
        desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        komodo._request.side_effect = [
            VARIABLES, central_stack(COMPOSE), central_stack(COMPOSE),
            central_stack(desired, BOUND_ENVIRONMENT), {"success": True},
            VARIABLES, central_stack(desired, BOUND_ENVIRONMENT),
        ]
        beszel.system.side_effect = [None, {"id": "record"}, {"id": "record"}, {"id": "record"}]
        beszel.enroll.return_value = "record"
        with (
            patch.object(monitoring, "hub", side_effect=[NEW, REGISTERED, REGISTERED, REGISTERED]) as hub,
            patch("onboardrr.monitoring.wait_update") as wait,
        ):
            self.assertEqual(monitoring.run(DEVICE, apply=True)["status"], "enrolled")
            self.assertEqual(monitoring.run(DEVICE, apply=True)["checks"], {**REGISTERED, "beszel": True})
        calls = [call.args for call in komodo._request.call_args_list if call.args[0] != "/read"]
        self.assertEqual(calls, [
            ("/write", "UpdateStack",
             {"id": IDENTIFIER, "config": {"file_contents": desired, "environment": BOUND_ENVIRONMENT}}),
            ("/execute", "DeployStack", {"stack": IDENTIFIER, "services": ["wud", "dozzle"]}),
        ])
        self.assertTrue(hub.call_args_list[1].kwargs["apply"])
        self.assertFalse(hub.call_args_list[-1].kwargs["apply"])
        beszel.enroll.assert_called_once_with("lab-pi", ADDRESS, 45876)
        wait.assert_called_once()

    def test_wud_can_enroll_and_retire_independently_of_beszel_and_dozzle(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab-pi", ADDRESS, "operator", 22, PROFILE)
            komodo = Mock()
            monitoring = Monitoring(komodo, "hub.example", "zero-monitoring", None, database)
            wud_only = COMPOSE[COMPOSE.index("  wud:"):COMPOSE.index("  prometheus:")]
            contents = "services:\n" + wud_only
            desired, _ = compose_source(contents, REQUEST, ADDRESS_KEY, ("wud",))
            stack = central_stack(contents)
            applied = central_stack(desired, BOUND_ENVIRONMENT)
            full = central_stack(compose_source(COMPOSE, REQUEST, ADDRESS_KEY)[0], BOUND_ENVIRONMENT)
            retired = central_stack(compose_source(COMPOSE, REQUEST, ADDRESS_KEY, ("dozzle",))[0], BOUND_ENVIRONMENT)
            komodo._request.side_effect = [
                VARIABLES[:2], stack, stack, applied, {"success": True},
                full, full, retired, {"success": True},
            ]
            with (
                patch.object(monitoring, "hub", side_effect=[
                    {"docker_api": True, "wud": False}, {"docker_api": True, "wud": True},
                    {"wud": True}, {"wud": False},
                ]) as hub,
                patch("onboardrr.monitoring.wait_update"),
            ):
                self.assertEqual(monitoring.run(device, apply=True, component="wud")["checks"],
                                 {"docker_api": True, "wud": True})
                receipt = monitoring_registration(database, device["id"])
                self.assertEqual(receipt["ports"], [2380, None, None])
                receipt["owned"]["dozzle"] = True
                monitoring.save(device, receipt)
                monitoring.retire(device, receipt, component="wud")
            self.assertEqual(monitoring_registration(database, device["id"])["owned"],
                             {"dozzle": True, "binding": True})
            self.assertTrue(all(call.args[0]["components"] == ["wud"] for call in hub.call_args_list))
            self.assertEqual([call.args[2]["services"] for call in komodo._request.call_args_list
                              if call.args[:2] == ("/execute", "DeployStack")], [["wud"], ["wud"]])

    def test_previews_are_read_only_and_missing_host_services_block_apply(self):
        komodo = Mock()
        beszel = Mock()
        monitoring = Monitoring(komodo, "hub.example", "zero-monitoring", beszel)
        komodo._request.side_effect = [VARIABLES, central_stack(COMPOSE)] * 2
        beszel.system.return_value = None
        with patch.object(monitoring, "hub", return_value={**NEW, "docker_api": False}) as hub:
            self.assertFalse(monitoring.run(DEVICE)["endpoints_ready"])
            with self.assertRaisesRegex(ValueError, "docker_api.*local baseline"):
                monitoring.run(DEVICE, apply=True)
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))
        self.assertTrue(all(not call.kwargs for call in hub.call_args_list))
        beszel.enroll.assert_not_called()

    def test_monitoring_rejects_public_addresses(self):
        with self.assertRaisesRegex(ValueError, "private LAN"):
            validate_target("lab-pi", "8.8.8.8", PORTS)

    def test_beszel_registration_sends_ownership_and_checks_the_exact_record(self):
        record = {"id": "fixture", "name": "lab-pi", "host": ADDRESS, "port": "45876", "users": ["operator"]}
        with patch("onboardrr.monitoring.JsonService") as api:
            request = api.return_value.request
            request.side_effect = [
                {"record": {"id": "operator"}, "token": "fixture"},
                {"id": "fixture"},
                {"items": [record], "totalItems": 1},
            ]
            Beszel("https://beszel.example", "operator", "fixture-password").enroll("lab-pi", ADDRESS, 45876)
        self.assertEqual(request.call_args_list[1].kwargs["data"]["users"], ["operator"])

    def test_beszel_retirement_does_not_delete_a_shared_record(self):
        with patch("onboardrr.monitoring.JsonService") as api:
            request = api.return_value.request
            request.return_value = {"record": {"id": "operator"}, "token": "fixture"}
            beszel = Beszel("https://beszel.example", "operator", "fixture-password")
            with (patch.object(beszel, "system", return_value={"id": "fixture", "users": ["operator", "peer"]}),
                  self.assertRaisesRegex(ValueError, "shared")):
                beszel.retire("fixture", "lab-pi", ADDRESS, 45876)
            with patch.object(beszel, "system", side_effect=[{"id": "fixture", "users": ["operator"]}, None]):
                beszel.retire("fixture", "lab-pi", ADDRESS, 45876)
            self.assertEqual([call.args[:2] for call in request.call_args_list if call.args[0] == "DELETE"],
                             [("DELETE", "/api/collections/systems/records/fixture")])

    def test_beszel_requires_the_same_identifier_on_creation_and_readback(self):
        with patch("onboardrr.monitoring.JsonService") as api:
            request = api.return_value.request
            request.return_value = {"record": {"id": "operator"}, "token": "fixture"}
            beszel = Beszel("https://beszel.example", "operator", "fixture-password")
            for created in (None, {}, {"id": "other"}):
                request.return_value = created
                with (
                    self.subTest(created=created),
                    patch.object(beszel, "system", return_value={"id": "actual"}),
                    self.assertRaisesRegex(ValueError, "did not report"),
                ):
                    beszel.enroll("lab-pi", ADDRESS, 45876)


class MonitoringMaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "inventory.sqlite3"
        self.device = Inventory(self.database).add("lab-pi", ADDRESS, "operator", 22, PROFILE)
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_MONITORING_HOST": "hub.example"}, clear=True))
        self.komodo, self.beszel = Mock(), Mock()
        self.beszel.service.host, self.beszel.service.port = "beszel.example", None
        self.beszel.account = "operator"
        self.monitoring = Monitoring(self.komodo, "hub.example", "zero-monitoring", self.beszel, self.database)
        self.desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY)
        self.deployed = central_stack(self.desired, BOUND_ENVIRONMENT)
        self.receipt = {"scope": self.monitoring.scope(self.deployed), "address": ADDRESS, "ports": list(PORTS),
                        "owned": {"dozzle": True, "binding": True}}

    def saved(self):
        return monitoring_registration(self.database, self.device["id"])

    def test_explicit_legacy_adoption_rejects_shared_beszel_and_records_only_matching_entries(self):
        self.komodo._request.side_effect = [VARIABLES, self.deployed] * 2
        self.beszel.system.side_effect = [{"id": "system", "users": ["operator", "other"]},
                                          {"id": "system", "users": ["operator"]}]
        with self.assertRaisesRegex(ValueError, "shared"):
            self.monitoring.adopt_retirement(self.device)
        adopted = self.monitoring.adopt_retirement(self.device)
        self.assertTrue(adopted["legacy"])
        self.assertEqual(adopted["owned"], {"wud-host": True, "wud-port": True, "wud-cron": True, "dozzle": True,
                                           "binding": True, "prometheus": True, "beszel": "system"})
        self.assertIsNone(self.saved())
        self.assertTrue(all(call.args[0] == "/read" for call in self.komodo._request.call_args_list))

    def test_concurrent_or_changed_registration_prevents_adoption_before_any_removal(self):
        self.monitoring.save(self.device, self.receipt)
        retire = configured_monitoring(self.komodo, self.database, retire=True, adopt=True)
        with (patch("onboardrr.monitoring.configured_openbao") as vault,
              patch("onboardrr.monitoring.Beszel", return_value=self.beszel)):
            account = {"beszel_identity": "user", "beszel_password": "fixture"}
            vault.return_value.fields_with_version.return_value = (account, 1)
            with self.assertRaisesRegex(ValueError, "ownership changed"):
                retire(self.device, registration=None)
            self.komodo._request.assert_not_called()
            self.beszel.system.return_value = None
            changed = [{**VARIABLES[0], "value": "192.168.1.55"}, *VARIABLES[1:]]
            self.komodo._request.side_effect = [changed, self.deployed]
            with self.assertRaisesRegex(ValueError, "settings differ"):
                retire(self.device, registration=self.receipt)
        self.assertEqual(self.saved(), self.receipt)
        self.beszel.retire.assert_not_called()

    def test_initial_adoption_refuses_a_mismatched_host_without_claiming_its_settings(self):
        retire = configured_monitoring(self.komodo, self.database, retire=True, adopt=True)
        foreign = central_stack(self.desired.replace("${LAB_PI_IP}", "192.0.2.1"))
        self.komodo._request.side_effect = [VARIABLES, foreign, foreign]
        self.beszel.system.return_value = None
        with (
            patch("onboardrr.monitoring.configured_openbao") as vault,
            patch("onboardrr.monitoring.Beszel", return_value=self.beszel),
            patch.object(Monitoring, "hub") as probe,
        ):
            vault.return_value.fields_with_version.return_value = ({"beszel_identity": "user", "beszel_password": "fixture"}, 1)
            with self.assertRaisesRegex(ValueError, "watcher differs"):
                retire(self.device)
        probe.assert_not_called()
        self.assertIsNone(self.saved())
        self.assertTrue(all(call.args[0] == "/read" for call in self.komodo._request.call_args_list))

    def test_untracked_component_retirement_is_a_noop_without_loading_other_accounts(self):
        retire = configured_monitoring(self.komodo, self.database, retire=True)
        with patch("onboardrr.monitoring.configured_openbao") as vault:
            self.assertEqual(retire(self.device, component="wud")["status"], "absent")
            self.monitoring.save(self.device, self.receipt)
            result = retire(self.device, component="wud", registration=self.receipt)
            self.assertEqual(result["status"], "absent")
            vault.assert_not_called()
        self.komodo._request.assert_not_called()
        self.assertEqual(self.saved(), self.receipt)

    def test_legacy_adoption_records_remaining_work_before_an_offline_removal_and_retry(self):
        retire = configured_monitoring(self.komodo, self.database, retire=True, adopt=True)
        receipt = {**self.receipt, "owned": {"beszel": "recorded"}}
        self.monitoring.save(self.device, receipt)
        self.komodo._request.side_effect = [VARIABLES, central_stack(COMPOSE), central_stack(COMPOSE)]
        self.beszel.system.return_value = None
        self.beszel.retire.side_effect = ValueError("unavailable")
        with (
            patch("onboardrr.monitoring.configured_openbao") as vault,
            patch("onboardrr.monitoring.Beszel", return_value=self.beszel),
            patch.object(Monitoring, "hub", return_value={"prometheus": True}) as probe,
        ):
            vault.return_value.fields_with_version.return_value = ({"beszel_identity": "user", "beszel_password": "fixture"}, 1)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                retire(self.device, registration=receipt)
            self.assertTrue(probe.call_args.args[0]["legacy"])
        pending = self.saved()
        self.assertEqual(pending["owned"], {"beszel": "recorded", "prometheus": True})
        self.beszel.retire.side_effect = None
        self.komodo._request.side_effect = [central_stack(COMPOSE)]
        with patch.object(self.monitoring, "hub", return_value={"prometheus": True}):
            self.assertEqual(self.monitoring.retire(self.device, pending)["status"], "removed")
        self.assertIsNone(self.saved())

    def test_pending_prometheus_reload_does_not_claim_an_operator_job(self):
        self.monitoring.save(self.device, self.receipt)
        self.komodo._request.side_effect = [VARIABLES, self.deployed]
        pending = {**NEW, "prometheus_configured": True}
        with patch.object(self.monitoring, "hub", side_effect=[pending, REGISTERED]) as probe:
            result = self.monitoring.run(self.device, component="prometheus", apply=True)
        self.assertEqual(result["status"], "enrolled")
        self.assertTrue(probe.call_args.kwargs["apply"])
        self.assertEqual(self.saved(), self.receipt)
        self.beszel.system.assert_not_called()

    def test_retirement_keeps_ownership_on_concurrent_edits_or_unconfirmed_save(self):
        self.monitoring.save(self.device, self.receipt)
        concurrent = central_stack(self.desired + "\n# operator change\n", BOUND_ENVIRONMENT)
        for responses, reason in (([self.deployed, concurrent], "concurrently"),
                                  ([self.deployed] * 3, "did not save")):
            with self.subTest(reason=reason), patch.object(self.monitoring, "hub", return_value={"dozzle": True}):
                self.komodo._request.side_effect = responses
                with self.assertRaisesRegex(ValueError, reason):
                    self.monitoring.retire(self.device, self.receipt, component="dozzle")
                self.assertEqual(self.saved(), self.receipt)
        self.assertFalse(any(call.args[0] == "/execute" for call in self.komodo._request.call_args_list))

    def test_saved_enrollment_rejects_address_port_or_hub_drift_without_mutation(self):
        self.monitoring.save(self.device, self.receipt)
        changed = central_stack(self.desired, BOUND_ENVIRONMENT)
        changed["_id"]["$oid"] = "2" * 24
        with patch.object(self.monitoring, "hub", return_value=REGISTERED):
            for variables, stack, reason in (
                (VARIABLES, changed, "monitoring hub"),
                ([{**VARIABLES[0], "value": "192.168.1.88"}, *VARIABLES[1:]], self.deployed, "settings differ"),
                ([VARIABLES[0], {**VARIABLES[1], "value": "2400"}], self.deployed, "settings differ"),
            ):
                self.komodo._request.side_effect = [variables, stack]
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    self.monitoring.run(self.device, component="dozzle", apply=True)
        self.assertEqual(self.saved(), self.receipt)
        self.assertTrue(all(call.args[0] == "/read" for call in self.komodo._request.call_args_list))

    def test_hub_transport_does_not_forward_sensitive_stderr_and_serializes_apply_explicitly(self):
        with patch("onboardrr.monitoring.subprocess.run") as remote:
            remote.side_effect = [OSError("internal fixture"), Mock(stdout='{"error":"unavailable"}'),
                                  Mock(stdout='{"dozzle":true}')]
            with self.assertRaisesRegex(ValueError, "monitoring hub") as caught:
                self.monitoring.hub(REQUEST)
            self.assertNotIn("internal fixture", str(caught.exception))
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.monitoring.hub(REQUEST)
            self.assertTrue(self.monitoring.hub(REQUEST, apply=True)["dozzle"])
        self.assertEqual([json.loads(call.kwargs["input"])["apply"] for call in remote.call_args_list],
                         [False, False, True])
        self.assertIn("StrictHostKeyChecking=yes", remote.call_args.args[0])

    def test_incomplete_or_conflicting_beszel_listing_prevents_mutation_and_late_deletion_requires_a_retry(self):
        item = {"id": "record", "name": "lab-pi", "host": ADDRESS, "port": "45876", "users": ["operator"]}
        found = {"items": [item], "totalItems": 1}
        missing = {"items": [], "totalItems": 0}
        with patch("onboardrr.monitoring.JsonService") as api:
            request = api.return_value.request
            request.return_value = {"record": {"id": "operator"}, "token": "fixture"}
            beszel = Beszel("https://beszel.example", "operator", "fixture")
            request.reset_mock()
            with self.assertRaisesRegex(ValueError, "invalid"):
                beszel.retire("../invalid", "lab-pi", ADDRESS, 45876)
            request.assert_not_called()
            for listing, message in (
                (None, "ambiguous"),
                ({**found, "totalItems": True}, "ambiguous"),
                ({**found, "totalItems": 2}, "ambiguous"),
                ({**found, "items": [{**item, "id": None}]}, "invalid"),
                ({**found, "items": [{**item, "users": "operator"}]}, "invalid"),
                ({**found, "items": [{**item, "host": "192.168.1.55"}]}, "conflicts"),
            ):
                request.return_value = listing
                with self.assertRaisesRegex(ValueError, message):
                    beszel.retire("record", "lab-pi", ADDRESS, 45876)
            self.assertTrue(all(call.args[0] == "GET" for call in request.call_args_list))
            request.side_effect = [found, None, found, missing]
            with self.assertRaisesRegex(ValueError, "still reports"):
                beszel.retire("record", "lab-pi", ADDRESS, 45876)
            beszel.retire("record", "lab-pi", ADDRESS, 45876)
            self.assertEqual(sum(call.args[0] == "DELETE" for call in request.call_args_list), 1)

    def test_configuration_blocks_missing_beszel_credentials_before_any_service_contact(self):
        enroll = configured_monitoring(self.komodo, self.database)
        with patch("onboardrr.monitoring.configured_openbao") as vault, patch("onboardrr.monitoring.Beszel") as service:
            vault.return_value = None
            with self.assertRaisesRegex(ValueError, "OpenBao"):
                enroll(self.device, component="beszel")
            vault.return_value = Mock()
            vault.return_value.fields_with_version.side_effect = [
                ({}, 1), ({"beszel_identity": "user", "beszel_password": ""}, 1),
            ]
            for missing in ("identity", "password"):
                with self.assertRaisesRegex(ValueError, missing):
                    enroll(self.device, component="beszel")
            service.assert_not_called()
            self.komodo._request.assert_not_called()

    def test_concurrent_compose_edit_prevents_wud_claim_and_preserves_operator_configuration(self):
        concurrent = central_stack(COMPOSE, ENVIRONMENT + "EXTRA=operator\n")
        self.komodo._request.side_effect = [VARIABLES, central_stack(COMPOSE), concurrent]
        with patch.object(self.monitoring, "hub", return_value=NEW), self.assertRaisesRegex(ValueError, "concurrently"):
            self.monitoring.run(self.device, component="wud", apply=True)
        self.assertIsNone(self.saved())
        self.assertTrue(all(call.args[0] == "/read" for call in self.komodo._request.call_args_list))

    def test_beszel_replacement_after_enrollment_never_validates_the_old_registration(self):
        enrolled = {**self.receipt, "owned": {"beszel": "recorded"}}
        self.monitoring.save(self.device, enrolled)
        self.komodo._request.side_effect = [VARIABLES, self.deployed]
        self.beszel.system.return_value = {"id": "replacement"}
        with patch.object(self.monitoring, "hub", return_value=REGISTERED), self.assertRaises(ValueError):
            self.monitoring.run(self.device, apply=True, component="beszel")
        self.beszel.enroll.assert_not_called()
        self.assertEqual(self.saved(), enrolled)

    def test_partial_beszel_registration_can_be_verified_again_without_recreating_it(self):
        enrolled = {**self.receipt, "owned": {"beszel": "recorded"}}
        self.monitoring.save(self.device, enrolled)
        self.komodo._request.side_effect = [VARIABLES, self.deployed] * 2
        self.beszel.system.return_value = {"id": "recorded"}
        unavailable = {"beszel_agent": False}
        with patch.object(self.monitoring, "hub", side_effect=[REGISTERED, unavailable, REGISTERED, REGISTERED]):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.monitoring.run(self.device, apply=True, component="beszel")
            self.assertEqual(self.monitoring.run(self.device, apply=True, component="beszel")["status"], "enrolled")
        self.assertEqual(self.saved(), enrolled)
        self.beszel.enroll.assert_not_called()

    def test_dozzle_preview_without_beszel_and_literal_migration_leave_operator_ownership_intact(self):
        before = central_stack(self.desired.replace("tcp://${LAB_PI_IP}:${DOCKER_API_PORT}", f"tcp://{ADDRESS}:2380"),
                               BOUND_ENVIRONMENT)
        self.komodo._request.side_effect = [VARIABLES, before, VARIABLES, before, before, self.deployed, {"success": True}]
        with patch.object(self.monitoring, "hub", return_value=REGISTERED), patch("onboardrr.monitoring.wait_update"):
            preview = self.monitoring.run(self.device, component="dozzle")
            self.assertTrue(preview["stack_update"])
            self.assertEqual(preview["checks"], {"dozzle": True, "docker_api": True})
            self.assertIsNone(self.saved())
            self.assertEqual(self.monitoring.run(self.device, apply=True, component="dozzle")["status"], "enrolled")
        self.assertIsNone(self.saved())
        self.beszel.system.assert_not_called()

    def test_last_beszel_check_verifies_the_new_identifier_and_keeps_the_receipt_on_drift(self):
        self.komodo._request.side_effect = [VARIABLES, self.deployed]
        self.beszel.system.side_effect = [None, {"id": "replacement"}]
        self.beszel.enroll.return_value = "created"
        with patch.object(self.monitoring, "hub", return_value=REGISTERED), self.assertRaises(ValueError):
            self.monitoring.run(self.device, apply=True, component="beszel")
        self.assertEqual(self.saved()["owned"], {"beszel": "created"})

    def test_partial_dozzle_enrollment_retries_only_the_deployment_after_a_lost_response(self):
        stack = central_stack(COMPOSE, BOUND_ENVIRONMENT)
        desired, _ = compose_source(COMPOSE, REQUEST, ADDRESS_KEY, ("dozzle",))
        applied = central_stack(desired, BOUND_ENVIRONMENT)
        self.komodo._request.side_effect = [
            VARIABLES, stack, stack, ValueError("lost reply"),
            VARIABLES, applied, {"success": True},
        ]
        with (
            patch.object(self.monitoring, "hub", side_effect=[NEW, NEW, REGISTERED]),
            patch("onboardrr.monitoring.wait_update") as wait,
        ):
            with self.assertRaisesRegex(ValueError, "lost reply"):
                self.monitoring.run(self.device, apply=True, component="dozzle")
            partial = self.saved()
            self.assertEqual(partial["owned"], {"dozzle": True})
            self.assertEqual(self.monitoring.run(self.device, apply=True, component="dozzle")["status"], "enrolled")
            self.assertEqual(self.saved(), partial)
            wait.assert_called_once()
        mutations = [call.args[1] for call in self.komodo._request.call_args_list if call.args[0] != "/read"]
        self.assertEqual(mutations, ["UpdateStack", "DeployStack"])

    def test_unconfirmed_wud_save_never_deploys_or_claims_existing_operator_fields(self):
        source = self.desired.replace("      " + REQUEST["watcher"] + "_CRON: 0 */6 * * *\n", "")
        stack = central_stack(source, BOUND_ENVIRONMENT)
        self.komodo._request.side_effect = [VARIABLES, stack, stack, stack]
        with patch.object(self.monitoring, "hub", return_value=NEW), self.assertRaisesRegex(ValueError, "did not save"):
            self.monitoring.run(self.device, apply=True, component="wud")
        self.assertEqual(self.saved()["owned"], {"wud-cron": True})
        self.assertFalse(any(call.args[0] == "/execute" for call in self.komodo._request.call_args_list))

    def test_active_dozzle_endpoint_after_retirement_keeps_ownership_until_retry(self):
        self.monitoring.save(self.device, self.receipt)
        stack = central_stack(COMPOSE)
        self.komodo._request.side_effect = [stack, {"success": True}, stack]
        active, inactive = {"dozzle": True}, {"dozzle": False}
        with (
            patch.object(self.monitoring, "hub", side_effect=[active, active, inactive, inactive]),
            patch("onboardrr.monitoring.wait_update") as wait,
        ):
            with self.assertRaisesRegex(ValueError, "still reports"):
                self.monitoring.retire(self.device, self.receipt)
            self.assertEqual(self.saved(), self.receipt)
            self.assertEqual(self.monitoring.retire(self.device, self.receipt)["status"], "removed")
            self.assertIsNone(self.saved())
            wait.assert_called_once()

    def test_non_inline_stacks_block_enrollment_and_retirement_before_hub_access(self):
        self.deployed["config"]["files_on_host"] = True
        self.komodo._request.side_effect = [VARIABLES, self.deployed, self.deployed]
        with patch.object(self.monitoring, "hub") as probe:
            with self.assertRaisesRegex(ValueError, "inline"):
                self.monitoring.run(self.device, apply=True, component="wud")
            with self.assertRaisesRegex(ValueError, "inline"):
                self.monitoring.retire(self.device, self.receipt)
            probe.assert_not_called()

    def test_missing_hub_is_optional_and_invalid_stack_yaml_is_redacted(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(configured_monitoring(self.komodo, self.database))
        enroll = configured_monitoring(self.komodo, self.database)
        self.komodo._request.side_effect = [VARIABLES, central_stack("services: [fixture-private")]
        with patch.object(Monitoring, "hub", return_value=NEW), self.assertRaisesRegex(ValueError, "invalid YAML") as error:
            enroll(self.device, component="wud")
        self.assertNotIn("fixture-private", str(error.exception))
        self.assertIsNone(self.saved())
        self.monitoring.save(self.device, self.receipt)
        retire = configured_monitoring(self.komodo, self.database, retire=True)
        self.komodo._request.side_effect = [central_stack("services: [fixture-private")]
        with patch.object(Monitoring, "hub") as hub_call, self.assertRaisesRegex(ValueError, "invalid YAML") as error:
            retire(self.device, registration=self.receipt, component="dozzle")
        self.assertNotIn("fixture-private", str(error.exception))
        self.assertEqual(self.saved(), self.receipt)
        hub_call.assert_not_called()

    def test_ambiguous_variables_and_invalid_configured_ports_block_enrollment(self):
        for variables, reason in (([*VARIABLES, VARIABLES[0]], "more than one"),
                                  ([VARIABLES[0], {**VARIABLES[1], "value": "23.5"}], "valid TCP port")):
            self.komodo._request.return_value = variables
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                monitoring_variables(self.komodo, DEVICE["name"], None, components=("wud",))


class MonitoringHubProtocolTest(unittest.TestCase):
    def invoke(self, **fields):
        output = StringIO()
        data = {**REQUEST, "project": "hub", **fields}
        with patch("sys.stdin", StringIO(json.dumps(data))), redirect_stdout(output):
            runpy.run_path(hub.__file__, run_name="__main__")
        return json.loads(output.getvalue())

    @patch("socket.create_connection")
    @patch("subprocess.run")
    def test_beszel_only_checks_its_own_endpoint_without_docker(self, command, connect):
        result = self.invoke(components=["beszel"], ports=[None, None, PORTS[2]])
        self.assertEqual(result, {"beszel_agent": True})
        connect.assert_called_once_with((ADDRESS, PORTS[2]), timeout=5)
        command.assert_not_called()

    @patch.dict(os.environ, {"DOCKER_CONTEXT": "external", "DOCKER_HOST": "remote"})
    @patch("subprocess.run")
    def test_docker_reads_local_inventory_and_redacts_hub_failures(self, command):
        command.side_effect = [Mock(stdout=b""), subprocess.CalledProcessError(1, ["docker"], stderr=b"private")]
        request = {"components": ["dozzle"], "retire": ["dozzle"]}
        self.assertEqual(self.invoke(**request), {"dozzle": False})
        env = command.call_args.kwargs["env"]
        self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertNotIn("DOCKER_HOST", env)
        error = self.invoke(**request)["error"]
        self.assertIn("Docker operation failed", error)
        self.assertNotIn("private", error)
