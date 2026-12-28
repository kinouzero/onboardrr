"""Exercise OpenBao Agent setup against simulated KV v2 responses."""

import base64
import json
import os
import unittest
from unittest.mock import patch

from onboardrr.agent_identities import KOMODO_AUTH, MANAGED_AUTH, AgentRole
from onboardrr.compose_agent import configured_compose_agent
from onboardrr.http_json import HttpStatusError, JsonService

IDENTITY = {"role_id": "compose", "secret_id": "fixture", "auth_mount": MANAGED_AUTH}
CORE = {"komodo_role_id": "core", "komodo_secret_id": "other", "komodo_auth_mount": KOMODO_AUTH}
BOOTSTRAP = "/v1/hosts/data/lab/compose-agent"


def record(version=4, **overrides):
    fields = {**IDENTITY, "projects": "config", **overrides}
    return {"data": {"data": fields, "metadata": {"version": version}}}


def failure(code):
    return HttpStatusError("OpenBao", "KV", code)


def templates(agent):
    config = json.loads(base64.b64decode(agent["config_b64"]))
    return {entry["destination"]: entry["contents"] for entry in config["template"]}


class AgentBootstrapTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "ONBOARDRR_BAO_URL": "https://bao.example",
            "ONBOARDRR_BAO_LAYOUT": "split",
            "ONBOARDRR_BAO_TOKEN_FILE": "/fixture/controller",
        }, clear=True))
        self.enterContext(patch("onboardrr.secrets.token_file", return_value="fixture"))
        self.request = self.enterContext(patch.object(JsonService, "request"))

    def test_registered_project_is_added_once_with_the_observed_version(self):
        self.request.side_effect = [
            record(), {"data": {"keys": ["other", "authentik", "config"]}}, {},
            record(version=5, projects="authentik,config"),
        ]
        initial = configured_compose_agent("lab", ensure=True, render_project="authentik")
        repeated = configured_compose_agent("lab", ensure=True, render_project="authentik")
        self.assertEqual(initial, repeated)
        self.assertEqual(initial["projects"], ["authentik", "config"])
        self.assertIn("hosts/data/lab/compose/authentik", templates(initial)["/cache/authentik.env"])
        self.assertEqual([call.args for call in self.request.call_args_list], [
            ("GET", BOOTSTRAP), ("LIST", "/v1/hosts/metadata/lab/compose"),
            ("PATCH", BOOTSTRAP), ("GET", BOOTSTRAP),
        ])
        self.assertEqual(self.request.call_args_list[2].kwargs["data"],
                         {"options": {"cas": 4}, "data": {"projects": "authentik,config"}})

    def test_unregistered_project_keeps_existing_templates_without_writes(self):
        for response in (failure(404), {"data": {"keys": ["other"]}}):
            with self.subTest(response=response):
                self.request.side_effect = [record(), response]
                result = configured_compose_agent("lab", ensure=True, render_project="authentik")
                self.assertEqual(list(templates(result)), ["/cache/config.env"])
        self.assertEqual({call.args[0] for call in self.request.call_args_list}, {"GET", "LIST"})

    def test_invalid_project_discovery_cannot_create_or_extend_an_identity(self):
        for reply in (None, {}, {"data": None}, {"data": {"keys": "myapp"}},
                      {"data": {"keys": ["app", {}]}}, {"data": {"keys": ["app", "app"]}}):
            for existing in (True, False):
                with self.subTest(reply=reply, existing=existing), patch.object(AgentRole, "provision") as issue:
                    self.request.reset_mock()
                    self.request.side_effect = [record() if existing else failure(404), reply]
                    with self.assertRaisesRegex(ValueError, "project list"):
                        configured_compose_agent("lab", ensure=True, render_project="app")
                    issue.assert_not_called()
                    self.assertEqual([call.args[0] for call in self.request.call_args_list], ["GET", "LIST"])

    def test_incomplete_project_confirmation_does_not_hide_a_conflict(self):
        self.request.side_effect = [
            failure(404), {"data": {"keys": ["app"]}}, failure(404), failure(409),
            {"data": {"keys": "old-config"}},
        ]
        with patch.object(AgentRole, "provision") as issue, self.assertRaisesRegex(ValueError, "project list"):
            configured_compose_agent("lab", ensure=True)
        issue.assert_not_called()

    def test_existing_config_is_not_recreated_and_new_project_uses_the_reread_version(self):
        self.request.side_effect = [
            failure(404), {"data": {"keys": ["config"]}}, failure(404), record(version=9),
            {"data": {"keys": ["config", "app"]}}, {},
        ]
        with patch.object(AgentRole, "provision", return_value=record()["data"]["data"]) as issue:
            result = configured_compose_agent("lab", ensure=True, render_project="app")
        self.assertEqual(issue.call_args.args[1]["projects"], "config")
        self.assertEqual(result["projects"], ["app", "config"])
        self.assertEqual([call.args[0] for call in self.request.call_args_list],
                         ["GET", "LIST", "GET", "GET", "LIST", "PATCH"])
        self.assertEqual(self.request.call_args.kwargs["data"]["options"], {"cas": 9})

    def test_invalid_bootstrap_does_not_save_a_new_project_or_issue_a_core_identity(self):
        for override in ({"docker_api_port": 0}, {"host_ip": "bad"}, {"role_id": ""}, {"projects": None},
                         {"legacy_templates": {"app": "not enrolled"}}):
            with self.subTest(override=override), patch.object(AgentRole, "provision") as issue:
                self.request.reset_mock()
                self.request.return_value = record(**override)
                with self.assertRaises(ValueError):
                    configured_compose_agent("lab", ensure=True, require_core=True)
                self.request.side_effect = [record(**override), {"data": {"keys": ["app"]}}, {}]
                with self.assertRaises(ValueError):
                    configured_compose_agent("lab", ensure=True, render_project="app")
                self.assertTrue(all(call.args[0] in ("GET", "LIST") for call in self.request.call_args_list))
                issue.assert_not_called()
                self.request.side_effect = None

    def test_invalid_core_template_cannot_publish_an_additional_project(self):
        self.request.side_effect = [record(**CORE, komodo_template=""), {"data": {"keys": ["app"]}}]
        with self.assertRaisesRegex(ValueError, "Komodo template"):
            configured_compose_agent("lab", ensure=True, render_project="app")
        self.assertNotIn("PATCH", [call.args[0] for call in self.request.call_args_list])

    def test_project_update_uses_the_version_after_core_provisioning(self):
        issued = record(version=5, **CORE)
        self.request.side_effect = [record(), {"data": {"keys": ["app"]}}, issued, {}]
        with patch.object(AgentRole, "provision", return_value=issued["data"]["data"]):
            agent = configured_compose_agent("lab", ensure=True, require_core=True, render_project="app")
        self.assertIn("komodo", agent)
        self.assertEqual(self.request.call_args.args, ("PATCH", BOOTSTRAP))
        self.assertEqual(self.request.call_args.kwargs["data"],
                         {"options": {"cas": 5}, "data": {"projects": "app,config"}})

    def test_denied_host_read_is_not_interpreted_as_a_missing_bootstrap(self):
        self.request.side_effect = failure(403)
        with self.assertRaises(HttpStatusError) as error:
            configured_compose_agent("lab", ensure=True)
        self.assertEqual(error.exception.status, 403)
        self.request.assert_called_once()

    def test_denied_discovery_and_stale_version_are_not_silently_ignored(self):
        for responses in ([failure(403)], [{"data": {"keys": ["app"]}}, failure(409)]):
            with self.subTest(responses=responses):
                self.request.side_effect = [record(), *responses]
                with self.assertRaises(HttpStatusError) as error:
                    configured_compose_agent("lab", ensure=True, render_project="app")
                self.assertIs(error.exception, responses[-1])

    def test_first_host_without_periphery_recovers_concurrent_config_creation(self):
        self.request.side_effect = [
            failure(404), failure(404), failure(404), failure(404), {}, failure(409),
            {"data": {"keys": ["config"]}},
        ]
        with patch.object(AgentRole, "provision", side_effect=lambda path, fields: {**fields, **IDENTITY}):
            agent = configured_compose_agent("lab", ensure=True)
        writes = [(call.args[1], call.kwargs["data"]) for call in self.request.call_args_list
                  if call.args[0] == "POST"]
        self.assertEqual(writes, [
            ("/v1/hosts/data/lab/HOSTNAME", {"options": {"cas": 0}, "data": {"value": "lab"}}),
            ("/v1/hosts/data/lab/compose/config", {"options": {"cas": 0}, "data": {"variables": {}}}),
        ])
        self.assertEqual(agent["projects"], ["config", "onboardrr"])
        self.assertIn("hosts/data/lab/HOSTNAME", templates(agent)["/cache/onboardrr.env"])

    def test_discovery_errors_prevent_issuing_an_identity(self):
        def projects():
            return {"data": {"keys": ["app"]}}

        for tail, message in [
            ([failure(403)], "controller policy"),
            ([projects(), failure(403)], "controller policy"),
            ([projects(), failure(404), failure(500)], "500"),
            ([projects(), failure(404), failure(409), projects()], "409"),
        ]:
            with self.subTest(message=message), patch.object(AgentRole, "provision") as issue:
                self.request.side_effect = [failure(404), *tail]
                with self.assertRaisesRegex(ValueError, message):
                    configured_compose_agent("lab", ensure=True)
                issue.assert_not_called()

    def test_core_setup_rereads_the_host_and_preserves_a_separate_identity(self):
        issued = record(version=5, **CORE, komodo_common_mount="shared")
        self.request.side_effect = [record(), issued]
        with patch.object(AgentRole, "provision", return_value=issued["data"]["data"]) as issue:
            agent = configured_compose_agent("lab", ensure=True, require_core=True)
        self.assertEqual(issue.call_args.kwargs["version"], 4)
        self.assertNotEqual(agent["role_id"], agent["komodo"]["role_id"])
        core = templates(agent["komodo"])["/rendered/core.config.toml"]
        self.assertIn('secret "services/data/storage/IP"', core)
        self.assertNotIn("shared/data/config/common/STORAGE_IP", core)

    def test_partial_or_untrusted_retired_identities_are_not_replaced(self):
        for override in [
            {"retired": True}, {"komodo_role_id": "orphan"},
            {"komodo_retired": True, "komodo_auth_mount": "unexpected"},
            {"komodo_retired": True, **CORE, "komodo_role_id": None},
        ]:
            with self.subTest(override=override), patch.object(AgentRole, "provision") as issue:
                self.request.return_value = record(**override)
                with self.assertRaisesRegex(ValueError, "retired|incomplete"):
                    configured_compose_agent("lab", ensure=True, require_core=True)
                issue.assert_not_called()

    def test_retired_core_with_a_live_secret_cannot_silently_skip_the_requested_agent(self):
        self.request.return_value = record(**CORE, komodo_retired=True)
        with patch.object(AgentRole, "provision") as issue:
            with self.assertRaisesRegex(ValueError, "retired Komodo"):
                configured_compose_agent("lab", ensure=True, require_core=True)
            issue.assert_not_called()

    def test_controller_and_host_are_checked_before_bootstrap(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "controller"):
            configured_compose_agent("lab", ensure=True)
        with self.assertRaisesRegex(ValueError, "host name"):
            configured_compose_agent("other/lab", ensure=True)
        self.request.assert_not_called()

    def test_retired_identities_require_explicit_agent_setup(self):
        with (patch.dict(os.environ, {"ONBOARDRR_BAO_AGENT_TOKEN_FILE": "/fixture/reader"}),
              patch("onboardrr.compose_agent.token_file", return_value="fixture"),
              patch.object(AgentRole, "provision") as issue):
            host = record(retired=True)
            del host["data"]["data"]["secret_id"]
            self.request.return_value = host
            with self.assertRaisesRegex(ValueError, "retired host identity"):
                configured_compose_agent("lab")
            self.request.return_value = record(komodo_retired=True, komodo_auth_mount=KOMODO_AUTH)
            with self.assertRaisesRegex(ValueError, "retired Komodo identity"):
                configured_compose_agent("lab", require_core=True)
            issue.assert_not_called()

    def test_core_setup_identifies_missing_policy_and_preserves_service_errors(self):
        for code, message in [(403, "controller policy"), (404, "controller policy"), (503, "503")]:
            with (self.subTest(code=code), patch.object(AgentRole, "provision", side_effect=failure(code)),
                  self.assertRaisesRegex(ValueError, message)):
                self.request.return_value = record()
                configured_compose_agent("lab", ensure=True, require_core=True)

    def test_legacy_config_keeps_its_template_when_variables_are_not_enabled(self):
        self.request.return_value = record(auth_mount="other", legacy_templates={"config": "KEY=fixture"})
        result = configured_compose_agent("lab", ensure=True)
        self.assertEqual(templates(result), {"/cache/config.env": "KEY=fixture"})

    def test_concurrent_identity_change_stops_rendering(self):
        for core in (True, False):
            with self.subTest(core=core):
                current = record()
                if not core:
                    fields = current["data"]["data"]
                    del fields["secret_id"]
                    fields["retired"] = True
                issued = record(**CORE) if core else record()
                self.request.side_effect = [current, record(version=6, secret_id="changed")]
                with (
                    patch.object(AgentRole, "provision", return_value=issued["data"]["data"]),
                    self.assertRaisesRegex(ValueError, "record changed"),
                ):
                    configured_compose_agent("lab", ensure=True, require_core=core)

    def test_invalid_network_settings_and_shared_core_credentials_are_rejected(self):
        for overrides, message in [
            ({"host_ip": "lab.local"}, "IPv4"), ({"host_ip": 123}, "IPv4"),
            ({"legacy_templates": {"other": "unused"}}, "invalid legacy"),
            ({"auth_mount": "invalid/mount"}, "AppRole mount"),
            ({"komodo_role_id": IDENTITY["role_id"]}, "separate AppRole"),
            ({**CORE, "komodo_auth_mount": "invalid/mount"}, "Komodo Agent"),
            ({**CORE, "komodo_newt_mount": "other"}, "Newt mount"),
            ({**CORE, "komodo_common_mount": "a/b"}, "KV mount"),
        ]:
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, message):
                self.request.return_value = record(**overrides)
                configured_compose_agent("lab", ensure=True)
