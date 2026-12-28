import json
import tempfile
import unittest
from base64 import b64encode
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

from onboardrr import ssh
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, Inventory
from onboardrr.komodo import (
    Komodo,
    add_resource_tags,
    adopt_legacy_periphery,
    create_periphery_passkey,
    legacy_periphery,
    periphery_address,
    register_device,
)
from onboardrr.remote.periphery_identity import identity
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore

SERVER_ID = "0123456789abcdef01234567"
TAG_ID = "aaaaaaaaaaaaaaaaaaaaaaaa"
ADDRESS = "wss://lab.local:8120"
PASSKEY = "fixture-passkey"


class ExistingPeripheryTest(unittest.TestCase):
    def setUp(self):
        self.device = {"name": "lab", "profile": PROFILE}
        self.server = {"name": "lab", "id": SERVER_ID, "info": {"state": "Ok", "address": "https://192.0.2.10:8120"}}
        self.config = {"address": self.server["info"]["address"], "enabled": True, "insecure_tls": False}
        self.public = b64encode(bytes.fromhex("302a300506032b656e032100") + b"a" * 32).decode()
        self.active = {"public_key": self.public, "docker_connected": True}
        self.bao = Mock()
        self.bao.read.return_value = (PASSKEY,)
        self.enterContext(patch.object(ssh, "load_public_key"))
        self.enterContext(patch.object(ssh, "agent_identity", return_value=nullcontext()))
        self.enterContext(patch.object(ssh, "connect", return_value=nullcontext()))
        self.probe = self.enterContext(patch.object(ssh, "script", return_value=json.dumps({"public_key": self.public})))

    def verify(self):
        api = Mock()
        api._request.side_effect = [
            [self.server],
            {"name": "lab", "_id": {"$oid": SERVER_ID}, "template": False, "config": self.config},
            self.active,
        ]
        result = legacy_periphery(api, self.device, 8120, None, "fixture.pub", self.bao)
        self.assertEqual([request.args[0] for request in api._request.call_args_list], ["/read"] * 3)
        return result

    def test_inbound_matches_the_live_key_before_reusing_the_server(self):
        result = self.verify()
        self.bao.read.assert_called_once_with("deployments/periphery/lab", "passkey")
        self.assertEqual(json.loads(self.probe.call_args.args[2]), {"address": "192.0.2.10", "passkey": PASSKEY})
        self.assertEqual(result, {"server_id": SERVER_ID, "registration": "legacy-inbound",
                                  "address": "https://192.0.2.10:8120"})

    def test_nas_outbound_checks_the_local_identity_without_reading_a_passkey(self):
        self.device["profile"] = NAS_PROFILE
        self.server["info"]["address"] = self.config["address"] = ""
        self.assertEqual(self.verify()["registration"], "existing-outbound")
        self.bao.read.assert_not_called()
        self.assertTrue(self.probe.call_args.kwargs["entware"])
        self.assertEqual(json.loads(self.probe.call_args.args[2]), {"outbound": "lab"})

    def test_endpoint_drift_or_unavailable_server_stops_before_reading_secrets(self):
        for info, reason in (({"address": "https://lab.local:8120"}, "IP address"),
                             ({"address": "https://192.0.2.10:8121"}, "endpoint differs"),
                             ({"address": "https://192.0.2.11:8120"}, "changed"),
                             ({"state": "NotOk"}, "not ready")):
            with self.subTest(info=info), patch.dict(self.server["info"], info), self.assertRaisesRegex(ValueError, reason):
                self.verify()
        self.bao.read.assert_not_called()
        self.probe.assert_not_called()

    def test_disconnected_docker_or_a_different_host_key_prevents_adoption(self):
        other = b64encode(bytes.fromhex("302a300506032b656e032100") + b"b" * 32).decode()
        for state in ({"docker_connected": False}, {"public_key": other}):
            with self.subTest(state=state), patch.dict(self.active, state), self.assertRaisesRegex(ValueError, "identities"):
                self.verify()
        self.probe.return_value = json.dumps({"error": "Agent unavailable"})
        with self.assertRaisesRegex(ValueError, "Agent unavailable"):
            self.verify()

    def test_unavailable_outbound_or_unverifiable_inbound_agent_is_not_probed(self):
        self.bao = None
        with self.assertRaisesRegex(ValueError, "OpenBao"):
            self.verify()
        self.device["profile"] = NAS_PROFILE
        self.server["info"].update(address="", state="NotOk")
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.verify()
        self.probe.assert_not_called()


