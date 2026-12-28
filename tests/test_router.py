import hashlib
import hmac
import http.client
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from dns import exception, flags, message, rrset

from onboardrr.__main__ import main
from onboardrr.dns_discovery import answers_dns
from onboardrr.inventory import PROFILE, Inventory
from onboardrr.router import Freebox, RouterHTTPSHandler, dns_servers, maintain


def response(**data):
    body = io.BytesIO(json.dumps(data).encode())
    body.status = 200
    return body


def success(**result):
    return response(success=True, result=result)


class RouterSessionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.state / "state.db"
        self.open = self.enterContext(patch("onboardrr.router.build_opener")).return_value.open
        self.open.return_value = response(uid="fixture")
        self.router = Freebox(Freebox.DEFAULT_URL, self.state)
        self.router.credential.touch(mode=0o600)
        self.router.credential.write_text("existing-token")
        self.open.reset_mock()

    def test_pairing_failure_never_replaces_the_prior_token(self):
        for responses in [
            [success(track_id=True, app_token="invalid")],
            [success(track_id=1, app_token="pending"), success(status="denied")],
        ]:
            with self.subTest(responses=responses):
                self.open.side_effect = responses
                with self.assertRaisesRegex(ValueError, "pairing"):
                    self.router.pair()
                self.assertEqual(self.router.credential.read_text(), "existing-token")

    def test_expired_pairing_does_not_poll_again_or_replace_existing_credentials(self):
        self.open.side_effect = [success(track_id=7, app_token="pending"), success(status="pending")]
        with (patch("onboardrr.router.monotonic", side_effect=[0, 0, 126]), patch("onboardrr.router.sleep"),
              self.assertRaisesRegex(ValueError, "pairing did not complete")):
            self.router.pair()
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.router.credential.read_text(), "existing-token")

    def test_maintenance_pairs_then_reuses_only_that_router_identity_for_dns(self):
        self.open.side_effect = [
            response(uid="one"), success(track_id=7, app_token="paired"), success(status="granted"),
            response(uid="one"), success(challenge="abc"), success(session_token="session"),
            success(dns=["192.0.2.3", ""]), success(),
            response(uid="replacement"),
        ]
        self.assertEqual(maintain(self.database, pair=True)["status"], "paired")
        status = maintain(self.database, servers="192.0.2.3", apply=True)
        self.assertEqual(status["status"], "unchanged")
        self.assertFalse(any(call.args[0].method == "PUT" for call in self.open.call_args_list))
        with self.assertRaisesRegex(ValueError, "Pair Onboardrr"):
            maintain(self.database, servers="192.0.2.4", apply=True)
        self.assertEqual(self.open.call_args.args[0].selector, "/api_version")

    def test_http_failure_cannot_claim_pairing_succeeded(self):
        self.open.side_effect = [
            success(track_id=7, app_token="unapproved"),
            HTTPError(Freebox.DEFAULT_URL, 503, "Unavailable", {}, success(status="granted")),
        ]
        with self.assertRaisesRegex(ValueError, "HTTP 503"):
            self.router.pair()
        self.assertEqual(self.router.credential.read_text(), "existing-token")

    def test_failed_logout_with_incomplete_http_response_preserves_the_original_error(self):
        self.open.side_effect = [
            success(challenge="abc"), success(session_token="session"),
            success(dns=[]), http.client.IncompleteRead(b"partial"),
        ]
        with self.assertRaisesRegex(ValueError, "DNS slots"):
            self.router.configure_dns(["192.0.2.1"], True)

    def test_invalid_challenge_and_session_prevent_dhcp_requests(self):
        for responses, hint in [
            ([success()], "challenge"),
            ([success(challenge="abc"), success(session_token="bad token")], "invalid session"),
        ]:
            with self.subTest(hint=hint):
                self.open.side_effect = responses
                with self.assertRaisesRegex(ValueError, hint):
                    self.router.configure_dns(["192.0.2.1"], True)
        self.assertTrue(all("/dhcp/" not in call.args[0].full_url for call in self.open.call_args_list))

    def test_failed_dns_checks_still_close_the_session_and_preserve_the_original_error(self):
        before = {"dns": ["192.0.2.1", ""], "enabled": True}
        for changes, hint in [
            ([success(dns=[])], "DNS slots"),
            ([success(dns=[""])], "up to 1"),
            ([success(**before), success(), success(**before)], "did not confirm"),
            ([success(**before), success(), success(dns=["192.0.2.2", "192.0.2.3"], enabled=False)], "Other DHCP"),
        ]:
            with self.subTest(hint=hint):
                self.open.reset_mock()
                self.open.side_effect = [
                    success(challenge="abc"), success(session_token="fixture-session"),
                    *changes, TimeoutError(),
                ]
                with self.assertRaisesRegex(ValueError, hint):
                    self.router.configure_dns(["192.0.2.2", "192.0.2.3"], True)
                requests = [call.args[0] for call in self.open.call_args_list]
                self.assertEqual(requests[-1].selector, "/api/latest/login/logout/")
                self.assertEqual(requests[-1].get_header("X-fbx-app-auth"), "fixture-session")
                writes = [req for req in requests if req.method == "PUT"]
                if len(changes) == 1:
                    self.assertFalse(writes)
                else:
                    self.assertEqual([json.loads(req.data) for req in writes], [{"dns": ["192.0.2.2", "192.0.2.3"]}])

    def test_http_errors_distinguish_repairing_from_missing_permissions(self):
        for code, hint in [("invalid_token", "Pair Onboardrr"), ("insufficient_rights", "settings permission")]:
            with self.subTest(code=code):
                body = response(error_code=code, msg="private details")
                self.open.side_effect = HTTPError(Freebox.DEFAULT_URL, 403, "Denied", {}, body)
                with self.assertRaisesRegex(ValueError, hint) as error:
                    self.router.request("/api/latest/login/")
                self.assertNotIn("private details", str(error.exception))
                self.assertTrue(body.closed)

    def test_unusable_or_overlong_responses_never_reach_configuration(self):
        for body, hint in [
            (io.BytesIO(b"not json"), "usable response"), (io.BytesIO(b"[]"), "invalid response"),
            (io.BytesIO(b'{"success": true}'), "invalid response"),
            (response(success=False), "refused GET"), (response(success=True, result=[]), "invalid result"),
            (success(data="x" * 100), "usable response"),
        ]:
            with self.subTest(hint=hint), patch("onboardrr.router.MAX_RESPONSE", 64):
                self.open.return_value = body
                with self.assertRaisesRegex(ValueError, hint):
                    self.router.request("/api/latest/login/")
                self.assertTrue(body.closed)

    def test_maintenance_pairs_only_with_an_identified_router(self):
        with patch.dict(os.environ, ONBOARDRR_ROUTER_URL="http://router.example"):
            with self.assertRaisesRegex(ValueError, "HTTPS origin"):
                maintain(self.database, pair=True)
            self.open.assert_not_called()
        self.open.side_effect = [response(), response()]
        for options in ({"pair": True}, {"servers": "192.0.2.4", "apply": True}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "router identifier"):
                maintain(self.database, **options)


class RouterMaintenanceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "inventory.sqlite3"
        self.state = self.database.parent / "routers"
        self.dns_path = "/api/latest/dhcp/config/"

    def test_lan_override_preserves_tls_hostname_port_and_pairing(self):
        with patch.object(Freebox, "request", return_value={"uid": "router"}):
            normal = Freebox(Freebox.DEFAULT_URL, self.state)
            with patch.dict(os.environ, ONBOARDRR_ROUTER_LAN_IP="192.168.1.254"):
                pinned = Freebox(Freebox.DEFAULT_URL, self.state)
        self.assertEqual(normal.credential, pinned.credential)
        handler, = (h for h in pinned.opener.handlers if isinstance(h, RouterHTTPSHandler))
        conn = handler.connection("mafreebox.freebox.fr:443", timeout=10)
        self.assertTrue(conn._context.check_hostname)
        with patch("onboardrr.router.socket.create_connection") as dial, patch.object(
                conn._context, "wrap_socket") as wrap:
            conn.connect()
            self.assertEqual(dial.call_args.args[0], ("192.168.1.254", 443))
            self.assertEqual(wrap.call_args.kwargs["server_hostname"], "mafreebox.freebox.fr")

    def test_lan_override_refuses_redirected_router_identity_without_following_location(self):
        redirect = response(uid="wrong-router")
        redirect.code = redirect.status = 302
        redirect.msg = "Redirect"
        redirect.info = lambda: {"location": "https://another.example/api_version"}
        with (patch.dict(os.environ, ONBOARDRR_ROUTER_LAN_IP="192.168.1.254"),
              patch.object(RouterHTTPSHandler, "do_open", return_value=redirect) as request,
              self.assertRaisesRegex(ValueError, "HTTP 302")):
            Freebox(Freebox.DEFAULT_URL, self.state)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[1].full_url, Freebox.DEFAULT_URL + "/api_version")
        self.assertTrue(redirect.closed)

    def test_lan_override_rejects_non_lan_destinations_before_pairing(self):
        for value in ("127.0.0.1", "169.254.169.254", "8.8.8.8", "::1", "host", ""):
            with (self.subTest(value=value), patch.dict(os.environ, ONBOARDRR_ROUTER_LAN_IP=value),
                  self.assertRaises(ValueError)):
                Freebox(Freebox.DEFAULT_URL, self.state)

    def test_router_identity_changes_the_token_path_and_requires_pairing(self):
        origin = "https://mafreebox.freebox.fr"
        with patch.object(Freebox, "request", side_effect=[{"uid": "old"}, {"uid": "new"}]) as request:
            old = Freebox(origin, self.state)
            new = Freebox(origin, self.state)
            self.state.mkdir()
            old.credential.touch(mode=0o600)
            self.assertNotEqual(old.credential, new.credential)
            with self.assertRaisesRegex(ValueError, "Pair Onboardrr"):
                new.configure_dns(None, False)
            self.assertEqual(request.call_count, 2)

    def test_pair_polls_and_stores_only_a_private_app_token(self):
        responses = [{"uid": "router"}, {"track_id": 13, "app_token": "private-test-token"},
                     {"status": "pending"}, {"status": "granted"}]
        with (patch.object(Freebox, "request", side_effect=responses), patch("onboardrr.router.sleep"),
              redirect_stderr(io.StringIO())):
            router = Freebox(Freebox.DEFAULT_URL, self.state)
            result = router.pair()
        self.assertEqual(result["status"], "paired")
        self.assertNotIn("private-test-token", str(result))
        self.assertEqual(router.credential.read_text(), "private-test-token\n")
        self.assertEqual(router.credential.stat().st_mode & 0o777, 0o600)

    def test_preview_apply_readback_and_retry_preserve_other_dhcp_settings(self):
        state = {"dns": ["192.168.1.39", "", ""], "enabled": True, "options": [{"id": "domain_search"}]}
        updates = []

        def request(path, method="GET", *, payload=None, session=None):
            if path == "/api_version":
                return {"uid": "router"}
            if path == "/api/latest/login/":
                return {"challenge": "test-challenge"}
            if path == "/api/latest/login/session/":
                proof = hmac.new(b"test-token", b"test-challenge", hashlib.sha1).hexdigest()
                self.assertEqual(payload, {"app_id": Freebox.APP_ID, "password": proof})
                return {"session_token": "test-session"}
            self.assertEqual(session, "test-session")
            if path == self.dns_path:
                if method == "PUT":
                    updates.append(payload)
                    state.update(payload)
                    return {}
                return state.copy()
            self.assertEqual(path, "/api/latest/login/logout/")
            return {}

        with patch.object(Freebox, "request", side_effect=request):
            router = Freebox(Freebox.DEFAULT_URL, self.state)
            self.state.mkdir()
            router.credential.touch(mode=0o600)
            router.credential.write_text("test-token\n")
            self.assertEqual(router.configure_dns(None, False)["current_dns"], ["192.168.1.39"])
            desired = ["192.168.1.17", "192.168.1.4"]
            self.assertEqual(router.configure_dns(desired, False)["proposed_dns"], desired)
            self.assertEqual(updates, [])
            self.assertEqual(router.configure_dns(desired, True)["status"], "applied")
            self.assertEqual(router.configure_dns(desired, True)["status"], "unchanged")
        self.assertEqual(updates, [{"dns": [*desired, ""]}])
        self.assertEqual(state["options"], [{"id": "domain_search"}])
        self.assertTrue(state["enabled"])

    def test_apply_requires_ipv4_addresses_and_an_implemented_provider(self):
        for entry in ("", "2001:db8::1", "127.0.0.1", "192.168.1.4,192.168.1.4"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                dns_servers(entry)
        with self.assertRaisesRegex(ValueError, "Specify"):
            maintain(self.database, apply=True)
        with (patch.dict(os.environ, {"ONBOARDRR_ROUTER_PROVIDER": "other"}),
              self.assertRaisesRegex(ValueError, "Unsupported router provider")):
            maintain(self.database)

    def test_cli_preview_apply_and_pair_are_inventory_independent(self):
        base = ["--database", str(self.database)]
        with (patch("onboardrr.router.maintain", return_value={"status": "preview"}) as operation,
              redirect_stdout(io.StringIO())):
            self.assertEqual(main([*base, "router-dns"]), 0)
            operation.assert_called_once_with(self.database, servers=None, apply=False)
            operation.reset_mock()
            self.assertEqual(main([*base, "router-dns", "--servers", "192.168.1.4", "--apply"]), 0)
            operation.assert_called_once_with(self.database, servers="192.168.1.4", apply=True)
            operation.reset_mock()
            self.assertEqual(main([*base, "router-pair"]), 0)
            operation.assert_called_once_with(self.database, pair=True)

    def test_detection_prefers_openbao_falls_back_to_inventory_and_never_contacts_router(self):
        inventory = Inventory(self.database)
        for name in ("fly", "naruto", "alias", "offline", "public"):
            inventory.add(name, f"{name}.local", "operator", 22, PROFILE)
        recorded = {"fly": "192.168.1.4", "naruto": "192.168.1.39", "alias": "192.168.1.4"}
        resolved = {"fly.local": "192.168.1.159", "naruto.local": "192.168.1.17",
                    "offline.local": "192.168.1.90", "public.local": "8.8.8.8"}

        def probe(address):
            return address in {"192.168.1.4", "192.168.1.17"}

        def resolve(host, family):
            return {IPv4Address(resolved[host])} if host in resolved else set()

        output = io.StringIO()
        with (patch("onboardrr.dns_discovery.stored_host_ipv4", side_effect=recorded.get),
              patch("onboardrr.dns_discovery.resolve_addresses", side_effect=resolve) as resolve_addresses,
              patch("onboardrr.dns_discovery.answers_dns", side_effect=probe) as probe_dns,
              patch("onboardrr.router.maintain") as router, redirect_stdout(output)):
            self.assertEqual(main(["--database", str(self.database), "router-dns", "--detect"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "detected",
            "servers": [{"host": "alias", "address": "192.168.1.4"},
                        {"host": "naruto", "address": "192.168.1.17"}],
        })
        self.assertNotIn("fly.local", [call.args[0] for call in resolve_addresses.call_args_list])
        self.assertNotIn("8.8.8.8", [call.args[0] for call in probe_dns.call_args_list])
        router.assert_not_called()

    def test_detection_rejects_write_options(self):
        for options in (["--apply"], ["--servers", "192.168.1.4"]):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["--database", str(self.database), "router-dns", "--detect", *options])

    def test_detection_requires_recursive_answers_over_udp_and_tcp(self):
        def answer(request, address, *, timeout):
            response = message.make_response(request, recursion_available=True)
            response.answer.append(rrset.from_text("example.org.", 60, "IN", "A", "192.0.2.1"))
            return message.from_wire(response.to_wire())

        def authoritative(request, address, *, timeout):
            response = answer(request, address, timeout=timeout)
            response.flags &= ~flags.RA
            return response

        with patch("onboardrr.dns_discovery.query.udp", side_effect=answer):
            with patch("onboardrr.dns_discovery.query.tcp", side_effect=answer):
                self.assertTrue(answers_dns("192.168.1.4"))
            with patch("onboardrr.dns_discovery.query.tcp", side_effect=exception.Timeout):
                self.assertFalse(answers_dns("192.168.1.4"))
            with patch("onboardrr.dns_discovery.query.tcp", side_effect=authoritative):
                self.assertFalse(answers_dns("192.168.1.4"))
