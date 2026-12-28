"""Managed OpenBao bootstrap and SecretID retirement with no network access."""

import os
import re
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr.agent_identities import KOMODO_AUTH, MANAGED_AUTH, AgentRole
from onboardrr.compose_agent import configured_compose_agent, retire_agent_credentials
from onboardrr.http_json import HttpStatusError, HttpTransportError

PATH = "deployments/compose-agent/lab"


class ManagedAgentPolicyTest(unittest.TestCase):
    def test_agent_tokens_only_manage_their_own_lifetime(self):
        policies = Path(__file__).resolve().parents[1] / "provisioning/openbao"
        for policy in ("onboardrr-compose-host", "onboardrr-komodo-core"):
            with self.subTest(policy=policy):
                contents = (policies / f"{policy}.hcl").read_text()
                paths = dict(re.findall(r'path "auth/token/([^"]+)"\s*\{([^}]+)\}', contents))
                self.assertEqual(set(paths), {"lookup-self", "renew-self", "revoke-self"})
                for action, rules in paths.items():
                    self.assertEqual(re.findall(r'"([^"]+)"', rules), ["read" if action == "lookup-self" else "update"])


class AgentIdentityTest(unittest.TestCase):
    def setUp(self):
        self.bao = Mock(headers={"X-Vault-Token": "controller"})
        self.enterContext(patch("onboardrr.compose_agent.configured_openbao", return_value=self.bao))
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_BAO_URL": "https://bao.example"}, clear=True))
        self.roles = (AgentRole(self.bao, "lab"), AgentRole(self.bao, "lab", core=True))
        self.record = {"projects": "config,web", "docker_api_port": "2345"}
        self.active = {}
        self.version = 2
        self.bao.fields_with_version.side_effect = lambda path, *keys: (self.record.copy(), self.version)
        self.bao.patch.side_effect = self.patch_record
        self.bao.service.request.side_effect = self.request
        self.destroyed = []

    def patch_record(self, path, fields, *, version):
        self.assertEqual((path, version), (PATH, self.version))
        self.record.update(fields)
        self.record = {key: value for key, value in self.record.items() if value is not None}
        self.version += 1

    def request(self, method, path, *, headers, operation, data=None):
        if path == "/v1/auth/token/revoke-self":
            self.assertEqual(headers, {"X-Vault-Token": "temporary"})
            return None
        for role in self.roles:
            if path == f"/v1/auth/{role.mount}/login":
                self.assertEqual(headers, {})
                return {"auth": {"client_token": "temporary", "policies": [role.policy],
                                 "metadata": {"role_name": role.role}}}
            if not path.startswith(role.endpoint + "/"):
                continue
            self.assertEqual(headers, self.bao.headers)
            if path.endswith("/role-id"):
                return {"data": {"role_id": role.name + "-role"}}
            if path.endswith("/secret-id"):
                self.active[role.name + "-new"] = role.name + "-issued"
                return {"data": {"secret_id": role.name + "-new", "secret_id_accessor": role.name + "-issued"}}
            if path.endswith("/secret-id/lookup"):
                if data["secret_id"] not in self.active:
                    return None
                return {"data": {"secret_id_accessor": self.active[data["secret_id"]]}}
            if path.endswith("/secret-id-accessor/destroy"):
                accessor = data["secret_id_accessor"]
                self.assertIn(accessor, self.active.values())
                self.destroyed.append(accessor)
                self.active = {key: value for key, value in self.active.items() if value != accessor}
                return None
        self.fail(f"Unexpected operation {operation}")

    def enroll(self):
        for role in self.roles:
            self.active[role.name + "-old"] = role.name + "-saved"
            self.record.update({
                role.prefix + "role_id": role.name + "-role",
                role.prefix + "auth_mount": role.mount,
                role.prefix + "secret_id": role.name + "-old",
                role.prefix + "secret_id_accessor": role.name + "-saved",
            })

    def test_invalid_login_policy_revokes_verification_token_and_only_new_secret(self):
        self.enroll()

        def mismatch(*args, **kwargs):
            result = self.request(*args, **kwargs)
            if args[1].endswith("/login"):
                result["auth"]["metadata"]["role_name"] = "elsewhere"
            return result

        self.bao.service.request.side_effect = mismatch
        for role in self.roles:
            with self.subTest(role=role.name), self.assertRaisesRegex(ValueError, "policy"):
                role.provision(PATH, self.record, version=self.version)
        self.assertEqual(self.destroyed, ["compose-issued", "komodo-issued"])
        self.assertEqual(set(self.active), {"compose-old", "komodo-old"})
        self.assertEqual(sum(call.args[1].endswith("/revoke-self")
                             for call in self.bao.service.request.call_args_list), 2)
        self.bao.patch.assert_not_called()

    def test_verification_failure_and_rejected_write_clean_up(self):
        with (
            patch.object(self.roles[0], "verify", side_effect=HttpTransportError("login failed")),
            self.assertRaises(HttpTransportError),
        ):
            self.roles[0].provision(PATH, self.record)
        self.bao.create.side_effect = HttpStatusError("OpenBao", "create", 403)
        with self.assertRaises(HttpStatusError):
            self.roles[0].provision(PATH, self.record)
        self.assertEqual(self.destroyed, ["compose-issued", "compose-issued"])
        self.assertEqual(self.active, {})

    def test_concurrent_kv_creation_preserves_the_winning_record(self):
        self.enroll()
        self.bao.create.side_effect = HttpStatusError("OpenBao", "create", 400)
        self.assertEqual(self.roles[0].provision(PATH, {}), self.record)
        self.assertEqual(self.destroyed, ["compose-issued"])
        self.assertEqual(set(self.active), {"compose-old", "komodo-old"})

    def test_lost_success_response_recovers_persisted_identities(self):
        def commit(*args, **kwargs):
            self.patch_record(*args, **kwargs)
            raise HttpTransportError("response lost")

        self.bao.create.side_effect = lambda path, data: commit(path, data, version=self.version)
        self.bao.patch.side_effect = commit
        self.roles[0].provision(PATH, self.record)
        self.roles[1].provision(PATH, self.record, version=self.version)
        self.assertEqual(self.record["secret_id_accessor"], "compose-issued")
        self.assertEqual(self.record["komodo_secret_id_accessor"], "komodo-issued")
        self.assertEqual(self.destroyed, [])

    def test_ambiguous_write_keeps_potentially_active_identity_for_review(self):
        self.bao.patch.side_effect = HttpTransportError("response lost")
        self.bao.fields_with_version.side_effect = HttpTransportError("unavailable")
        with self.assertRaisesRegex(ValueError, "Cannot confirm") as failure:
            self.roles[1].provision(PATH, self.record, version=self.version)
        self.assertNotIn("komodo-new", str(failure.exception))
        self.assertEqual(self.destroyed, [])

    def test_retirement_preflights_both_roles_before_any_changes(self):
        self.enroll()
        for key, changed in (("komodo_auth_mount", "manual"), ("komodo_role_id", "other"),
                             ("komodo_secret_id_accessor", "other"), ("komodo_secret_id", "unknown")):
            with self.subTest(key=key), patch.dict(self.record, {key: changed}), self.assertRaises(ValueError):
                retire_agent_credentials("lab", apply=True)
        self.bao.patch.assert_not_called()
        self.assertEqual(self.destroyed, [])

    def test_explicit_retirement_preserves_configuration_and_allows_scoped_reenrollment(self):
        self.enroll()
        del self.record["secret_id_accessor"]  # Previously managed record.
        expected = {"device": "lab", "agents": ["compose", "komodo"], "status": "preview"}
        self.assertEqual(retire_agent_credentials("lab"), expected)
        self.bao.patch.assert_not_called()
        self.assertEqual(self.destroyed, [])
        self.assertEqual(retire_agent_credentials("lab", apply=True), {**expected, "status": "retired"})
        self.assertEqual(retire_agent_credentials("lab", apply=True)["status"], "absent")
        self.assertEqual(self.destroyed, ["compose-saved", "komodo-saved"])
        self.assertFalse(any("secret_id" in key for key in self.record))
        self.assertEqual(self.record["auth_mount"], MANAGED_AUTH)
        self.assertEqual(self.record["komodo_auth_mount"], KOMODO_AUTH)
        initial = configured_compose_agent("lab", ensure=True)
        self.assertEqual(initial["projects"], ["config", "web"])
        self.assertEqual(initial["docker_api_port"], 2345)
        self.assertEqual(initial["secret_id"], "compose-new")
        self.assertNotIn("komodo", initial)
        self.assertNotIn("secret_id_accessor", initial)
        core = configured_compose_agent("lab", ensure=True, require_core=True)
        self.assertEqual(core["komodo"]["secret_id"], "komodo-new")
        self.assertNotIn("secret_id_accessor", core["komodo"])

    def test_retirement_resumes_after_partial_failure_and_blocks_provisioning(self):
        self.enroll()
        def lost_reply(method, path, **kwargs):
            result = self.request(method, path, **kwargs)
            if path.endswith("/destroy"):
                raise HttpTransportError("response lost")
            return result

        self.bao.service.request.side_effect = lost_reply
        with self.assertRaises(HttpTransportError):
            retire_agent_credentials("lab", apply=True)
        self.bao.service.request.side_effect = self.request
        self.assertTrue(self.record["retirement_pending"])
        with self.assertRaisesRegex(ValueError, "Finish OpenBao"):
            configured_compose_agent("lab", ensure=True)
        self.assertEqual(retire_agent_credentials("lab", apply=True)["status"], "retired")
        self.assertEqual(self.destroyed, ["compose-saved", "komodo-saved"])
        self.assertEqual(self.active, {})

    def test_retirement_refuses_an_unconfirmed_revocation(self):
        self.enroll()
        with patch.object(AgentRole, "destroy", return_value=None), self.assertRaisesRegex(ValueError, "did not confirm"):
            retire_agent_credentials("lab", apply=True)
        self.assertTrue(self.record["retirement_pending"])
        self.assertEqual(self.record["secret_id"], "compose-old")

    def test_host_bootstrap_changes_during_preflight_block_revocation(self):
        self.enroll()

        def change(path, fields, *, version):
            self.patch_record(path, fields, version=version)
            self.record["secret_id"] = "operator-replaced"

        self.bao.patch.side_effect = change
        with self.assertRaisesRegex(ValueError, "bootstrap changed"):
            retire_agent_credentials("lab", apply=True)
        self.assertEqual(self.destroyed, [])

    def test_pending_retirement_cannot_revoke_a_replacement_without_the_saved_accessor(self):
        self.enroll()
        self.record["retirement_pending"] = True
        del self.record["komodo_secret_id_accessor"]
        self.record["komodo_secret_id"] = "operator-replacement"
        self.active["operator-replacement"] = "operator-accessor"
        with self.assertRaises(ValueError):
            retire_agent_credentials("lab", apply=True)
        self.assertEqual(self.destroyed, [])
        self.bao.patch.assert_not_called()

    def test_role_lookup_errors_never_result_in_role_creation(self):
        with self.assertRaisesRegex(ValueError, "host name"):
            AgentRole(self.bao, "invalid/name")
        self.bao.service.request.assert_not_called()
        for result in (HttpStatusError("OpenBao", "role", 403), None, {"data": {"role_id": "bad/id"}}):
            self.bao.service.request.side_effect = [result]
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.roles[1].ensure_role()
        self.assertTrue(all(call.args[0] == "GET" for call in self.bao.service.request.call_args_list))

    def test_role_creation_respects_the_distinct_controller_policy_parameter_types(self):
        limits = {"secret_id_num_uses": "0", "secret_id_ttl": "0", "token_num_uses": "0"}
        for role, policy, flag, extra in (
            (self.roles[0], "onboardrr-compose-host", "true", limits),
            (self.roles[1], "onboardrr-komodo-core", True, {}),
        ):
            self.bao.service.request.side_effect = [
                HttpStatusError("OpenBao", "role", 404), None, {"data": {"role_id": "assigned"}},
            ]
            self.assertEqual(role.ensure_role(), "assigned")
            _, write, read = self.bao.service.request.call_args_list[-3:]
            self.assertEqual(write.args, ("POST", role.endpoint))
            self.assertEqual(write.kwargs["data"], {
                "bind_secret_id": flag, "token_no_default_policy": flag,
                "token_policies": policy, "token_period": "3600", **extra,
            })
            self.assertEqual(read.args, ("GET", role.endpoint + "/role-id"))

    def test_missing_verification_token_rolls_back_only_the_issued_identity(self):
        self.enroll()

        def login(method, path, **kwargs):
            if path.endswith("/login"):
                return {"auth": {"client_token": ""}}
            return self.request(method, path, **kwargs)

        self.bao.service.request.side_effect = login
        with self.assertRaisesRegex(ValueError, "verification token"):
            self.roles[0].provision(PATH, self.record, version=self.version)
        self.assertEqual(self.destroyed, ["compose-issued"])
        self.assertEqual(set(self.active), {"compose-old", "komodo-old"})
        self.bao.patch.assert_not_called()

    def test_rejected_patch_rolls_back_even_when_reread_is_unavailable(self):
        conflict = HttpStatusError("OpenBao", "patch", 409)
        self.bao.patch.side_effect = conflict
        self.bao.fields_with_version.side_effect = HttpTransportError("unavailable")
        with self.assertRaises(HttpStatusError) as failure:
            self.roles[1].provision(PATH, self.record, version=self.version)
        self.assertIs(failure.exception, conflict)
        self.assertEqual(self.destroyed, ["komodo-issued"])

    def test_ambiguous_patch_preserves_the_issued_identity_if_the_read_may_be_stale(self):
        self.bao.patch.side_effect = HttpStatusError("OpenBao", "patch", 408)
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.roles[0].provision(PATH, self.record, version=self.version)
        self.assertEqual(self.destroyed, [])
        self.assertEqual(self.active, {"compose-new": "compose-issued"})

    def test_unconfirmed_patch_discards_a_losing_identity_but_preserves_a_referenced_one(self):
        self.enroll()
        self.bao.patch.side_effect = HttpTransportError("response lost")
        version = self.version - 1
        with self.assertRaises(HttpTransportError):
            self.roles[0].provision(PATH, self.record, version=version)
        self.assertEqual(self.destroyed, ["compose-issued"])
        self.record["komodo_secret_id"] = "komodo-new"
        with self.assertRaisesRegex(ValueError, "changed OpenBao"):
            self.roles[1].provision(PATH, self.record, version=version)
        self.assertEqual(self.destroyed, ["compose-issued"])
        self.assertIn("komodo-new", self.active)

    def test_missing_record_is_absent_but_denied_access_is_not(self):
        self.bao.fields_with_version.side_effect = [
            HttpStatusError("OpenBao", "read", 404), HttpStatusError("OpenBao", "read", 403),
        ]
        self.assertEqual(retire_agent_credentials("lab", apply=True)["status"], "absent")
        with self.assertRaisesRegex(HttpStatusError, "403"):
            retire_agent_credentials("lab", apply=True)
        self.bao.service.request.assert_not_called()
        self.bao.patch.assert_not_called()

    def test_only_confirmed_missing_secret_can_finish_a_pending_retirement(self):
        self.enroll()
        self.record = {key: value for key, value in self.record.items() if not key.startswith("komodo_")}
        self.record["retirement_pending"] = True
        self.active.pop("compose-old")
        role = {"data": {"role_id": "compose-role"}}
        self.bao.service.request.side_effect = [
            role, HttpStatusError("OpenBao", "lookup", 403),
            role, HttpStatusError("OpenBao", "lookup", 404),
        ]
        with self.assertRaisesRegex(HttpStatusError, "403"):
            retire_agent_credentials("lab", apply=True)
        self.bao.patch.assert_not_called()
        self.assertEqual(retire_agent_credentials("lab", apply=True),
                         {"device": "lab", "agents": ["compose"], "status": "retired"})
        self.assertTrue(self.record["retired"])
        self.assertNotIn("retirement_pending", self.record)
        self.assertEqual(self.active, {"komodo-old": "komodo-saved"})

    def test_lost_final_patch_requires_readback_and_retry_without_duplicate_revocations(self):
        self.enroll()

        def drop_final_write(path, fields, *, version):
            if fields.get("retirement_pending") is True:
                self.patch_record(path, fields, version=version)

        self.bao.patch.side_effect = drop_final_write
        with self.assertRaisesRegex(ValueError, "confirm Agent retirement"):
            retire_agent_credentials("lab", apply=True)
        self.assertTrue(self.record["retirement_pending"])
        self.bao.patch.side_effect = self.patch_record
        self.assertEqual(retire_agent_credentials("lab", apply=True)["status"], "retired")
        self.assertEqual(self.destroyed, ["compose-saved", "komodo-saved"])
