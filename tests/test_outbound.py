import json
import shutil
import tempfile
import unittest
from base64 import b64encode
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr.compose_templates import periphery_template, resolve_values
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.outbound import advance_recovery, recover_outbound
from onboardrr.remote import reconcile as worker
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore


def fixture_key(byte):
    return b64encode(bytes.fromhex("302a300506032b656e032100") + bytes([byte]) * 32).decode()


class OutboundRecoveryTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = directory / "onboardrr.sqlite"
        self.device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
        self.runs = RunStore(database)
        self.run = self.runs.open("lab")["id"]
        self.runs.complete_step(self.run, "ssh")
        self.identifier = "a" * 24
        self.core = Mock()
        self.core.version.return_value = "2.3.4"
        self.core.service.host = "komodo.example.org"
        self.core.service.port = None
        self.key = fixture_key(2)
        self.configured_key = fixture_key(1)
        self.server_config = {"address": "", "enabled": True, "insecure_tls": False}
        self.running = False
        self.local_key = None
        self.owned_network = None
        self.requests = []
        self.fail_start = False
        self.core._request.side_effect = self.request
        self.enterContext(patch("onboardrr.ssh.load_public_key"))
        self.enterContext(patch("onboardrr.ssh.agent_identity", side_effect=lambda key: nullcontext()))
        self.enterContext(patch("onboardrr.ssh.connect", side_effect=lambda *a, **k: nullcontext()))
        self.worker = self.enterContext(patch("onboardrr.ssh.script", side_effect=self.remote))
        self.enterContext(patch("onboardrr.outbound.destination_ipv4", return_value="192.0.2.10"))

    def request(self, route, action, params=None):
        self.requests.append((route, action, params))
        if action == "GetServer":
            return {"_id": {"$oid": self.identifier}, "name": "lab", "template": False,
                    "config": self.server_config.copy(),
                    "info": {"public_key": self.configured_key}}
        if action == "GetCoreInfo":
            return {"public_key": fixture_key(3)}
        if action == "GetServerState":
            return {"status": "Ok" if self.running else "NotOk"}
        if action == "GetPeripheryInformation":
            return {"public_key": self.local_key, "version": "2.3.4"}
        if action == "UpdateServerPublicKey":
            self.assertEqual(params, {"server": self.identifier, "public_key": self.key})
            self.configured_key = params["public_key"]
            return {}
        if action == "UpdateServer":
            self.assertEqual(params, {"id": self.identifier, "config": {"address": "", "enabled": True}})
            self.server_config.update(params["config"])
            return {}
        self.fail(action)

    def remote(self, client, script, payload, *, timeout, entware=False):
        message = json.loads(payload)
        action = message["action"]
        self.requests.append(("ssh", action, None))
        if action == "stage":
            self.local_key = self.key
        if action == "start":
            if self.fail_start:
                raise ValueError("Fixture failed to start")
            self.assertEqual(message["agent_public_key"], self.configured_key)
            self.running = True
        return json.dumps({"public_key": self.local_key, "running": self.running,
                           "compose_mount": "/home/operator/.docker/compose", "owned_network": self.owned_network})

    def recover(self, **options):
        defaults = {"server_id": self.identifier, "expected_version": "2.3.4"}
        return recover_outbound(self.device, self.runs, self.core, known_hosts=None, public_key=None,
                                cifs_source="//goku/compose", nfs_source="goku:/lab", **(defaults | options))

    def test_missing_key_requires_approval_then_resumes_after_start_failure(self):
        self.assertTrue(self.recover()["requires_key_replacement"])
        with self.assertRaisesRegex(ValueError, "--replace-agent-key"):
            self.recover(apply=True)
        self.assertNotIn(("ssh", "stage", None), self.requests)
        self.fail_start = True
        with self.assertRaisesRegex(ValueError, "Fixture failed to start"):
            self.recover(apply=True, replace_agent_key=True)
        self.assertEqual(self.runs.show(self.run)["next_step"], "komodo-registration")
        self.fail_start = False
        self.assertEqual(self.recover(apply=True)["next_step"], "komodo-stacks")
        self.assertEqual(self.recover(apply=True)["next_step"], "komodo-stacks")
        self.assertEqual(sum(route == "/write" for route, _, _ in self.requests), 1)
        resources = self.runs.show(self.run)["resources"]
        self.assertIn(self.identifier, {item["reference"] for item in resources})
        self.assertTrue(all(item["ownership"] == "reused" for item in resources))

    def test_historical_registration_is_reused_without_restarting_active_agent(self):
        self.runs.record_resource(self.run, "komodo-registration", Resource(
            ResourceKind.KOMODO_SERVER, self.identifier, Ownership.CREATED,
        ))
        self.running = True
        self.local_key = self.configured_key
        report = recover_outbound(self.device, self.runs, self.core, apply=True,
                                  known_hosts=None, public_key=None, expected_version="2.3.4",
                                  cifs_source="//goku/compose", nfs_source="goku:/lab")
        self.assertEqual(report["next_step"], "komodo-stacks")
        self.assertEqual([action for route, action, _ in self.requests if route == "ssh"], ["inspect"])
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))
        self.assertEqual([item["kind"] for item in self.runs.show(self.run)["resources"]], ["komodo-server"])

    def test_existing_shared_storage_does_not_grant_deletion_rights_on_recovery(self):
        run = self.runs.show(self.run)
        next_step = advance_recovery(self.runs, run, self.identifier, "lab", "/home/operator/.docker/compose")
        self.assertEqual(next_step, "komodo-stacks")
        resources = self.runs.show(self.run)["resources"]
        self.assertIn(ResourceKind.MOUNT, {item["kind"] for item in resources})
        self.assertIn(ResourceKind.GOKU_FILE, {item["kind"] for item in resources})
        self.assertTrue(all(item["ownership"] == Ownership.REUSED for item in resources))

    def test_key_cannot_be_replaced_on_online_registration(self):
        self.running = True
        self.local_key = self.key
        with self.assertRaisesRegex(ValueError, "offline"):
            self.recover(apply=True, replace_agent_key=True)
        self.assertNotIn(("ssh", "stage", None), self.requests)
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))

    def test_recovery_records_verified_network_by_full_id(self):
        self.running = True
        self.local_key = self.configured_key
        self.owned_network = "a" * 64
        self.recover(apply=True)
        network, = (item for item in self.runs.show(self.run)["resources"] if item["kind"] == "docker-network")
        self.assertEqual((network["reference"], network["ownership"]), (f"lab/{self.owned_network}", "created"))

    def prepare_bootstrap(self, ownership=Ownership.CREATED):
        self.runs.record_resource(self.run, "komodo-registration", Resource(
            ResourceKind.KOMODO_SERVER, self.identifier, ownership,
        ))
        for stage in ("komodo-registration", "goku-files", "linux"):
            self.runs.complete_step(self.run, stage)
        self.server_config.update(address="wss://lab.local:8120", enabled=False)
        self.configured_key = None

    def test_bootstrap_pins_key_before_enabling_and_resumes_without_rotating(self):
        self.prepare_bootstrap()
        self.assertFalse(self.recover(bootstrap=True)["requires_key_replacement"])
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))
        self.fail_start = True
        with self.assertRaisesRegex(ValueError, "Fixture failed to start"):
            self.recover(bootstrap=True, apply=True)
        self.assertEqual(self.runs.show(self.run)["next_step"], "periphery")
        self.fail_start = False
        self.assertEqual(self.recover(bootstrap=True, apply=True)["next_step"], "komodo-stacks")
        self.assertEqual([action for route, action, _ in self.requests if route == "/write"],
                         ["UpdateServerPublicKey", "UpdateServer"])

    def test_bootstrap_refuses_reused_registration(self):
        self.prepare_bootstrap(Ownership.REUSED)
        with self.assertRaisesRegex(ValueError, "server created by this run"):
            self.recover(bootstrap=True, apply=True)
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))

    def test_bootstrap_does_not_replace_an_existing_mismatched_key(self):
        self.prepare_bootstrap()
        self.configured_key = fixture_key(1)
        with self.assertRaisesRegex(ValueError, "does not match the device"):
            self.recover(bootstrap=True, apply=True)
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))

    def test_bootstrap_does_not_enable_a_server_until_komodo_confirms_the_key(self):
        self.prepare_bootstrap()

        def dropped_key(route, action, params=None):
            if action == "UpdateServerPublicKey":
                return {}
            return self.request(route, action, params)

        self.core._request.side_effect = dropped_key
        with self.assertRaisesRegex(ValueError, "did not save"):
            self.recover(bootstrap=True, apply=True)
        self.assertFalse(self.server_config["enabled"])
        self.assertEqual(self.runs.latest("lab")["next_step"], "periphery")
        self.core._request.side_effect = self.request
        self.assertEqual(self.recover(bootstrap=True, apply=True)["status"], "ready")

    def test_bootstrap_does_not_start_when_enabling_the_server_changes_its_key(self):
        self.prepare_bootstrap()

        def intervene(route, action, params=None):
            reply = self.request(route, action, params)
            if action == "UpdateServer":
                self.configured_key = fixture_key(5)
            return reply

        self.core._request.side_effect = intervene
        with self.assertRaisesRegex(ValueError, "did not save"):
            self.recover(bootstrap=True, apply=True)
        self.assertNotIn(("ssh", "start", None), self.requests)
        self.assertEqual(self.runs.latest("lab")["next_step"], "periphery")

    def test_operator_approval_cannot_replace_the_registration_with_a_swapped_local_key(self):
        self.local_key = fixture_key(4)
        previous = self.configured_key
        with self.assertRaisesRegex(ValueError, "changed"):
            self.recover(apply=True, replace_agent_key=True)
        self.assertEqual(self.configured_key, previous)
        self.assertFalse(any(route == "/write" or action == "start" for route, action, _ in self.requests))

    def test_invalid_recovery_options_fail_before_any_remote_operation(self):
        for options, message in (
            ({"expected_version": "2.3.5"}, "Core 2"),
            ({"replace_agent_key": True}, "apply"),
            ({"bootstrap": True, "replace_agent_key": True, "apply": True}, "separately"),
            ({"server_id": None}, "verified Komodo server ID"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.recover(**options)
        self.prepare_bootstrap()
        with self.assertRaisesRegex(ValueError, "recorded registration"):
            self.recover(server_id="b" * 24)
        self.assertEqual(self.requests, [])

    def test_rejects_untrusted_registration_and_invalid_local_key_before_staging(self):
        for config in ({"insecure_tls": True}, {"address": "wss://foreign.example"}, {"enabled": False}):
            with self.subTest(config=config), patch.dict(self.server_config, config), self.assertRaisesRegex(
                ValueError, "verified outbound server"
            ):
                self.recover(apply=True, replace_agent_key=True)
        self.worker.assert_not_called()
        for invalid in ("not-base64", b64encode(b"0" * 44).decode()):
            self.local_key = invalid
            with self.assertRaisesRegex(ValueError, "X25519"):
                self.recover(apply=True, replace_agent_key=True)
        self.assertFalse(any(route == "/write" or action == "stage" for route, action, _ in self.requests))

    def test_remote_errors_and_invalid_workspace_do_not_authorize_key_replacement(self):
        mount = "/home/operator/.docker/compose"
        for response, message in (
            ({"error": "Unsafe host configuration"}, "Unsafe host"),
            (None, "Periphery"),
            ({"compose_mount": None}, "Compose mount"),
            ({"compose_mount": "/home/../.docker/compose"}, "Compose mount"),
            ({"compose_mount": ".docker/compose"}, "Compose mount"),
            ({"compose_mount": mount, "running": False}, "Periphery"),
            ({"compose_mount": mount, "running": "false", "public_key": None}, "Periphery"),
            ({"compose_mount": mount, "running": True, "public_key": None}, "Periphery"),
            ({"compose_mount": mount, "running": False, "public_key": None, "owned_network": []}, "Periphery"),
        ):
            self.worker.side_effect = [json.dumps(response)]
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, message):
                self.recover(apply=True, replace_agent_key=True)
        self.assertFalse(any(route == "/write" for route, _, _ in self.requests))
        self.assertEqual(self.runs.latest("lab")["next_step"], "komodo-registration")

    def test_staged_workspace_must_match_inspection_before_replacing_the_key(self):
        def move(*args, **kwargs):
            reply = self.remote(*args, **kwargs)
            if self.requests[-1][1] == "stage":
                return json.dumps({**json.loads(reply), "compose_mount": "/home/other/.docker/compose"})
            return reply

        self.worker.side_effect = move
        with self.assertRaisesRegex(ValueError, "Compose mount"):
            self.recover(apply=True, replace_agent_key=True)
        self.assertFalse(any(route == "/write" or action == "start" for route, action, _ in self.requests))
        self.assertEqual(self.runs.latest("lab")["next_step"], "komodo-registration")

    def test_mismatched_start_receipt_cannot_complete_recovery(self):
        self.prepare_bootstrap()

        def changed_key(*args, **kwargs):
            reply = self.remote(*args, **kwargs)
            if self.requests[-1][1] == "start":
                return json.dumps({**json.loads(reply), "public_key": fixture_key(5)})
            return reply

        self.worker.side_effect = changed_key
        with self.assertRaisesRegex(ValueError, "key changed"):
            self.recover(apply=True, bootstrap=True)
        self.assertEqual(self.runs.latest("lab")["next_step"], "periphery")
        self.worker.side_effect = self.remote
        self.assertEqual(self.recover(apply=True, bootstrap=True)["status"], "ready")
        self.assertEqual(self.requests.count(("ssh", "start", None)), 1)

    def test_key_replacement_rechecks_registration_and_offline_state_after_staging(self):
        def intervene(*args, **kwargs):
            reply = self.remote(*args, **kwargs)
            if self.requests[-1][1] == "stage":
                if online:
                    self.running = True
                else:
                    self.configured_key = fixture_key(4)
            return reply

        self.worker.side_effect = intervene
        for online, message in ((False, "changed"), (True, "offline")):
            with self.subTest(online=online), self.assertRaisesRegex(ValueError, message):
                self.recover(apply=True, replace_agent_key=True)
        self.assertFalse(any(route == "/write" or action == "start" for route, action, _ in self.requests))
        self.assertEqual(self.configured_key, fixture_key(4))

    def test_registration_timeout_and_identity_mismatch_leave_the_run_resumable(self):
        self.local_key = self.configured_key
        self.running = True

        def offline(route, action, params=None):
            if action == "GetServerState":
                return {"status": "NotOk"}
            return self.request(route, action, params)

        self.core._request.side_effect = offline
        with (
            patch("onboardrr.outbound.time.monotonic", side_effect=[1, 2, 62]),
            patch("onboardrr.outbound.time.sleep") as wait,
            self.assertRaisesRegex(ValueError, "did not report"),
        ):
            self.recover(apply=True)
        wait.assert_called_once_with(2)
        self.assertEqual(self.runs.latest("lab")["next_step"], "komodo-registration")

        def mismatched(route, action, params=None):
            if action == "GetPeripheryInformation":
                return {"public_key": fixture_key(9), "version": "2.3.4"}
            return self.request(route, action, params)

        self.core._request.side_effect = mismatched
        with self.assertRaisesRegex(ValueError, "active Komodo connection"):
            self.recover(apply=True)
        self.assertEqual(self.runs.latest("lab")["next_step"], "komodo-registration")
        self.core._request.side_effect = self.request
        self.assertEqual(self.recover(apply=True)["next_step"], "komodo-stacks")
        self.assertFalse(any(route == "/write" or action == "start" for route, action, _ in self.requests))

    def test_primary_nas_waits_for_storage_and_uses_entware_with_the_discovered_core_version(self):
        database = self.runs.database.with_name("nas.db")
        self.device = Inventory(database).add("lab", "lab.local", "operator", 22, NAS_PROFILE)
        self.runs = RunStore(database)
        self.run = self.runs.open("lab")["id"]
        with self.assertRaisesRegex(ValueError, "SSH enrollment"):
            self.recover(apply=True)
        self.runs.complete_step(self.run, "ssh")
        with self.assertRaisesRegex(ValueError, "storage checks"):
            self.recover(apply=True)
        self.worker.assert_not_called()
        self.runs.complete_step(self.run, "nas-prepare")
        self.prepare_bootstrap()
        self.core.service.host, self.core.service.port = "2001:db8::1", 8443
        with patch("onboardrr.outbound.storage_endpoint") as storage:
            storage.return_value.name = "lab"
            result = self.recover(bootstrap=True, expected_version=None, apply=True)
        self.assertEqual(result["next_step"], "komodo-stacks")
        for call in self.worker.call_args_list:
            self.assertTrue(call.kwargs["entware"])
            request = json.loads(call.args[2])
            self.assertTrue(request["nas"] and request["local_storage"] and request["local_mode"])
            self.assertEqual(request["core_url"], "https://[2001:db8::1]:8443")
            self.assertEqual(request["version"], "2.3.4")

    def test_unconfirmed_start_is_retried_without_claiming_an_unverified_network(self):
        self.prepare_bootstrap()
        self.owned_network = "a" * 12

        def stopped(*args, **kwargs):
            reply = self.remote(*args, **kwargs)
            if self.requests[-1][1] == "start":
                self.running = False
                return json.dumps({**json.loads(reply), "running": False})
            return reply

        self.worker.side_effect = stopped
        with self.assertRaisesRegex(ValueError, "did not start"):
            self.recover(apply=True, bootstrap=True)
        self.assertEqual(self.runs.latest("lab")["next_step"], "periphery")
        self.worker.side_effect = self.remote
        self.assertEqual(self.recover(apply=True, bootstrap=True)["next_step"], "komodo-stacks")
        self.assertEqual([action for route, action, _ in self.requests if route == "/write"],
                         ["UpdateServerPublicKey", "UpdateServer"])
        self.assertEqual([item["kind"] for item in self.runs.show(self.run)["resources"]], ["komodo-server"])


class OutboundWorkerTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required to test X25519 key generation")
    def test_worker_stages_private_key_once_and_refuses_untrusted_mounts(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = {"action": "stage", "device": "lab", "version": "2.3.4",
                   "device_id": "fixture-device-id",
                   "core_url": "https://komodo.example.org", "core_public_key": fixture_key(3),
                   "docker_host_ip": "192.0.2.10",
                   "cifs_source": "//goku/compose", "nfs_source": "goku:/lab"}
        request["compose"] = resolve_values(periphery_template(), {
            "HOSTNAME": request["device"], "KOMODO_VERSION": request["version"],
            "PERIPHERY_CORE_PUBLIC_KEYS": request["core_public_key"], "URL_KOMODO": request["core_url"],
        })
        with patch.object(worker.Path, "home", return_value=home), patch.object(worker, "mount_matches") as mount:
            mount.return_value = False
            with self.assertRaisesRegex(ValueError, "active and persistent"):
                worker.recover_outbound(request)
            mount.return_value = True
            with patch.object(worker, "output", return_value=""):
                first = worker.recover_outbound(request)
                second = worker.recover_outbound(request)
                staged = home / ".docker/compose/compose.komodo.yml"
                tcp_labels = json.loads(staged.read_text())["services"]["komodo-agent"]["labels"]
                self.assertEqual(tcp_labels["kuma.__docker"], '"lab", "192.0.2.10"')
                staged_config = json.loads(staged.read_text())
                staged_config["services"]["komodo-agent"]["labels"]["kuma.__docker"] = '"lab", "socket", "/var/run/docker.sock"'
                staged.write_text(json.dumps(staged_config))
                worker.recover_outbound(request)
        self.assertEqual(first["public_key"], second["public_key"])
        root = home / ".config" / "onboardrr" / "periphery"
        self.assertEqual((root / "keys" / "periphery.key").stat().st_mode & 0o777, 0o600)
        compose = home / ".docker/compose/compose.komodo.yml"
        self.assertEqual(compose.stat().st_mode & 0o777, 0o600)
        self.assertFalse((root / "compose.yaml").exists())
        labels = json.loads(compose.read_text())["services"]["komodo-agent"]["labels"]
        self.assertEqual(labels["docker.stack"], "baseline")
        self.assertEqual(labels["homepage.group"], "Docker lab")
        self.assertEqual(labels["kuma.__docker"], '"lab", "192.0.2.10"')
        self.assertEqual(labels["wud.tag.include"], r"^\d+\.\d+\.\d+$$")
