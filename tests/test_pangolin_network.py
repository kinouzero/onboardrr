import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from onboardrr.http_json import HttpStatusError
from onboardrr.pangolin import Pangolin
from onboardrr.pangolin_network import (
    configure_private_network,
    destination_ipv4,
    detach_private_host_routes,
)


class PangolinPrivateNetworkTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(directory) / "state.sqlite"
        self.device = {"name": "ichigo", "host": "192.168.1.146"}
        self.sites = [
            {"siteId": 1, "name": "Goku", "type": "newt"},
            {"siteId": 2, "name": "Naruto", "type": "newt"},
            {"siteId": 3, "name": "local", "type": "local"},
            {"siteId": 9, "name": "Ichigo", "type": "newt"},
        ]
        self.resources = {
            5: {"siteResourceId": 5, "name": "goku", "alias": "goku.pang", "mode": "host",
                "siteIds": [1, 88], "roleIds": [42], "destination": "192.168.1.189", "enabled": True},
            6: {"siteResourceId": 6, "name": "naruto", "alias": "naruto.pang", "mode": "host",
                "siteIds": [1, 2], "enabled": True},
            7: {"siteResourceId": 7, "name": "monitoring", "alias": "monitoring.pang", "mode": "host",
                "siteIds": [2], "enabled": True},
        }
        self.api = Pangolin(Mock(), "fixture-token", "zero")
        self.api.service.request.side_effect = self.respond
        self.writes = []
        self.fail_update = None

    def respond(self, method, path, *, operation, headers, data=None):
        parts = urlsplit(path)
        if method == "GET":
            field, records = (("sites", self.sites) if parts.path.endswith("/sites")
                              else ("siteResources", list(self.resources.values())))
            page = int(parse_qs(parts.query)["page"][0])
            return {"data": {field: records[page - 1:page],
                             "pagination": {"total": len(records), "pageSize": 1, "page": page}}}
        self.writes.append((method, parts.path, data))
        if method == "PUT":
            self.resources[10] = {"siteResourceId": 10, "enabled": True, **data}
            return {"data": {"siteResourceId": 10}}
        identifier = int(parts.path.rsplit("/", 1)[1])
        if identifier == self.fail_update:
            raise HttpStatusError("Pangolin", operation, 429)
        self.assertEqual(data.get("name"), self.resources[identifier]["name"])
        self.resources[identifier].update(data)
        return {"data": {"siteResourceId": identifier}}

    def reconcile(self, apply=False):
        return configure_private_network(self.api, self.device, self.sites[-1], database=self.database, apply=apply)

    def test_preview_apply_and_repeat_maintain_routes_and_grants(self):
        preview = self.reconcile()
        self.assertEqual(preview["alias"], "ichigo.pang")
        self.assertEqual(preview["site_ids"], [1, 2, 9])
        self.assertEqual(preview["peer_resources_to_update"], [5, 6])
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reconcile(apply=True), preview)
        self.assertEqual(self.writes[0][0:2], ("PUT", "/v1/org/zero/private-resource"))
        self.assertEqual(self.resources[10]["destination"], "192.168.1.146")
        self.assertEqual(self.resources[10]["roleIds"], [])
        self.assertEqual(self.resources[5]["siteIds"], [1, 9, 88])
        self.assertEqual(self.resources[5]["roleIds"], [42])
        self.assertEqual(self.resources[7]["siteIds"], [2])
        self.writes.clear()
        self.assertEqual(self.reconcile(apply=True)["action"], "reuse")
        self.assertEqual(self.writes, [])

    def test_retry_resumes_only_the_missing_assignment(self):
        self.fail_update = 6
        created = Mock()
        with self.assertRaises(HttpStatusError):
            configure_private_network(self.api, self.device, self.sites[-1], database=self.database,
                                      apply=True, record_created=created)
        created.assert_called_once_with("zero/9/10/192.168.1.146")
        self.fail_update = None
        self.writes.clear()
        result = configure_private_network(self.api, self.device, self.sites[-1], database=self.database,
                                           apply=True, record_created=created)
        self.assertEqual(result["action"], "reuse")
        created.assert_called_once()
        self.assertEqual(self.writes, [("POST", "/v1/private-resource/6", {"name": "naruto", "siteIds": [1, 2, 9]})])

    def test_existing_destination_conflict_blocks_all_writes(self):
        self.resources[5].update(name="ichigo", alias="ICHIGO.PANG")
        with self.assertRaisesRegex(ValueError, "conflicting resource"):
            self.reconcile(apply=True)
        self.assertEqual(self.writes, [])

    def test_existing_target_adds_missing_newt_sites_without_replacing_assignments(self):
        self.reconcile(apply=True)
        self.resources[10]["siteIds"] = [9, 88]
        self.writes.clear()
        self.assertEqual(self.reconcile(apply=True)["action"], "update")
        self.assertEqual(self.writes, [("POST", "/v1/private-resource/10", {"name": "ichigo", "siteIds": [1, 2, 9, 88]})])

    def test_hostname_with_multiple_ipv4_addresses_requires_override(self):
        results = [(None, None, None, None, (ip, 0)) for ip in ("192.168.1.10", "192.168.1.11")]
        with (patch("onboardrr.host_resolution.socket.getaddrinfo", return_value=results),
              self.assertRaisesRegex(ValueError, "--ipv4")):
            destination_ipv4({"host": "ichigo.local"}, None)
        self.assertEqual(destination_ipv4({"host": "ichigo.local"}, "192.168.1.146"), "192.168.1.146")

    def test_unresolved_host_uses_the_openssh_destination_for_the_private_route(self):
        records = [(None, None, None, None, ("192.0.2.14", 0))]
        with (patch("onboardrr.host_resolution.socket.getaddrinfo", side_effect=[OSError(), records]),
              patch("onboardrr.host_resolution.openssh_destination", return_value="nas.example") as alias,
              patch("onboardrr.pangolin_network.stored_host_ipv4") as stored):
            self.assertEqual(destination_ipv4({"host": "secondary.local", "name": "secondary"}, None), "192.0.2.14")
            alias.assert_called_once_with("secondary.local")
            stored.assert_not_called()

    def test_site_reassigned_between_lookup_and_listing_cannot_receive_private_routes(self):
        original = self.sites[-1].copy()
        self.sites[-1].update(name="replacement", niceId="other-site")
        with self.assertRaises(ValueError):
            configure_private_network(self.api, self.device, original, database=self.database, apply=True)
        self.assertFalse(self.writes)

    def test_private_routes_accept_reused_sites_matching_by_display_name_or_nice_id(self):
        for label, slug in (("Ichigo", "generated-slug"), ("Lab Pi", "ichigo")):
            with self.subTest(label=label, slug=slug):
                self.sites[-1].update(name=label, niceId=slug)
                self.assertEqual(self.reconcile()["site_ids"], [1, 2, 9])
        self.assertFalse(self.writes)

    def test_changing_site_count_or_page_size_blocks_all_writes(self):
        for total, size in ((3, 1), (4, 2)):
            self.api.service.request.side_effect = [
                {"data": {"sites": self.sites[:1], "pagination": {"page": 1, "pageSize": 1, "total": 4}}},
                {"data": {"sites": self.sites[1:1 + size], "pagination": {"page": 2, "pageSize": size, "total": total}}},
            ]
            with self.subTest(total=total, size=size), self.assertRaisesRegex(ValueError, "pagination"):
                self.reconcile(apply=True)
        self.assertFalse(self.writes)

    def test_vault_fallback_is_only_used_when_ssh_and_dns_cannot_resolve_the_site(self):
        device = {**self.device, "host": "ichigo.local"}
        with (
            patch("onboardrr.pangolin_network.resolve_addresses", return_value=set()),
            patch("onboardrr.pangolin_network.stored_host_ipv4", side_effect=["192.0.2.10", None]) as stored,
        ):
            self.assertEqual(destination_ipv4(device, None), "192.0.2.10")
            stored.assert_called_once_with("ichigo")
            self.assertEqual(destination_ipv4(device, "192.0.2.11"), "192.0.2.11")
            with self.assertRaisesRegex(ValueError, "--ipv4"):
                destination_ipv4(device, None)

    def test_invalid_page_duplicate_ids_and_malformed_assignments_block_grants_before_creation(self):
        for result in (
            {"sites": []},
            {"sites": self.sites[:1] * 2, "pagination": {"page": 1, "pageSize": 100, "total": 2}},
            {"sites": self.sites, "pagination": {"page": True, "pageSize": 100, "total": 4}},
        ):
            self.api.service.request.side_effect = [{"data": result}]
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.reconcile(apply=True)
        self.api.service.request.side_effect = self.respond
        self.resources[5]["siteIds"] = [True]
        with self.assertRaisesRegex(ValueError, "site assignments"):
            self.reconcile(apply=True)
        self.assertFalse(self.writes)

    def test_invalid_creation_receipt_never_claims_an_operator_route_or_changes_its_peers(self):
        def unconfirmed(method, path, **kwargs):
            if method == "PUT":
                return {"data": {"siteResourceId": True}}
            return self.respond(method, path, **kwargs)

        created = Mock()
        self.api.service.request.side_effect = unconfirmed
        with self.assertRaisesRegex(ValueError, "private host identifier"):
            configure_private_network(self.api, self.device, self.sites[-1], database=self.database,
                                      apply=True, record_created=created)
        created.assert_not_called()
        self.assertFalse(self.writes)

    def test_acknowledged_but_ineffective_update_is_detected_and_retried_without_recreating_route(self):
        def partial(method, path, **kwargs):
            if method == "POST" and path.endswith("/6"):
                return {"data": {"siteResourceId": 6}}
            return self.respond(method, path, **kwargs)

        self.api.service.request.side_effect = partial
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.reconcile(apply=True)
        self.assertEqual(self.resources[6]["siteIds"], [1, 2])
        self.assertEqual(self.resources[5]["siteIds"], [1, 9, 88])
        self.writes.clear()
        self.api.service.request.side_effect = self.respond
        self.assertEqual(self.reconcile(apply=True)["action"], "reuse")
        self.assertEqual([path for _, path, _ in self.writes], ["/v1/private-resource/6"])

    def test_private_host_retirement_verifies_acknowledgment_and_actual_absence(self):
        reference = "zero/9/10/192.168.1.146"
        owned = {reference: {"status": "pending"}}
        self.resources[10] = {"siteResourceId": 10, "name": "ichigo", "alias": "ichigo.pang",
                              "destination": self.device["host"], "mode": "host", "siteIds": [9]}

        def stale(method, path, **kwargs):
            if method == "DELETE":
                self.assertEqual(path, "/v1/private-resource/10")
                return confirmation
            return self.respond(method, path, **kwargs)

        self.api.service.request.side_effect = stale
        for confirmation, reason in ((None, "confirm removal"), ({"success": True}, "still present")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                detach_private_host_routes(self.api, "ichigo", 9, 1, owned_routes=owned)
            self.assertEqual(owned[reference]["status"], "pending")
        self.assertFalse(self.writes)

    def test_detachment_does_not_accept_a_lost_peer_assignment(self):
        self.resources[5]["siteIds"].append(9)

        def drop_peer(method, path, **kwargs):
            result = self.respond(method, path, **kwargs)
            if method == "POST":
                self.resources[5]["siteIds"] = [1]
            return result

        self.api.service.request.side_effect = drop_peer
        with self.assertRaisesRegex(ValueError, "confirm detachment"):
            detach_private_host_routes(self.api, "ichigo", 9, 1)
        self.assertEqual(self.writes, [("POST", "/v1/private-resource/5", {"name": "goku", "siteIds": [1, 88]})])
