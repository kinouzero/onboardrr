import unittest
from unittest.mock import Mock, call, patch

from onboardrr.http_json import HttpStatusError
from onboardrr.stacks import baseline_address, ensure_host_value, wait_update


class BaselineAddressTest(unittest.TestCase):
    def test_core_ip_secret_is_validated_against_the_host_vault_entry(self):
        bao = Mock()
        bao.read.return_value = ("192.168.1.4",)
        self.assertEqual(baseline_address({"name": "lab"}, bao, {}, {"LAB_IP"}), "192.168.1.4")
        bao.read.assert_called_once_with("lab/IP", "value")
        bao.create.assert_not_called()

    def test_new_ip_comes_from_the_inventory_target_and_must_be_private(self):
        bao = Mock()
        bao.read.side_effect = HttpStatusError("OpenBao", "KV read", 404)
        self.assertEqual(baseline_address({"name": "lab", "host": "10.0.0.8"}, bao, {}, set()), "10.0.0.8")
        with self.assertRaisesRegex(ValueError, "private LAN IPv4"):
            baseline_address({"name": "lab", "host": "203.0.113.8"}, bao, {}, set())
        with self.assertRaisesRegex(ValueError, "validate the configured Komodo secret"):
            baseline_address({"name": "lab", "host": "10.0.0.8"}, bao, {}, {"LAB_IP"})

    def test_openbao_ip_write_rejects_a_hostname_or_a_number(self):
        bao = Mock()
        for value in ("lab.local", 167772168):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "literal LAN IPv4"):
                ensure_host_value(bao, "lab", "IP", value)
        bao.create.assert_not_called()

    def test_legacy_host_ip_can_supply_the_canonical_address(self):
        bao = Mock()
        bao.read.side_effect = [HttpStatusError("OpenBao", "KV read", 404), ("10.0.0.8",)]
        self.assertEqual(baseline_address({"name": "lab"}, bao, {}, {"LAB_IP"}), "10.0.0.8")
        self.assertEqual([call.args for call in bao.read.call_args_list], [("lab/IP", "value"), ("lab/HOST_IP", "value")])

    def test_existing_hostname_must_be_the_registered_device_before_any_write(self):
        bao = Mock()
        with self.assertRaisesRegex(ValueError, "DNS label"):
            ensure_host_value(bao, "a/b", "HOSTNAME", "lab")
        bao.read.assert_not_called()
        bao.read.return_value = ("other",)
        with self.assertRaisesRegex(ValueError, "inventory name"):
            ensure_host_value(bao, "lab", "HOSTNAME", "lab")
        bao.create.assert_not_called()

    def test_create_conflict_is_idempotent_only_if_the_value_matches(self):
        for status, stored in ((400, "lab"), (409, "lab"), (409, "other"), (403, "lab")):
            with self.subTest(status=status, stored=stored):
                bao = Mock()
                bao.read.side_effect = [HttpStatusError("OpenBao", "read", 404), (stored,)]
                bao.create.side_effect = HttpStatusError("OpenBao", "create", status)
                if stored == "lab" and status != 403:
                    ensure_host_value(bao, "lab", "HOSTNAME", "lab")
                else:
                    with self.assertRaises(HttpStatusError) as error:
                        ensure_host_value(bao, "lab", "HOSTNAME", "lab")
                    self.assertEqual(error.exception.status, status)
                bao.create.assert_called_once_with("lab/HOSTNAME", {"value": "lab"})
                self.assertEqual(bao.read.call_count, 1 if status == 403 else 2)

    def test_confirmed_host_address_is_never_rewritten(self):
        bao = Mock()
        bao.read.return_value = ("10.0.0.8",)
        ensure_host_value(bao, "lab", "IP", "10.0.0.8")
        bao.create.assert_not_called()

    def test_address_mismatch_and_unreadable_vault_never_fall_back_to_dns(self):
        bao = Mock()
        with patch("onboardrr.stacks.destination_ipv4") as resolve:
            bao.read.return_value = ("10.0.0.8",)
            with self.assertRaisesRegex(ValueError, "differs"):
                baseline_address({"name": "lab-pi"}, bao, {"LAB_PI_IP": "10.0.0.9"}, set())
            with self.assertRaisesRegex(ValueError, "changed"):
                ensure_host_value(bao, "lab-pi", "IP", "10.0.0.9")
            bao.read.side_effect = HttpStatusError("OpenBao", "read", 403)
            with self.assertRaises(HttpStatusError):
                baseline_address({"name": "lab-pi"}, bao, {}, set())
            resolve.assert_not_called()
        bao.create.assert_not_called()

    def test_missing_vault_value_prefers_komodo_then_requires_a_resolvable_host(self):
        bao = Mock()
        bao.read.side_effect = HttpStatusError("OpenBao", "read", 404)
        device = {"name": "lab-pi", "host": "lab-pi.local"}
        with patch("onboardrr.stacks.destination_ipv4", side_effect=ValueError("ambiguous")) as resolve:
            self.assertEqual(baseline_address(device, bao, {"LAB_PI_IP": "10.0.0.8"}, set()), "10.0.0.8")
            resolve.assert_not_called()
            with self.assertRaisesRegex(ValueError, "hosts/lab-pi/IP"):
                baseline_address(device, bao, {}, set())