class KomodoTest(unittest.TestCase):
    def setUp(self):
        self.komodo = Komodo("https://komodo.example:8443", "fixture-key", "fixture-api-secret")

    def test_unavailable_credentials_and_unknown_core_version_block_setup(self):
        for key, secret in (("", "fixture"), ("fixture", "")):
            with self.assertRaisesRegex(ValueError, "credentials"):
                Komodo("https://komodo.example", key, secret)
        with patch.object(self.komodo, "_request", side_effect=[None, {"version": ""}, {"version": 1}]):
            for _ in range(3):
                with self.assertRaisesRegex(ValueError, "Core version"):
                    self.komodo.version()

    def test_tags_are_not_created_again_after_an_unresolved_conflict(self):
        invalid = {"name": "rpi", "id": "invalid"}
        conflict = HttpStatusError("Komodo", "CreateTag", 409)
        with patch.object(self.komodo, "_request", side_effect=[[invalid, invalid], [invalid], [], conflict, []]) as rpc:
            add_resource_tags(self.komodo, "Server", SERVER_ID, [])
            rpc.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Multiple"):
                self.komodo.tag_id("rpi")
            with self.assertRaisesRegex(ValueError, "valid ID"):
                self.komodo.tag_id("rpi")
            with self.assertRaises(HttpStatusError) as failure:
                self.komodo.tag_id("rpi")
            self.assertIs(failure.exception, conflict)
            self.assertEqual([item.args[1] for item in rpc.call_args_list if item.args[0] == "/write"], ["CreateTag"])

    def test_passkey_recovery_is_limited_to_expected_write_conflicts_and_propagates_read_errors(self):
        for write, read, reason in ((503, None, "503"), (409, 403, "403"), (400, 404, "refused")):
            bao = Mock()
            bao.create.side_effect = HttpStatusError("OpenBao", "create", write)
            if read:
                bao.read.side_effect = HttpStatusError("OpenBao", "read", read)
            with self.subTest(write=write, read=read), self.assertRaisesRegex(ValueError, reason):
                create_periphery_passkey(bao, "deployments/periphery/lab")
            self.assertEqual(bao.read.call_count, int(read is not None))
            bao.create.assert_called_once()

    def test_legacy_adoption_reuses_the_server_and_resumes_without_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "inventory.sqlite3"
            device = Inventory(db).add("lab", "lab.local", "operator", 22, PROFILE)
            runs = RunStore(db)
            run_id = runs.open("lab")["id"]
            runs.complete_step(run_id, "ssh")
            self.komodo.version = Mock(return_value="2.3.4")
            verified = {"server_id": SERVER_ID, "address": "https://192.0.2.10:8120", "registration": "legacy-inbound"}
            with patch("onboardrr.komodo.legacy_periphery", return_value=verified), patch.object(
                self.komodo, "_request"
            ) as request:
                first = adopt_legacy_periphery(self.komodo, device, "2.3.4", 8120, None, None, None, runs)
                second = adopt_legacy_periphery(self.komodo, device, "2.3.4", 8120, None, None, None, runs)
            self.assertEqual(first, second)
            self.assertEqual(first["next_step"], "komodo-stacks")
            self.assertEqual([(item["kind"], item["ownership"]) for item in first["resources"]],
                             [("komodo-server", Ownership.REUSED)])
            request.assert_not_called()

    @patch("onboardrr.remote.periphery_identity.subprocess.check_output")
    def test_agent_probe_rejects_a_passkey_mismatch_and_returns_only_the_public_key(self, command):
        interfaces = json.dumps([{"addr_info": [{"local": "192.0.2.10"}]}])
        container = json.dumps([{
            "Id": "container-id", "State": {"Running": True},
            "Config": {"Image": "ghcr.io/moghtech/komodo-periphery:2.3.4", "Env": [
                "PERIPHERY_PRIVATE_KEY=file:/config/agent.pem", f"PERIPHERY_PASSKEYS={PASSKEY}",
            ]},
        }])
        command.side_effect = [interfaces, container, interfaces, container, b"public-key"]
        with self.assertRaises(ValueError):
            identity("different", "192.0.2.10")
        self.assertEqual(command.call_count, 2)
        self.assertEqual(identity(PASSKEY, "192.0.2.10"), {"public_key": "cHVibGljLWtleQ=="})
        self.assertIn("-pubout", command.call_args.args[0])

    def test_registration_creates_a_missing_passkey_only_for_a_new_server(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            runs = RunStore(database)
            run = runs.open("lab")
            bao = Mock()
            missing = HttpStatusError("OpenBao", "KV read", 404)
            bao.read.side_effect = [missing, missing, (PASSKEY,), (PASSKEY,)]
            with (
                patch.object(self.komodo, "version", return_value="2.3.4"),
                patch.object(self.komodo, "existing_server", side_effect=[{"id": SERVER_ID}, None]),
                patch.object(self.komodo, "register", return_value=(SERVER_ID, Ownership.REUSED)) as register,
                patch("onboardrr.komodo.token_urlsafe", return_value=PASSKEY),
            ):
                with self.assertRaisesRegex(ValueError, "SSH enrollment"):
                    register_device(self.komodo, device, ADDRESS, "2.3.4", "", runs, openbao=bao)
                bao.read.assert_not_called()
                runs.complete_step(run["id"], "ssh")
                with self.assertRaisesRegex(ValueError, "Restore the existing Periphery passkey"):
                    register_device(self.komodo, device, ADDRESS, "2.3.4", "", runs, openbao=bao)
                bao.create.assert_not_called()
                register.assert_not_called()
                done = register_device(self.komodo, device, ADDRESS, "2.3.4", "", runs, openbao=bao)
                self.assertEqual(done["next_step"], "goku-files")
                register.assert_called_once_with("lab", ADDRESS, PASSKEY)
                self.assertEqual(register_device(self.komodo, device, ADDRESS, "2.3.4", "", runs, openbao=bao), done)
                bao.create.assert_called_once_with("deployments/periphery/lab", {"passkey": PASSKEY})

    def test_passkey_creation_uses_a_concurrently_created_record(self):
        bao = Mock()
        bao.create.side_effect = HttpStatusError("OpenBao", "KV create", 403)
        path = "deployments/periphery/lab"
        bao.read.return_value = (PASSKEY,)
        self.assertEqual(create_periphery_passkey(bao, path), PASSKEY)
        bao.read.side_effect = HttpStatusError("OpenBao", "KV read", 404)
        with self.assertRaisesRegex(ValueError, "needs OpenBao create permission"):
            create_periphery_passkey(bao, path)

    def test_rpc_uses_only_the_configured_https_origin_and_rejects_redirects(self):
        with patch("onboardrr.http_json.http.client.HTTPSConnection") as factory:
            connection = factory.return_value
            connection.getresponse.return_value.status = 302
            with self.assertRaisesRegex(ValueError, "HTTP 302"):
                self.komodo.version()
            factory.assert_called_once_with("komodo.example", 8443, timeout=10)
            request = connection.request.call_args
            self.assertEqual(request.args, ("POST", "/read"))
            self.assertEqual(json.loads(request.kwargs["body"]), {"type": "GetVersion", "params": {}})
            self.assertEqual(request.kwargs["headers"]["X-Api-Secret"], "fixture-api-secret")
            connection.close.assert_called_once()

    def test_read_recovers_from_a_timeout_and_a_gateway_restart(self):
        with (patch("onboardrr.http_json.http.client.HTTPSConnection") as factory,
              patch("onboardrr.komodo.sleep") as pause):
            retry = Mock(status=503)
            success = Mock(status=200)
            success.read.return_value = b'{"version":"2.3.4"}'
            connection = factory.return_value
            connection.getresponse.side_effect = [TimeoutError(), retry, success]
            self.assertEqual(self.komodo.version(), "2.3.4")
            self.assertEqual([call.args[0] for call in pause.call_args_list], [2, 5])
            self.assertEqual(connection.close.call_count, 3)

    def test_deployment_is_submitted_once_if_the_response_is_lost(self):
        with (patch("onboardrr.http_json.http.client.HTTPSConnection") as factory,
              patch("onboardrr.komodo.sleep") as pause):
            connection = factory.return_value
            connection.getresponse.side_effect = TimeoutError()
            with self.assertRaisesRegex(ValueError, "DeployStack could not complete over HTTPS"):
                self.komodo._request("/execute", "DeployStack", {"stack": "lab"})
            connection.request.assert_called_once()
            pause.assert_not_called()

    def test_sync_periphery_ip_previews_and_updates_only_the_address(self):
        old = "https://192.0.2.10:8120/"
        new = "https://192.0.2.20:8120/"
        servers = [{"id": SERVER_ID, "name": "lab", "info": {"address": old}}]
        before = {"config": {"address": old, "enabled": True, "passkey": PASSKEY}}
        after = {"config": {**before["config"], "address": new}}
        with patch.object(self.komodo, "_request", side_effect=[servers, before, servers, before, {}, after]) as rpc:
            self.assertEqual(self.komodo.sync_periphery_ip("lab", "192.0.2.20", apply=False),
                             {"komodo_periphery_address": new})
            self.assertTrue(all(request.args[0] == "/read" for request in rpc.call_args_list))
            self.assertEqual(self.komodo.sync_periphery_ip("lab", "192.0.2.20", apply=True),
                             {"komodo_periphery_address": new})
        self.assertEqual(rpc.call_args_list[-2:], [
            call("/write", "UpdateServer", {"id": SERVER_ID, "config": {"address": new}}),
            call("/read", "GetServer", {"server": SERVER_ID}),
        ])

    def test_sync_periphery_ip_preserves_outbound_hostname_and_current_ip(self):
        for endpoint in ("", ADDRESS, "https://192.0.2.20:8120"):
            with self.subTest(endpoint=endpoint), patch.object(self.komodo, "_request", side_effect=[
                [{"id": SERVER_ID, "name": "lab", "info": {"address": endpoint}}],
                {"config": {"address": endpoint}},
            ]) as rpc:
                self.assertEqual(self.komodo.sync_periphery_ip("lab", "192.0.2.20", apply=True), {})
                self.assertTrue(all(request.args[0] == "/read" for request in rpc.call_args_list))

    def test_reference_output_contains_no_configuration_secrets(self):
        with patch.object(self.komodo, "_request", side_effect=[
            {"name": "naruto", "config": {"passkey": PASSKEY, "address": ADDRESS, "insecure_tls": False}},
            [{"name": "docker", "id": "template", "template": True}, {"name": "live", "template": False}],
            {"version": "2.3.4"},
        ]):
            result = self.komodo.reference("naruto")
        self.assertTrue(result["server"]["has_passkey_override"])
        self.assertEqual(result["stack_templates"], [{"name": "docker", "id": "template"}])
        self.assertNotIn(PASSKEY, json.dumps(result))

    def test_registration_creates_a_disabled_server_then_reuses_the_matching_target(self):
        existing = {"id": SERVER_ID, "name": "lab", "info": {"address": ADDRESS}}
        with patch.object(self.komodo, "_request", side_effect=[
            [], {"_id": {"$oid": SERVER_ID}},
            [existing], {"config": {"address": ADDRESS, "insecure_tls": False, "passkey": PASSKEY}},
        ]) as request:
            self.assertEqual(self.komodo.register("lab", ADDRESS, PASSKEY), (SERVER_ID, Ownership.CREATED))
            self.assertEqual(self.komodo.register("lab", ADDRESS, PASSKEY), (SERVER_ID, Ownership.REUSED))
        writes = [call for call in request.call_args_list if call.args[0] == "/write"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0].args[2]["config"], {
            "address": ADDRESS, "enabled": False, "insecure_tls": False, "passkey": PASSKEY,
        })

    def test_conflicting_addresses_and_unverified_passkeys_block_writes(self):
        other = {"id": SERVER_ID, "name": "other", "info": {"address": ADDRESS}}
        with patch.object(self.komodo, "_request", return_value=[other]) as request:
            with self.assertRaisesRegex(ValueError, "uses this Periphery address"):
                self.komodo.register("lab", ADDRESS, PASSKEY)
            request.assert_called_once()
        other["name"] = "lab"
        with patch.object(self.komodo, "_request", side_effect=[
            [other], {"config": {"address": ADDRESS, "insecure_tls": False, "passkey": "different"}},
        ]) as request:
            with self.assertRaisesRegex(ValueError, "Could not verify"):
                self.komodo.register("lab", ADDRESS, PASSKEY)
            self.assertTrue(all(call.args[0] == "/read" for call in request.call_args_list))

    def test_only_secure_origins_and_valid_periphery_endpoints_are_accepted(self):
        for origin in ("http://localhost", "https://user@localhost", "https://localhost/path"):
            with self.subTest(origin=origin), self.assertRaisesRegex(ValueError, "HTTPS origin"):
                Komodo(origin, "key", "secret")
        self.assertEqual(periphery_address("2001:db8::1", 8120), "wss://[2001:db8::1]:8120")
        with self.assertRaisesRegex(ValueError, "Periphery port"):
            periphery_address("localhost", 0)

    def test_checkpoint_requires_ssh_passkey_and_version_and_stores_only_server_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            runs = RunStore(database)
            run = runs.open("lab")
            with (
                patch.object(self.komodo, "version", return_value="2.3.4"),
                patch.object(self.komodo, "register", return_value=(SERVER_ID, Ownership.CREATED)) as register,
                patch.object(self.komodo, "_request", side_effect=[
                    [{"name": "rpi", "_id": {"$oid": TAG_ID}}],
                    {"tags": []},
                    {},
                    {"tags": [TAG_ID]},
                ]) as request,
            ):
                for version, passkey, message in [
                    ("2.3.4", "", "passkey"),
                    ("2.3.5", PASSKEY, "version"),
                    ("2.3.4", PASSKEY, "SSH enrollment"),
                ]:
                    with self.assertRaisesRegex(ValueError, message):
                        register_device(self.komodo, device, ADDRESS, version, passkey, runs)
                register.assert_not_called()
                runs.complete_step(run["id"], "ssh")
                completed = register_device(self.komodo, device, ADDRESS, "2.3.4", PASSKEY, runs)
                self.assertEqual(completed["next_step"], "goku-files")
                self.assertEqual(completed["resources"][0]["reference"], SERVER_ID)
                self.assertNotIn(PASSKEY, json.dumps(completed))
                repeated = register_device(self.komodo, device, ADDRESS, "2.3.4", PASSKEY, runs)
                self.assertEqual(repeated, completed)
                register.assert_called_with("lab", ADDRESS, PASSKEY, allow_create=False)
                self.assertEqual(request.call_count, 4)
                self.assertEqual(request.call_args_list[2].args, (
                    "/write", "UpdateResourceMeta",
                    {"target": {"type": "Server", "id": SERVER_ID}, "tags": [TAG_ID]},
                ))

    def test_registration_retries_missing_profile_tag_on_the_recorded_server(self):
        other_tag = "bbbbbbbbbbbbbbbbbbbbbbbb"
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab", "lab.local", "operator", 22, SERVER_PROFILE)
            runs = RunStore(database)
            run_id = runs.open("lab")["id"]
            runs.complete_step(run_id, "ssh")
            with (
                patch.object(self.komodo, "version", return_value="2.3.4"),
                patch.object(self.komodo, "register", side_effect=[
                    (SERVER_ID, Ownership.CREATED), (SERVER_ID, Ownership.REUSED),
                ]),
                patch.object(self.komodo, "_request", side_effect=[
                    [], {"_id": {"$oid": TAG_ID}}, {"tags": [other_tag]},
                    ValueError("temporary tag update failure"),
                    [{"name": "server", "_id": {"$oid": TAG_ID}}],
                    {"tags": [other_tag]}, {}, {"tags": [other_tag, TAG_ID]},
                ]) as request,
            ):
                with self.assertRaisesRegex(ValueError, "temporary tag update failure"):
                    register_device(self.komodo, device, ADDRESS, "2.3.4", PASSKEY, runs)
                pending = runs.show(run_id)
                self.assertEqual(pending["next_step"], "komodo-registration")
                self.assertEqual(pending["resources"][0]["ownership"], Ownership.CREATED)
                completed = register_device(self.komodo, device, ADDRESS, "2.3.4", PASSKEY, runs)
                self.assertEqual(completed["next_step"], "goku-files")
                self.assertEqual(len(completed["resources"]), 1)
                request.assert_any_call("/write", "CreateTag", {"name": "server"})
                request.assert_any_call("/write", "UpdateResourceMeta", {
                    "target": {"type": "Server", "id": SERVER_ID}, "tags": [other_tag, TAG_ID],
                })


class RegistrationRecoveryTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(directory) / "inventory.sqlite3"
        self.device = Inventory(db).add("lab", "lab.local", "operator", 22, PROFILE)
        self.runs = RunStore(db)
        self.run_id = self.runs.open("lab")["id"]
        self.runs.complete_step(self.run_id, "ssh")
        self.api = Komodo("https://komodo.example", "fixture-key", "fixture-secret")
        self.api.version = Mock(return_value="2.3.4")
        self.rpc = self.enterContext(patch.object(self.api, "_request"))
        self.server = {"id": SERVER_ID, "name": "lab", "info": {"address": ADDRESS}}
        self.config = {"config": {"address": ADDRESS, "insecure_tls": False, "passkey": PASSKEY}}

    def record_server(self, ownership=Ownership.CREATED):
        self.runs.record_resource(self.run_id, "komodo-registration",
                                  Resource(ResourceKind.KOMODO_SERVER, SERVER_ID, ownership))

    def register(self, bao=None):
        return register_device(self.api, self.device, ADDRESS, "2.3.4", PASSKEY, self.runs, openbao=bao)

    def adopt(self):
        return adopt_legacy_periphery(self.api, self.device, "2.3.4", 8120, None, None, None, self.runs)

    def test_partial_registration_never_adopts_another_server_with_the_same_name(self):
        self.record_server()
        self.rpc.side_effect = [[{**self.server, "id": "b" * 24}], self.config]
        with self.assertRaises(ValueError):
            self.register()
        pending = self.runs.show(self.run_id)
        self.assertEqual(pending["next_step"], "komodo-registration")
        self.assertEqual([resource["reference"] for resource in pending["resources"]], [SERVER_ID])

    def test_partial_registration_does_not_recreate_a_missing_server(self):
        self.record_server()
        self.rpc.side_effect = [[], {"_id": {"$oid": "b" * 24}}, [{"name": "rpi", "id": TAG_ID}], {"tags": [TAG_ID]}]
        with self.assertRaises(ValueError):
            self.register()
        self.assertTrue(all(item.args[0] == "/read" for item in self.rpc.call_args_list))

    def test_adoption_cannot_replace_the_server_recorded_before_an_interruption(self):
        self.record_server()
        with patch("onboardrr.komodo.legacy_periphery", return_value={"server_id": "b" * 24}), self.assertRaises(ValueError):
            self.adopt()
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "komodo-registration")

    def test_conflicting_local_references_block_recovery_before_loading_the_passkey(self):
        self.record_server()
        self.runs.record_resource(self.run_id, "komodo-registration",
                                  Resource(ResourceKind.KOMODO_SERVER, "b" * 24, Ownership.REUSED))
        bao = Mock()
        with self.assertRaisesRegex(ValueError, "multiple recorded"):
            self.register(bao)
        bao.read.assert_not_called()
        self.rpc.assert_not_called()
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "komodo-registration")

    def test_resuming_the_same_adoption_preserves_ownership_without_retagging(self):
        self.record_server(Ownership.REUSED)
        with patch("onboardrr.komodo.legacy_periphery", return_value={"server_id": SERVER_ID}):
            completed = self.adopt()
        self.assertEqual(completed["next_step"], "komodo-stacks")
        self.assertEqual([resource["ownership"] for resource in completed["resources"]], [Ownership.REUSED])
        self.rpc.assert_not_called()

    def test_partial_registration_never_recreates_a_missing_passkey(self):
        self.record_server()
        self.rpc.return_value = []
        bao = Mock()
        bao.read.side_effect = HttpStatusError("OpenBao", "KV read", 404)
        with patch("onboardrr.komodo.token_urlsafe", return_value=PASSKEY), self.assertRaises(ValueError):
            self.register(bao)
        bao.create.assert_not_called()
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "komodo-registration")

    def test_denied_vault_access_blocks_registration_before_komodo_mutations(self):
        bao = Mock()
        bao.read.side_effect = HttpStatusError("OpenBao", "KV read", 403)
        with self.assertRaisesRegex(HttpStatusError, "403"):
            self.register(bao)
        bao.create.assert_not_called()
        self.rpc.assert_not_called()

    def test_adoption_cannot_skip_host_storage_already_created_by_the_run(self):
        self.record_server(Ownership.REUSED)
        self.runs.complete_step(self.run_id, "komodo-registration")
        self.runs.record_resource(self.run_id, "goku-files",
                                  Resource(ResourceKind.GOKU_DIRECTORY, "/data/lab", Ownership.CREATED))
        with patch("onboardrr.komodo.legacy_periphery", return_value={"server_id": SERVER_ID}), self.assertRaisesRegex(
            ValueError, "already created host storage"
        ):
            self.adopt()
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "goku-files")

    def test_finished_registration_requires_the_recorded_server_for_all_resume_paths(self):
        self.record_server()
        self.runs.complete_step(self.run_id, "komodo-registration")
        before = self.runs.show(self.run_id)
        self.rpc.side_effect = [[{**self.server, "id": "b" * 24}], self.config]
        with self.assertRaises(ValueError):
            self.register()
        with patch("onboardrr.komodo.legacy_periphery", return_value={"server_id": SERVER_ID}), self.assertRaises(ValueError):
            self.adopt()
        self.assertEqual(self.runs.show(self.run_id), before)

    def test_completed_step_without_a_server_reference_never_falls_back_to_discovery(self):
        self.runs.complete_step(self.run_id, "komodo-registration")
        with self.assertRaises(ValueError):
            self.register()
        self.rpc.assert_not_called()

    def test_recovery_checks_readback_and_reuses_the_existing_tag_after_an_uncertain_write(self):
        self.record_server()
        tag = {"name": "rpi", "id": TAG_ID}
        other = "c" * 24
        self.rpc.side_effect = [
            [self.server], self.config, [], HttpStatusError("Komodo", "CreateTag", 409), [tag],
            {"tags": [other]}, {}, {"tags": [TAG_ID]},
            [self.server], self.config, [tag], {"tags": [other, TAG_ID]},
        ]
        with self.assertRaisesRegex(ValueError, "save all server tags"):
            self.register()
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "komodo-registration")
        done = self.register()
        self.assertEqual(done["next_step"], "goku-files")
        self.assertEqual([resource["ownership"] for resource in done["resources"]], [Ownership.CREATED])
        self.assertEqual([item.args[1] for item in self.rpc.call_args_list if item.args[0] == "/write"],
                         ["CreateTag", "UpdateResourceMeta"])

    def test_unconfirmed_creation_requires_reconciliation_before_retrying(self):
        for result in (None, {}, {"_id": {"$oid": "malformed"}}):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "Recheck registration"):
                self.rpc.side_effect = [[], result]
                self.register()
            self.assertEqual(self.runs.show(self.run_id)["resources"], [])
        other = {"name": "other", "id": "b" * 24, "info": {"address": "wss://other.local:8120"}}
        self.rpc.side_effect = [[other, self.server], self.config]
        done = self.register()
        self.assertEqual(done["resources"][0]["ownership"], Ownership.REUSED)

    def test_changed_version_or_no_eligible_endpoint_leaves_adoption_pending(self):
        self.api.version.return_value = "2.3.5"
        with self.assertRaisesRegex(ValueError, "Core version"):
            self.adopt()
        self.rpc.assert_not_called()
        self.api.version.return_value = "2.3.4"
        for servers in ([], [self.server]):
            self.rpc.return_value = servers
            self.assertIsNone(self.adopt())
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "komodo-registration")

    def test_incomplete_ssh_provisioning_blocks_adoption_before_inspection(self):
        db = self.runs.database
        device = Inventory(db).add("other", "other.local", "operator", 22, PROFILE)
        self.runs.open("other")
        with self.assertRaisesRegex(ValueError, "SSH enrollment"):
            adopt_legacy_periphery(self.api, device, "2.3.4", 8120, None, None, None, self.runs)
        self.rpc.assert_not_called()

    def test_ambiguous_server_names_block_registration_adoption_and_ip_sync(self):
        self.rpc.return_value = [self.server, {**self.server, "name": "LAB", "id": "b" * 24}]
        for operation in (self.register, self.adopt, lambda: self.api.sync_periphery_ip("lab", "192.0.2.20", apply=True)):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "Multiple Komodo servers"):
                operation()
        self.assertTrue(all(item.args[0] == "/read" for item in self.rpc.call_args_list))

    def test_registration_rechecks_the_endpoint_and_tls_before_accepting_a_server(self):
        self.rpc.side_effect = [
            [{**self.server, "template": True}],
            [self.server], {"config": {**self.config["config"], "address": "wss://other.local:8120"}},
            [self.server], {"config": {**self.config["config"], "insecure_tls": True}},
        ]
        for message in ("different Komodo server", "address changed", "certificate"):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.register()
        self.assertTrue(all(item.args[0] == "/read" for item in self.rpc.call_args_list))
        self.assertEqual(self.runs.show(self.run_id)["resources"], [])

    def test_sync_skips_missing_or_template_servers_and_rejects_conflicting_addresses(self):
        other = {"name": "other", "id": "b" * 24, "info": {"address": "https://192.0.2.20:8120"}}
        self.rpc.side_effect = [
            [other], [{**self.server, "template": True}], [{**self.server, "id": "invalid"}],
            [self.server, other], {"config": {"address": "https://192.0.2.10:8120"}},
        ]
        for _ in range(2):
            self.assertEqual(self.api.sync_periphery_ip("lab", "192.0.2.20", apply=True), {})
        for reason in ("invalid server ID", "Another Komodo server"):
            with self.assertRaisesRegex(ValueError, reason):
                self.api.sync_periphery_ip("lab", "192.0.2.20", apply=True)
        self.assertTrue(all(item.args[0] == "/read" for item in self.rpc.call_args_list))

    def test_sync_detects_unconfirmed_address_then_skips_a_recovered_update(self):
        old = {"config": {"address": "https://192.0.2.10:8120"}}
        saved = {"config": {"address": "https://192.0.2.20:8120"}}
        self.rpc.side_effect = [[self.server], old, {}, old, [self.server], saved]
        with self.assertRaisesRegex(ValueError, "did not save"):
            self.api.sync_periphery_ip("lab", "192.0.2.20", apply=True)
        self.assertEqual(self.api.sync_periphery_ip("lab", "192.0.2.20", apply=True), {})
        self.assertEqual([item.args[1] for item in self.rpc.call_args_list if item.args[0] == "/write"], ["UpdateServer"])
