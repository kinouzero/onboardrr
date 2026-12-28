import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr.http_json import HttpStatusError, HttpTransportError, JsonService
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, Inventory
from onboardrr.termix import HOSTS, Termix, configured_termix, register, ssh_address


class TermixConfigurationTest(unittest.TestCase):
    def setUp(self):
        token = Path(self.enterContext(tempfile.TemporaryDirectory())) / "token"
        token.touch(mode=0o600)
        token.write_text("vault-fixture")
        self.enterContext(patch.dict(os.environ, {
            "ONBOARDRR_TERMIX_URL": "https://termix.example:8443",
            "ONBOARDRR_BAO_URL": "https://vault.example",
            "ONBOARDRR_BAO_TOKEN_FILE": str(token),
        }, clear=True))
        self.request = self.enterContext(patch.object(JsonService, "request", autospec=True))

    def record(self, **fields):
        return {"data": {"data": fields, "metadata": {"version": 1}}}

    def test_api_and_vault_credentials_stay_on_separate_origins(self):
        self.request.side_effect = [
            self.record(api_token="termix-fixture", credential_id="012"),
            {"username": "operator"},
        ]
        client = configured_termix()
        self.assertEqual(client.credential_username(), "operator")
        vault, termix = self.request.call_args_list
        self.assertEqual((vault.args[0].host, *vault.args[1:]),
                         ("vault.example", "GET", "/v1/services/data/termix/onboardrr"))
        self.assertEqual(vault.kwargs["headers"], {"X-Vault-Token": "vault-fixture"})
        self.assertEqual((termix.args[0].host, termix.args[0].port, *termix.args[1:]),
                         ("termix.example", 8443, "GET", "/credentials/12"))
        headers = termix.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer termix-fixture")
        self.assertNotIn("X-Vault-Token", headers)

    def test_missing_origin_and_vault_are_reported_before_any_request(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "termix_url"):
            configured_termix()
        del os.environ["ONBOARDRR_BAO_URL"]
        with self.assertRaisesRegex(ValueError, "OpenBao"):
            configured_termix()
        self.request.assert_not_called()

    def test_missing_record_and_denied_access_have_distinct_diagnostics(self):
        denied = HttpStatusError("OpenBao", "read", 403)
        self.request.side_effect = [HttpStatusError("OpenBao", "read", 404), denied]
        with self.assertRaisesRegex(ValueError, "services/termix/onboardrr"):
            configured_termix()
        with self.assertRaises(HttpStatusError) as caught:
            configured_termix()
        self.assertIs(caught.exception, denied)

    def test_unsafe_credential_ids_and_header_values_never_reach_termix(self):
        invalid = [("fixture-token", value) for value in (None, True, 0, "١٢", "12.5", 2**53, "0" * 17 + "1")]
        invalid.extend((token, 12) for token in (None, "", "fixture-token\r\n", "fixture-token bad"))
        for token, identifier in invalid:
            self.request.return_value = self.record(api_token=token, credential_id=identifier)
            with self.subTest(identifier=identifier), self.assertRaises(ValueError) as caught:
                configured_termix()
            self.assertNotIn("fixture-token", str(caught.exception))
        self.assertTrue(all(call.args[0].host == "vault.example" for call in self.request.call_args_list))
        self.request.return_value = self.record(api_token="fixture-token", credential_id=2**53 - 1)
        self.assertEqual(configured_termix().credential, 2**53 - 1)


class TermixTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / "inventory.sqlite3"
        self.device = Inventory(self.database).add("lab", "192.0.2.20", "operator", 2222, SERVER_PROFILE)
        self.api = Termix("https://termix.example", "fixture-token", 12)
        self.api.service = Mock()
        self.hosts = []

        def request(method, path, *, data, **kwargs):
            if method == "GET":
                if path == "/credentials/12":
                    return {"username": "operator"}
                return list(self.hosts)
            if method == "POST":
                self.hosts.append({**data, "id": 35})
                return self.hosts[-1]
            if method == "PUT":
                host = self.hosts[0]
                if path == f"{HOSTS}/35":
                    host.update(data)
                else:
                    _, _, plugin, settings, scope, host_id = path.split("/")
                    self.assertEqual((settings, scope, host_id), ("settings", "host", "35"))
                    host.setdefault("pluginSettings", {}).setdefault(plugin, {}).update(data)
                return host
            self.assertEqual((method, path), ("DELETE", f"{HOSTS}/35"))
            self.hosts.clear()
            return None

        self.api.service.request.side_effect = request

    def writes(self):
        return [(call.args[0], call.args[1]) for call in self.api.service.request.call_args_list
                if call.args[0] != "GET"]

    def test_preview_register_repeat_and_remove_owned_entry(self):
        preview = register(self.database, self.device, self.api, apply=False)
        self.assertEqual((preview["action"], preview["tags"]), ("create", ["server"]))
        self.assertEqual(self.hosts, [])
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "created")
        host, = self.hosts
        self.assertEqual((host["ip"], host["port"], host["username"]), ("192.0.2.20", 2222, "operator"))
        self.assertEqual((host["authType"], host["credentialId"]), ("credential", 12))
        self.assertEqual((host["name"], host["folder"], host["parentHostId"]), ("operator@lab", "", None))
        self.assertIs(host["overrideCredentialUsername"], False)
        self.assertTrue(host["statusCheckEnabled"])
        self.assertEqual(host["pluginSettings"]["file-manager"], {"defaultPath": "/", "scpLegacy": False})
        for plugin, field in (("docker", "enableDocker"), ("session-recording", "enableSessionRecording"),
                              ("tunnels", "enableTunnel")):
            self.assertIs(host["pluginSettings"][plugin][field], True)
        self.assertIn("processes", host["pluginSettings"]["host-metrics"]["enabledWidgets"])
        self.assertIn("mosh-server", host["pluginSettings"]["ssh-terminal"]["moshCommand"])
        self.assertEqual(host["tags"], ["server"])
        self.assertNotIn("key", host)
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "present")
        self.assertEqual(register(self.database, self.device, self.api, apply=False, remove=True)["action"], "remove")
        self.assertEqual(register(self.database, self.device, self.api, apply=True, remove=True)["status"], "removed")
        self.assertEqual([call.args[0] for call in self.api.service.request.call_args_list].count("POST"), 1)

    def test_moves_managed_legacy_host_to_root_and_resumes_plugin_updates(self):
        self.hosts.append({"id": 35, "ip": "192.0.2.20", "port": 2222, "name": "lab",
                           "username": "operator", "credentialId": 12, "folder": "Onboardrr",
                           "notes": f"Onboardrr device {self.device['id']}", "pin": True,
                           "tags": ["rpi", "onboardrr", "custom"],
                           "pluginSettings": {"docker": {"enableDocker": True, "other": 1}}})
        self.assertEqual(register(self.database, self.device, self.api, apply=False)["action"], "update")
        self.assertEqual(self.hosts[0]["folder"], "Onboardrr")
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "updated")
        host, = self.hosts
        self.assertEqual((host["id"], host["folder"], host["name"]), (35, "", "operator@lab"))
        self.assertEqual(host["tags"], ["server", "custom"])
        self.assertEqual(host["pluginSettings"]["docker"]["other"], 1)
        self.assertTrue(host["pin"])
        del host["pluginSettings"]["tunnels"]
        self.api.service.request.reset_mock()
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "updated")
        self.assertEqual([call.args[1] for call in self.api.service.request.call_args_list
                          if call.args[0] == "PUT"], ["/plugins/tunnels/settings/host/35"])

    def test_reuses_manual_endpoint_without_retiring_it(self):
        self.hosts.append({"id": 35, "ip": "192.0.2.20", "port": 2222,
                           "name": "lab", "username": "operator", "connectionType": "ssh"})
        self.assertFalse(register(self.database, self.device, self.api, apply=True)["managed"])
        self.assertEqual(register(self.database, self.device, self.api, apply=True, remove=True)["status"], "absent")
        self.assertEqual([call.args[0] for call in self.api.service.request.call_args_list], ["GET", "GET"])
        self.hosts[0]["ip"] = "192.0.2.21"
        with self.assertRaisesRegex(ValueError, "different Termix host"):
            register(self.database, self.device, self.api, apply=True)

    def test_resolves_mdns_or_accepts_an_explicit_destination(self):
        device = {**self.device, "host": "lab.local"}
        with patch("onboardrr.host_resolution.socket.getaddrinfo") as resolve:
            resolve.return_value = [(None, None, None, None, ("2001:db8::2", 0)),
                                    (None, None, None, None, ("192.0.2.2", 0))]
            self.assertEqual(ssh_address(device, None), "192.0.2.2")
            self.assertEqual(ssh_address(device, "lab.pang"), "192.0.2.2")
            self.assertEqual(ssh_address(device, "2001:db8::5"), "2001:db8::5")
            resolve.return_value += [(None, None, None, None, ("192.0.2.3", 0))]
            with self.assertRaisesRegex(ValueError, "unique IP"):
                ssh_address(device, None)

    def test_missing_dns_for_a_host_uses_its_configured_openssh_destination(self):
        device = {**self.device, "host": "main.example"}
        records = [(None, None, None, None, ("192.0.2.15", 0))]
        with (patch("onboardrr.host_resolution.socket.getaddrinfo", side_effect=[OSError(), records]),
              patch("onboardrr.host_resolution.openssh_destination", return_value="192.0.2.15") as alias):
            self.assertEqual(ssh_address(device, None), "192.0.2.15")
            alias.assert_called_once_with("main.example")

    def test_previews_only_the_profile_tag_for_each_device_type(self):
        for profile, tag in ((PROFILE, "rpi"), (SERVER_PROFILE, "server"), (NAS_PROFILE, "nas")):
            with self.subTest(profile=profile):
                result = register(self.database, {**self.device, "profile": profile}, self.api, apply=False)
                self.assertEqual(result["tags"], [tag])

    @patch("onboardrr.termix.stored_host_ipv4", return_value="192.0.2.20")
    @patch("onboardrr.host_resolution.socket.getaddrinfo")
    def test_uses_stored_ipv4_when_the_hostname_only_resolves_to_ipv6(self, resolve, stored):
        resolve.return_value = [(None, None, None, None, ("2001:db8::2", 0))]
        device = {**self.device, "host": "lab.local"}
        self.assertEqual(ssh_address(device, None), "192.0.2.20")
        stored.assert_called_once_with("lab")
        self.assertEqual(ssh_address(device, "override.example"), "2001:db8::2")

    def test_untrusted_sharing_flag_cannot_authorize_deleting_a_shared_registration(self):
        for shared in (None, 0, 1, "true"):
            with self.subTest(shared=shared):
                self.hosts[:] = [{"id": 35, "name": "lab", "isShared": shared,
                                  "notes": f"Onboardrr device {self.device['id']}"}]
                with self.assertRaisesRegex(ValueError, "sharing flag"):
                    register(self.database, self.device, self.api, apply=True, remove=True)
                self.assertEqual(len(self.hosts), 1)
        self.assertFalse(self.writes())

    def test_invalid_plugin_metadata_is_rejected_before_updating_a_managed_host(self):
        register(self.database, self.device, self.api, apply=True)
        self.api.service.request.reset_mock()
        for value in ([], ["fixture"], {"docker": "fixture"}, {"file-manager": False}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "plugin"):
                self.hosts[0].update(folder="legacy", pluginSettings=value)
                register(self.database, self.device, self.api, apply=True)
        self.assertFalse(self.writes())

    def test_unavailable_ipv4_and_vault_fall_back_to_a_single_ipv6_only(self):
        device = {**self.device, "host": "lab.local"}
        with (
            patch("onboardrr.termix.stored_host_ipv4", return_value=None),
            patch("onboardrr.host_resolution.socket.getaddrinfo") as resolve,
        ):
            resolve.return_value = [(None, None, None, None, ("2001:db8::1", 0))]
            self.assertEqual(ssh_address(device, None), "2001:db8::1")
            resolve.return_value.append((None, None, None, None, ("2001:db8::2", 0)))
            with self.assertRaisesRegex(ValueError, "unique IP"):
                register(self.database, device, self.api, apply=True)
        self.assertFalse(self.writes())

    def test_invalid_host_list_or_credential_response_stops_registration(self):
        for hosts in ({"hosts": []}, [None]):
            self.api.service.request.side_effect = [hosts]
            with self.subTest(hosts=hosts), self.assertRaisesRegex(ValueError, "SSH host list"):
                register(self.database, self.device, self.api, apply=True)
        self.api.service.request.side_effect = [[], []]
        with self.assertRaisesRegex(ValueError, "credential metadata"):
            register(self.database, self.device, self.api, apply=True)
        self.api.service.request.side_effect = [[], HttpStatusError("Termix", "credential", 404)]
        with self.assertRaises(HttpStatusError):
            register(self.database, self.device, self.api, apply=True)
        self.assertFalse(self.writes())

    def test_restricted_credential_read_overrides_username_and_preserves_operator_tags_and_jump_hosts(self):
        register(self.database, self.device, self.api, apply=True)
        host, = self.hosts
        host.update(tags="Server, , Onboardrr, Rack-A, Manual ", jumpHosts=[8], parentHostId=9, statusCheckInterval=60)
        self.api.service.request.reset_mock()
        service = self.api.service.request.side_effect

        def restricted(method, path, **kwargs):
            if path == "/credentials/12":
                raise HttpStatusError("Termix", "credential", 403)
            return service(method, path, **kwargs)

        self.api.service.request.side_effect = restricted
        device = {**self.device, "profile": NAS_PROFILE}
        self.assertEqual(register(self.database, device, self.api, apply=True)["status"], "updated")
        self.assertEqual(register(self.database, device, self.api, apply=True)["status"], "present")
        self.assertEqual(self.writes(), [("PUT", f"{HOSTS}/35")])
        payload, = [call.kwargs["data"] for call in self.api.service.request.call_args_list if call.args[0] == "PUT"]
        self.assertIs(payload["overrideCredentialUsername"], True)
        self.assertEqual(payload["username"], "operator")
        self.assertEqual(payload["tags"], ["nas", "Rack-A", "Manual"])
        self.assertIsNone(payload["parentHostId"])
        self.assertEqual((payload["jumpHosts"], payload["statusCheckInterval"]), ([8], 60))

    def test_duplicate_endpoints_and_ambiguous_or_renamed_managed_entries_are_never_claimed(self):
        entry = {"id": 35, "username": "operator", "ip": self.device["host"], "sshPort": 2222, "name": "lab"}
        self.hosts[:] = [entry, {**entry, "id": 36}]
        with self.assertRaisesRegex(ValueError, "Multiple Termix hosts"):
            register(self.database, self.device, self.api, apply=True)
        managed = {**entry, "notes": f"Onboardrr device {self.device['id']}"}
        for hosts in ([managed, {**managed, "id": 36}], [{**managed, "id": True}], [{**managed, "name": "other"}]):
            self.hosts[:] = hosts
            for remove in (True, False):
                with self.subTest(hosts=hosts, remove=remove), self.assertRaisesRegex(ValueError, "Termix"):
                    register(self.database, self.device, self.api, apply=True, remove=remove)
        self.assertFalse(self.writes())

    def test_managed_host_drift_and_proxy_configuration_are_not_overwritten(self):
        register(self.database, self.device, self.api, apply=True)
        self.api.service.request.reset_mock()
        original = self.hosts[0]
        for change, reason in (({"credentialId": 15}, "credential"), ({"sshPort": 22}, "endpoint"),
                               ({"ip": "192.0.2.9"}, "endpoint"), ({"tags": ["valid", 4]}, "tags"),
                               ({"useSocks5": True, "folder": "operator"}, "SOCKS")):
            self.hosts[:] = [{**original, **change}]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                register(self.database, self.device, self.api, apply=True)
        self.assertFalse(self.writes())

    def test_shared_match_is_reused_and_preserved_without_credential_access(self):
        self.hosts.append({"id": 35, "ip": self.device["host"], "port": 2222, "username": "operator",
                           "name": "lab", "notes": f"Onboardrr device {self.device['id']}", "isShared": True})
        result = register(self.database, self.device, self.api, apply=True)
        self.assertFalse(result["managed"])
        result = register(self.database, self.device, self.api, apply=True, remove=True)
        self.assertEqual(result["status"], "absent")
        self.assertEqual([call.args for call in self.api.service.request.call_args_list], [("GET", HOSTS)] * 2)

    def test_removal_verifies_absence_even_after_a_not_found_response_and_propagates_denial(self):
        hosts = [{"id": 35, "name": "operator@lab", "notes": f"Onboardrr device {self.device['id']}"}]
        missing = HttpStatusError("Termix", "delete", 404)
        denied = HttpStatusError("Termix", "delete", 403)
        self.api.service.request.side_effect = [hosts, denied, hosts, missing, hosts, hosts, missing, []]
        with self.assertRaises(HttpStatusError) as caught:
            register(self.database, self.device, self.api, apply=True, remove=True)
        self.assertIs(caught.exception, denied)
        with self.assertRaisesRegex(ValueError, "still lists"):
            register(self.database, self.device, self.api, apply=True, remove=True)
        self.assertEqual(register(self.database, self.device, self.api, apply=True, remove=True)["status"], "removed")
        self.assertEqual(self.writes(), [("DELETE", f"{HOSTS}/35")] * 3)

    def test_registration_rechecks_sharing_and_identity_after_create_or_update_before_plugin_writes(self):
        register(self.database, self.device, self.api, apply=True)
        saved = {**self.hosts[0], "isShared": False, "pluginSettings": {}}
        previous = {**saved, "folder": "legacy"}
        for existing, change, reason in (
            (False, {"isShared": 1}, "sharing flag"),
            (True, {"isShared": "false"}, "sharing flag"),
            (False, {"isShared": True}, "registration"),
            (True, {"id": 36}, "registration"),
            (False, {"credentialId": 99}, "registration"),
        ):
            with self.subTest(existing=existing, change=change):
                self.api.service.request.reset_mock()
                self.api.service.request.side_effect = [
                    [previous] if existing else [], {"username": "operator"}, {}, [{**saved, **change}],
                ]
                with self.assertRaisesRegex(ValueError, reason):
                    register(self.database, self.device, self.api, apply=True)
                self.assertEqual(self.writes(), [("PUT", f"{HOSTS}/35") if existing else ("POST", HOSTS)])

    def test_lost_create_acknowledgment_then_partial_plugin_failure_can_resume_without_duplication(self):
        service = self.api.service.request.side_effect
        plugin = "/plugins/tunnels/settings/host/35"

        def partial(method, path, **kwargs):
            if path == plugin:
                return {}  # Acknowledged, but the settings were not persisted.
            response = service(method, path, **kwargs)
            if method == "POST":
                raise HttpTransportError("Interrupted")
            return response

        self.api.service.request.side_effect = partial
        with self.assertRaises(HttpTransportError):
            register(self.database, self.device, self.api, apply=True)
        self.assertEqual(len(self.hosts), 1)
        self.hosts[0]["isShared"] = False
        with self.assertRaisesRegex(ValueError, "verify .* plugin settings"):
            register(self.database, self.device, self.api, apply=True)
        self.assertEqual(self.writes().count(("POST", HOSTS)), 1)
        self.api.service.request.reset_mock()
        self.api.service.request.side_effect = service
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "updated")
        self.assertEqual(register(self.database, self.device, self.api, apply=True)["status"], "present")
        self.assertEqual(self.writes(), [("PUT", plugin)])
        self.assertEqual(register(self.database, self.device, self.api, apply=True, remove=True)["status"], "removed")
        self.assertEqual(self.hosts, [])