class StackUpdateTest(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.identifier = "a" * 24
        self.pending = {"_id": {"$oid": self.identifier}, "status": "InProgress", "success": True}
        self.done = {**self.pending, "status": "Complete"}
        self.sleep = self.enterContext(patch("onboardrr.stacks.sleep"))
        self.enterContext(patch("onboardrr.stacks.monotonic", return_value=10))

    def test_waits_for_the_accepted_update_without_resubmitting_the_operation(self):
        self.api._request.side_effect = [self.pending, self.done]
        wait_update(self.api, self.pending, 30)
        self.assertEqual(self.api._request.call_args_list, [call("/read", "GetUpdate", {"id": self.identifier})] * 2)

    def test_expired_operation_never_sleeps_or_queries_komodo(self):
        with self.assertRaisesRegex(ValueError, "did not complete"):
            wait_update(self.api, self.pending, 10)
        self.sleep.assert_not_called()
        self.api._request.assert_not_called()

    def test_only_a_well_formed_acceptance_can_start_polling(self):
        self.api._request.return_value = self.done
        for response in (None, {}, {**self.pending, "_id": None}, {**self.pending, "success": "false"},
                         {**self.pending, "success": False}, {"_id": self.pending["_id"], "success": True}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                wait_update(self.api, response, 30)
        self.api._request.assert_not_called()

    def test_an_unrelated_failed_or_invalid_result_cannot_complete_this_operation(self):
        for result in (None, {}, {**self.done, "success": False}, {**self.done, "success": "false"},
                       {**self.done, "_id": {"$oid": "b" * 24}}):
            self.api._request.return_value = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                wait_update(self.api, self.pending, 30)


class LocalBaselineTest(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.compose = self.directory / "compose.baseline.yml"
        self.settings = self.directory / "baseline.env"
        self.komodo = self.directory / "compose.komodo.yml"

    def test_combines_the_configured_agents_without_changing_stack_labels_or_volumes(self):
        from onboardrr.baseline import merge_agents
        from onboardrr.platform_stacks import stack_payload

        model = {"name": "baseline", "networks": {"default": {}}, "services": {}}
        merge_agents(model, {
            "komodo": """
services:
  komodo-agent:
    image: ghcr.io/moghtech/komodo-periphery:2.3.4
    labels:
      docker.stack: komodo
      kuma.__docker: old
    volumes:
      - type: volume
        source: komodo_data
        target: /data
volumes:
  komodo_data: {}
""",
            "secrets": """
services:
  openbao:
    image: unused/server
  openbao-agent-compose:
    image: ghcr.io/openbao/openbao:2.7.2
    labels:
      docker.stack: secrets
      kuma.__docker: old
    networks: [openbao]
networks:
  openbao:
    external: true
""",
        })
        self.assertEqual(set(model["services"]), {"komodo-agent", "openbao-agent-compose"})
        self.assertEqual(model["volumes"]["komodo_data"], {"name": "komodo_komodo_data", "external": True})
        self.assertIn("openbao", model["networks"])
        request = stack_payload(model, "baseline", "lab", False)
        self.assertIn('"${HOSTNAME}", "${HOST_IP}"', request["compose"])
        self.assertIn("docker.stack: komodo", request["compose"])
        self.assertIn("docker.stack: secrets", request["compose"])

    def test_failed_promotion_restores_the_old_agent_and_manifest(self):
        import hashlib
        import subprocess

        from onboardrr.remote.platform_stack import atomic_file, baseline_transaction

        atomic_file(self.compose, "old baseline")
        atomic_file(self.settings, "old settings")
        atomic_file(self.komodo, "old agent")
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        recorded = {"komodo-agent": {"id": "old-container", "running": True}}
        migrated = {"komodo-agent": {"id": "replacement", "running": False}}

        def execute(command, **_options):
            if "up" in command:
                raise subprocess.CalledProcessError(1, command)

        with (
            patch("onboardrr.remote.platform_stack.subprocess.run", side_effect=execute) as run,
            patch("onboardrr.remote.platform_stack.baseline_state", return_value=({}, {}, {}, migrated)),
            self.assertRaisesRegex(ValueError, "previous Compose files and agents were restored"),
        ):
            baseline_transaction(self.compose, self.settings, "desired baseline", "desired settings",
                                 digest("old baseline"), ["komodo-agent"], recorded, {},
                                 ["docker", "compose"], ["docker"], {}, self.directory,
                                 {"komodo": {"digest": digest("old agent"), "compose": None}})
        self.assertEqual(self.compose.read_text(), "old baseline")
        self.assertEqual(self.settings.read_text(), "old settings")
        self.assertEqual(self.komodo.read_text(), "old agent")
        self.assertEqual([call.args[0] for call in run.call_args_list if "compose" not in call.args[0]], [
            ["docker", "rename", "old-container", "komodo-agent-before-baseline"],
            ["docker", "stop", "old-container"],
            ["docker", "rm", "--force", "replacement"],
            ["docker", "rename", "old-container", "komodo-agent"],
            ["docker", "start", "old-container"],
        ])

    def test_promotes_only_recognized_agents_and_detects_legacy_workloads(self):
        import json

        from onboardrr.remote.platform_stack import atomic_file, baseline_state

        atomic_file(self.komodo, "fixture manifest")
        rows = [
            {"name": "/komodo-agent", "id": "agent", "running": True, "labels": {
                "com.docker.compose.project": "komodo", "com.docker.compose.service": "komodo-agent",
                "com.docker.compose.project.config_files": str(self.komodo),
            }},
            {"name": "/foreign-docker-api", "id": "docker", "running": True, "labels": {
                "com.docker.compose.project": "docker", "com.docker.compose.service": "docker-api",
            }},
        ]
        with patch("onboardrr.remote.platform_stack.subprocess.check_output",
                   side_effect=["agent\ndocker", "\n".join(map(json.dumps, rows))]):
            agents, moving, conflicts, local = baseline_state(["docker"], {}, self.compose)
        self.assertEqual(agents, {"komodo": "fixture manifest"})
        self.assertEqual(set(moving), {"komodo-agent"})
        self.assertEqual(set(conflicts), {"docker-api"})
        self.assertFalse(local)
