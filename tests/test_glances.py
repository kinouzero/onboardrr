import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from onboardrr import glances
from onboardrr.inventory import PROFILE, Inventory

HUB_ID = "a" * 24
HUB_SERVER = "b" * 24
TARGET_SERVER = "c" * 24
TEMPLATE_ID = "d" * 24
AGENT_STACK = "e" * 24
HUB = """
configs:
  glances-central:
    content: |
      [serverlist]
      server_1_alias = zero
      server_1_name = 127.0.0.1
      server_1_port = 61210
      server_1_protocol = rest
  glances-gateway:
    content: |
      server {
          location /hosts/zero/ {
              proxy_pass http://127.0.0.1:61210/;
          }
      }

services:
  glances:
    image: glances
  glances-gateway:
    image: nginx
  wud:
    image: wud
"""
TEMPLATE = """
configs:
  glances-agent:
    content: |
      [outputs]
      webui_allowed_hosts=${HOST_IP}
services:
  glances-agent:
    configs:
      - source: glances-agent
        target: /etc/glances/agent.conf
    container_name: glances-agent
    healthcheck:
      test: [CMD, test]
    image: glances
    labels:
      docker.stack: monitoring
    network_mode: host
"""
SHARED = """
# Preserve this operator comment.
services:
  node-exporter:
    image: prometheus
networks:
  default:
    external: true
    name: ${HOSTNAME}
"""
BINDINGS = """HOSTNAME=[[PI_LAB_HOSTNAME]]
HOST_IP=[[PI_LAB_IP]]
DOCKER_API_PORT=[[DOCKER_API_PORT]]
TZ=[[TZ]]
"""


def stack(identifier, name, server, contents, environment=""):
    return {"_id": {"$oid": identifier}, "name": name, "config": {
        "server_id": server, "project_name": "monitoring", "file_contents": contents, "environment": environment,
    }}


class Komodo:
    def __init__(self):
        self.calls = []
        self.stacks = {
            HUB_ID: stack(HUB_ID, "zero-monitoring", HUB_SERVER, HUB),
            TEMPLATE_ID: stack(TEMPLATE_ID, "stack-monitoring", "", TEMPLATE),
        }

    def _request(self, route, action, params):
        self.calls.append((action, copy.deepcopy(params)))
        if action == "ListServers":
            return [{"id": identifier, "name": name, "info": {"state": "Ok"}}
                    for identifier, name in ((HUB_SERVER, "zero"), (TARGET_SERVER, "pi-lab"))]
        if action == "ListStacks":
            return [{"id": identifier, "name": item["name"], "info": {"server_id": item["config"]["server_id"]}}
                    for identifier, item in self.stacks.items()]
        if action == "ListSecrets":
            return ["PI_LAB_HOSTNAME", "PI_LAB_IP", "GLANCES_PORT", "DOCKER_API_PORT", "TZ"]
        if action == "GetStack":
            return copy.deepcopy(next(item for identifier, item in self.stacks.items()
                                      if params["stack"] in (identifier, item["name"])))
        if action == "CreateStack":
            self.stacks[AGENT_STACK] = {"_id": {"$oid": AGENT_STACK}, **copy.deepcopy(params)}
            return copy.deepcopy(self.stacks[AGENT_STACK])
        if action == "UpdateStack":
            item = self.stacks[params["id"]]
            item["config"].update(params["config"])
            return copy.deepcopy(item)
        if action in ("DeployStack", "DestroyStack"):
            return {"_id": {"$oid": "f" * 24}, "status": "Complete", "success": True}
        if action == "DeleteStack":
            return self.stacks.pop(params["id"])
        raise AssertionError(action)

    @property
    def writes(self):
        return [(action, params) for action, params in self.calls
                if action in {"CreateStack", "UpdateStack", "DeployStack", "DestroyStack", "DeleteStack"}]


class GlancesTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(tmp) / "inventory.db"
        inventory = Inventory(self.database)
        self.device = inventory.add("pi-lab", "192.168.1.20", "operator", 22, PROFILE)
        self.komodo = Komodo()
        self.enterContext(patch("onboardrr.glances.stored_host_ipv4", side_effect={
            "pi-lab": "192.168.1.20", "zero": "192.168.1.30",
        }.get))
        self.enterContext(patch("onboardrr.glances.configured_openbao")).return_value.read.return_value = ("61208",)
        self.live = self.enterContext(patch("onboardrr.glances.await_hub"))
        self.project = self.enterContext(patch.object(glances, "agent_project", return_value=(False, None)))
        self.enterContext(patch("onboardrr.glances.health_json", return_value={"version": "4.5.9"}))

    def run_glances(self, **options):
        return glances.reconcile_glances(self.komodo, self.database, self.device, **options)

    def test_local_agent_only_changes_the_hub_and_preserves_a_residual_monitoring_stack(self):
        self.project.return_value = (True, "baseline")
        for residual in (False, True):
            with self.subTest(residual=residual):
                if residual:
                    self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED)
                self.komodo.calls.clear()
                before = copy.deepcopy(self.komodo.stacks)
                self.assertFalse(self.run_glances()["create_agent"])
                self.assertFalse(self.komodo.writes)
                self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
                record = glances.read_registration(self.database, self.device["id"])
                self.assertTrue(record["local_agent"])
                self.assertFalse(record["agent"] or record["created_stack"] or record["stack"])
                self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
                with patch.object(glances, "agent_project", side_effect=AssertionError):
                    self.assertFalse(self.run_glances(remove=True)["remove_agent"])
                    self.assertEqual(self.run_glances(apply=True, remove=True)["status"], "removed")
                self.assertEqual([action for action, _ in self.komodo.writes],
                                 ["UpdateStack", "DeployStack", "UpdateStack", "DeployStack"])
                for action, params in self.komodo.writes:
                    if action == "DeployStack":
                        self.assertEqual(params, {"stack": HUB_ID, "services": glances.HUB_SERVICES})
                    else:
                        self.assertEqual(params["id"], HUB_ID)
                self.assertNotIn("ListStacks", [action for action, _ in self.komodo.calls])
                self.assertIsNone(glances.read_registration(self.database, self.device["id"]))
                self.assertEqual(self.komodo.stacks.get(AGENT_STACK), before.get(AGENT_STACK))

    def test_local_migration_relinquishes_legacy_agent_ownership_without_destroying_it(self):
        self.run_glances(apply=True)
        self.komodo.calls.clear()
        self.project.return_value = (True, "baseline")
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        self.assertFalse(self.komodo.writes)
        self.project.return_value = (False, None)
        with self.assertRaisesRegex(ValueError, "local monitoring baseline"):
            self.run_glances(apply=True)
        self.run_glances(apply=True, remove=True)
        self.assertEqual([action for action, _ in self.komodo.writes], ["UpdateStack", "DeployStack"])
        self.assertIn(AGENT_STACK, self.komodo.stacks)

    def test_unknown_agent_or_incomplete_baseline_never_triggers_a_komodo_deployment(self):
        for probe in ((True, None), (False, "other")):
            with self.subTest(probe=probe):
                self.project.return_value = probe
                with self.assertRaisesRegex(ValueError, "monitoring"):
                    self.run_glances(apply=True)
                self.assertFalse(self.komodo.writes)
                self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_migration_with_a_reused_hub_entry_releases_an_agent_only_receipt(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = glances.hub_source(hub, "pi-lab")[0]
        hub["environment"] = "PI_LAB_IP=[[PI_LAB_IP]]\n"
        self.run_glances(apply=True)
        self.assertTrue(glances.read_registration(self.database, self.device["id"])["agent"])
        self.komodo.calls.clear()
        self.project.return_value = (True, "baseline")
        self.run_glances(apply=True)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))
        self.assertFalse(self.komodo.writes)

    def test_local_registration_reuses_existing_route_and_only_needs_hub_aliases(self):
        self.project.return_value = (True, "baseline")
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = glances.hub_source(hub, "pi-lab")[0]
        hub["environment"] = "PI_LAB_IP=[[PI_LAB_IP]]\n"
        request = self.komodo._request

        def hub_aliases(route, action, params):
            return ["PI_LAB_IP", "GLANCES_PORT"] if action == "ListSecrets" else request(route, action, params)

        with patch.object(self.komodo, "_request", side_effect=hub_aliases):
            self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        self.assertEqual(self.run_glances(remove=True, apply=True)["status"], "absent")
        self.assertFalse(self.komodo.writes)

    def test_existing_komodo_agent_matches_the_active_compose_project(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, TEMPLATE, BINDINGS)
        self.project.return_value = (True, "monitoring")
        self.assertFalse(self.run_glances()["create_agent"])
        self.project.return_value = (True, "other")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)

    def test_project_collision_blocks_both_preview_and_apply_without_leaving_an_enrollment(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "operator-stack", TARGET_SERVER, SHARED, BINDINGS)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(ValueError, "already managed"):
                self.run_glances(apply=apply)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))
        self.assertFalse(self.komodo.writes)

    def test_incomplete_or_unusable_komodo_inventory_blocks_before_any_mutation(self):
        with patch.dict(self.device, name="not/a/host"), self.assertRaisesRegex(ValueError, "DNS label"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.calls)
        with patch.dict(self.device, name="zero"), self.assertRaisesRegex(ValueError, "secondary"):
            self.run_glances(apply=True)
        stack_row = self.komodo.stacks[HUB_ID]
        with patch.dict(stack_row, _id=None), self.assertRaisesRegex(ValueError, "stack ID"):
            self.run_glances(apply=True)
        for key in ("file_contents", "environment"):
            with (
                self.subTest(key=key),
                patch.dict(stack_row["config"], {key: ["invalid"]}),
                self.assertRaisesRegex(ValueError, "stack configuration"),
            ):
                self.run_glances(apply=True)
        request = self.komodo._request

        def disconnected(route, action, params):
            result = request(route, action, params)
            if action == "ListServers":
                result[0]["info"]["state"] = "NotOk"
            return result

        with patch.object(self.komodo, "_request", side_effect=disconnected), self.assertRaisesRegex(ValueError, "Connect"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_unusable_target_stack_blocks_enrollment_before_writes(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, BINDINGS)
        request = self.komodo._request

        def read_stack(route, action, params):
            reply = request(route, action, params)
            if action == "GetStack" and params["stack"] == AGENT_STACK:
                reply["config"] = invalid
            return reply

        valid = self.komodo.stacks[AGENT_STACK]["config"]
        for invalid in (None, {**valid, "server_id": ""}, {**valid, "file_contents": "[]"},
                        {**valid, "file_contents": "services: []"},
                        {**valid, "file_contents": "services: {glances-agent: null}"}):
            with (self.subTest(config=invalid), patch.object(self.komodo, "_request", side_effect=read_stack),
                  self.assertRaisesRegex(ValueError, "stack configuration")):
                self.run_glances(apply=True)
            self.assertFalse(self.komodo.writes)
            self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_recorded_hub_id_change_prevents_both_retry_and_retirement(self):
        self.run_glances(apply=True)
        original = glances.read_registration(self.database, self.device["id"])
        self.komodo.stacks[HUB_ID]["_id"]["$oid"] = "3" * 24
        self.komodo.calls.clear()
        for remove in (False, True):
            with self.subTest(remove=remove), self.assertRaisesRegex(ValueError, "recorded resources"):
                self.run_glances(apply=True, remove=remove)
        self.assertEqual(glances.read_registration(self.database, self.device["id"]), original)
        self.assertFalse(self.komodo.writes)

    def test_wrong_server_in_creation_receipt_blocks_deployment_and_can_be_reconciled(self):
        request = self.komodo._request

        def wrong_server(route, action, params):
            result = request(route, action, params)
            if action == "CreateStack":
                result["config"]["server_id"] = HUB_SERVER
            return result

        with patch.object(self.komodo, "_request", side_effect=wrong_server), self.assertRaises(ValueError):
            self.run_glances(apply=True)
        self.assertEqual([action for action, _ in self.komodo.writes], ["CreateStack"])
        self.assertIsNone(glances.read_registration(self.database, self.device["id"])["stack"])
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        self.assertEqual(sum(action == "CreateStack" for action, _ in self.komodo.writes), 1)

    def test_missing_configuration_in_an_update_receipt_blocks_deployment_until_verified(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, BINDINGS)
        request = self.komodo._request

        def incomplete(route, action, params):
            result = request(route, action, params)
            if action == "UpdateStack":
                result["config"] = None
            return result

        with patch.object(self.komodo, "_request", side_effect=incomplete), self.assertRaises(ValueError):
            self.run_glances(apply=True)
        self.assertEqual([action for action, _ in self.komodo.writes], ["UpdateStack"])
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")

    def test_unconfirmed_deletion_keeps_the_receipt_and_does_not_repeat_a_completed_removal(self):
        self.run_glances(apply=True)
        request = self.komodo._request

        def unexpected_id(route, action, params):
            result = request(route, action, params)
            if action == "DeleteStack":
                result["_id"]["$oid"] = "3" * 24
            return result

        with (
            patch.object(self.komodo, "_request", side_effect=unexpected_id),
            self.assertRaisesRegex(ValueError, "confirm Glances stack removal"),
        ):
            self.run_glances(apply=True, remove=True)
        self.assertNotIn(AGENT_STACK, self.komodo.stacks)
        self.assertIsNotNone(glances.read_registration(self.database, self.device["id"]))
        self.komodo.calls.clear()
        self.assertEqual(self.run_glances(apply=True, remove=True)["status"], "removed")
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_hub_write_receipt_must_match_the_recorded_stack_before_deployment(self):
        request = self.komodo._request

        def replaced(route, action, params):
            result = request(route, action, params)
            if action == "UpdateStack" and params["id"] == HUB_ID:
                result["_id"]["$oid"] = AGENT_STACK
            return result

        with patch.object(self.komodo, "_request", side_effect=replaced), self.assertRaises(ValueError):
            self.run_glances(apply=True)
        self.assertTrue(glances.read_registration(self.database, self.device["id"])["pending"])
        self.assertEqual([params["stack"] for action, params in self.komodo.writes if action == "DeployStack"],
                         [AGENT_STACK])

    def test_preview_install_retry_and_retire_agent_only_stack(self):
        preview = self.run_glances()
        self.assertTrue(preview["create_agent"])
        self.assertTrue(preview["register"])
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        config = self.komodo.stacks[AGENT_STACK]["config"]
        self.assertEqual(set(yaml.safe_load(config["file_contents"])["services"]), {"glances-agent"})
        self.assertIn("HOST_IP=[[PI_LAB_IP]]", config["environment"])
        self.assertIn(("DeployStack", {"stack": AGENT_STACK, "services": ["glances-agent"]}), self.komodo.writes)
        self.assertIn(("DeployStack", {"stack": HUB_ID, "services": ["glances", "glances-gateway"]}), self.komodo.writes)
        self.komodo.calls.clear()
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        self.assertFalse(self.komodo.writes)
        self.assertTrue(self.run_glances(remove=True)["remove_agent"])
        self.assertFalse(self.komodo.writes)
        self.assertEqual(self.run_glances(remove=True, apply=True)["status"], "removed")
        self.assertNotIn(AGENT_STACK, self.komodo.stacks)
        self.assertIn(("DestroyStack", {"stack": AGENT_STACK, "services": ["glances-agent"], "remove_orphans": False}),
                      self.komodo.writes)
        self.assertNotIn("pi-lab", self.komodo.stacks[HUB_ID]["config"]["file_contents"])
        self.assertEqual(self.run_glances(remove=True, apply=True)["status"], "absent")

    def test_removed_from_shared_stack_without_recreating_other_services(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, BINDINGS)
        self.run_glances(apply=True)
        self.run_glances(remove=True, apply=True)
        config = self.komodo.stacks[AGENT_STACK]["config"]
        self.assertEqual(yaml.safe_load(config["file_contents"]), yaml.safe_load(SHARED))
        self.assertIn("# Preserve this operator comment.", config["file_contents"])
        self.assertEqual(config["environment"], BINDINGS)
        self.assertNotIn("DeleteStack", [action for action, _ in self.komodo.writes])

    def test_existing_glances_bindings_survive_retirement_from_a_shared_stack(self):
        environment = BINDINGS + "GLANCES_PORT=[[GLANCES_PORT]]\n"
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["environment"] = "PI_LAB_IP=[[PI_LAB_IP]]\n"
        target = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, environment)
        self.komodo.stacks[AGENT_STACK] = target
        self.run_glances(apply=True)
        self.run_glances(apply=True, remove=True)
        self.assertEqual(hub["environment"], "PI_LAB_IP=[[PI_LAB_IP]]\n")
        self.assertEqual(target["config"]["environment"], environment)
        self.assertEqual(yaml.safe_load(target["config"]["file_contents"]), yaml.safe_load(SHARED))

    def test_existing_matching_glances_config_keeps_its_comments_and_block_scalar(self):
        config = TEMPLATE.split("services:", 1)[0].replace("content: |", "content: | # operator-managed")
        target = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, config + SHARED, BINDINGS)
        self.komodo.stacks[AGENT_STACK] = target
        self.run_glances(apply=True)
        self.assertIn(config, target["config"]["file_contents"])
        self.run_glances(apply=True, remove=True)
        self.assertIn(config, target["config"]["file_contents"])

    def test_hub_inherited_content_is_rejected_before_agent_enrollment(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = HUB.replace("configs:", "x-shared: &shared").replace(
            "services:", "configs:\n  <<: *shared\nservices:",
        )
        with self.assertRaises(ValueError):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)

    def test_hub_edit_refuses_a_second_content_field_that_masks_the_new_configuration(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = HUB.replace("    content: |", "    content: ignored\n    content: |", 1)
        with self.assertRaisesRegex(ValueError, "safely edit"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)

    def test_reused_agent_and_registration_are_not_claimed(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, TEMPLATE, BINDINGS)
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = glances.hub_source(hub, "pi-lab")[0]
        hub["environment"] = "PI_LAB_IP=[[PI_LAB_IP]]\n"
        self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
        self.assertEqual(self.run_glances(remove=True, apply=True)["status"], "absent")
        self.assertFalse(self.komodo.writes)

    def test_existing_agent_with_an_old_device_label_is_not_owned_by_the_new_registration(self):
        source = TEMPLATE.replace("docker.stack: monitoring", f"{glances.OWNER}: {self.device['id']}")
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, source, BINDINGS)
        self.run_glances(apply=True)
        self.assertFalse(glances.read_registration(self.database, self.device["id"])["agent"])
        original = copy.deepcopy(self.komodo.stacks[AGENT_STACK])
        self.komodo.calls.clear()
        self.run_glances(remove=True, apply=True)
        self.assertEqual(self.komodo.stacks[AGENT_STACK], original)
        self.assertNotIn("DestroyStack", [action for action, _ in self.komodo.writes])

    def test_disappearing_reused_agent_cannot_be_replaced_silently_on_retry(self):
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, TEMPLATE, BINDINGS)
        self.run_glances(apply=True)
        self.komodo.stacks[AGENT_STACK]["config"]["file_contents"] = SHARED
        self.komodo.calls.clear()
        with self.assertRaises(ValueError):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)

    def test_shell_form_healthcheck_is_not_split_into_single_characters(self):
        template = self.komodo.stacks[TEMPLATE_ID]["config"]
        template["file_contents"] = TEMPLATE.replace("test: [CMD, test]", "test: echo ready")
        self.run_glances(apply=True)
        source = self.komodo.stacks[AGENT_STACK]["config"]["file_contents"]
        agent = yaml.safe_load(source)["services"][glances.AGENT]
        self.assertEqual(agent["healthcheck"]["test"], "echo ready")

    def test_pending_hub_deploy_is_retried_and_binding_in_use_is_preserved(self):
        self.live.side_effect = [ValueError("gateway not ready"), None, None]
        with self.assertRaisesRegex(ValueError, "gateway not ready"):
            self.run_glances(apply=True)
        self.assertTrue(glances.read_registration(self.database, self.device["id"])["pending"])
        self.komodo.calls.clear()
        self.run_glances(apply=True)
        self.assertEqual(self.komodo.writes, [
            ("DeployStack", {"stack": HUB_ID, "services": ["glances", "glances-gateway"]}),
        ])
        self.komodo.stacks[HUB_ID]["config"]["file_contents"] = (
            self.komodo.stacks[HUB_ID]["config"]["file_contents"].replace("image: wud", "image: wud\n    environment:\n      WUD_HOST: ${PI_LAB_IP}")
        )
        self.run_glances(remove=True, apply=True)
        self.assertIn("PI_LAB_IP=[[PI_LAB_IP]]", self.komodo.stacks[HUB_ID]["config"]["environment"])

    def test_conflicting_gateway_blocks_without_writing(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = glances.hub_source(hub, "pi-lab")[0].replace(
            "proxy_pass http://${PI_LAB_IP}", "proxy_pass http://${OTHER_IP}",
        )
        with self.assertRaisesRegex(ValueError, "gateway route differs"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)

    def test_retirement_rechecks_server_ownership_before_deleting_a_stopped_agent_stack(self):
        self.run_glances(apply=True)
        request = self.komodo._request
        original = copy.deepcopy(self.komodo.stacks[AGENT_STACK])

        def concurrent_move(route, action, params):
            result = request(route, action, params)
            if action == "DestroyStack":
                self.komodo.stacks[AGENT_STACK].update(changes)
            return result

        for changes in (
            {"config": {**original["config"], "server_id": HUB_SERVER}},
            {"_id": {"$oid": "3" * 24}},
            {"template": True},
            {"name": "other-monitoring"},
            {"config": {**original["config"], "project_name": "operator"}},
            {"config": {**original["config"], "environment": "UPDATED=operator"}},
        ):
            self.komodo.stacks[AGENT_STACK] = copy.deepcopy(original)
            self.komodo.calls.clear()
            fields = [k for k, v in changes.get("config", {}).items() if original["config"].get(k) != v]
            with (self.subTest(fields=fields or list(changes)),
                  patch.object(self.komodo, "_request", side_effect=concurrent_move),
                  self.assertRaisesRegex(ValueError, "changed|different")):
                self.run_glances(apply=True, remove=True)
            self.assertIn(AGENT_STACK, self.komodo.stacks)
            self.assertNotIn("DeleteStack", [action for action, _ in self.komodo.writes])
            self.assertIsNotNone(glances.read_registration(self.database, self.device["id"]))

    def test_disconnect_keeps_reused_hub_and_agent_config_referenced_by_another_service(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        hub["file_contents"] = glances.hub_source(hub, "pi-lab")[0]
        hub["environment"] = "PI_LAB_IP=[[PI_LAB_IP]]\n"
        previous = copy.deepcopy(hub)
        self.komodo.stacks[AGENT_STACK] = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, BINDINGS)
        self.run_glances(apply=True)
        config = self.komodo.stacks[AGENT_STACK]["config"]
        config["file_contents"] = config["file_contents"].replace(
            "image: prometheus",
            "image: prometheus\n    configs: [glances-agent]\n    environment:\n      PORT: ${GLANCES_PORT}",
        )
        self.komodo.calls.clear()
        self.assertEqual(self.run_glances(apply=True, remove=True)["status"], "removed")
        model = yaml.safe_load(config["file_contents"])
        self.assertEqual(set(model["services"]), {"node-exporter"})
        self.assertIn("glances-agent", model["configs"])
        self.assertIn("GLANCES_PORT=[[GLANCES_PORT]]", config["environment"])
        self.assertEqual(hub, previous)
        self.assertEqual([action for action, _ in self.komodo.writes], ["DestroyStack", "UpdateStack"])

    def test_removal_interrupted_after_hub_write_retains_agent_until_gateway_confirms_detachment(self):
        self.run_glances(apply=True)
        self.komodo.calls.clear()
        self.live.side_effect = [ValueError("old route still active"), None]
        with self.assertRaisesRegex(ValueError, "old route"):
            self.run_glances(apply=True, remove=True)
        self.assertEqual([action for action, _ in self.komodo.writes], ["UpdateStack", "DeployStack"])
        self.assertTrue(glances.read_registration(self.database, self.device["id"])["pending"])
        self.komodo.calls.clear()
        self.run_glances(apply=True, remove=True)
        self.assertEqual([action for action, _ in self.komodo.writes], ["DeployStack", "DestroyStack", "DeleteStack"])
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_relinquished_agent_or_replaced_stack_cannot_be_removed(self):
        self.run_glances(apply=True)
        self.komodo.calls.clear()
        target = self.komodo.stacks[AGENT_STACK]
        target["config"]["file_contents"] = target["config"]["file_contents"].replace(self.device["id"], "operator")
        with self.assertRaisesRegex(ValueError, "no longer owned"):
            self.run_glances(apply=True, remove=True)
        target["_id"]["$oid"] = "3" * 24
        self.komodo.stacks["3" * 24] = self.komodo.stacks.pop(AGENT_STACK)
        with self.assertRaisesRegex(ValueError, "replaced"):
            self.run_glances(apply=True, remove=True)
        self.assertFalse(self.komodo.writes)

    def test_target_server_ambiguity_foreign_binding_and_existing_config_block_shared_stack_edits(self):
        target = stack(AGENT_STACK, "pi-lab-monitoring", TARGET_SERVER, SHARED, BINDINGS)
        foreign_config = SHARED + "configs:\n  glances-agent:\n    content: operator\n"
        cases = (
            ({"server_id": HUB_SERVER}, "different Komodo server"),
            ({"pre_deploy": {"command": "custom"}}, "deployment hooks"),
            ({"environment": BINDINGS.replace("PI_LAB_IP", "OTHER_IP")}, "Bind HOST_IP"),
            ({"file_contents": foreign_config}, "different Glances config"),
        )
        for changes, reason in cases:
            self.komodo.stacks[AGENT_STACK] = copy.deepcopy(target)
            self.komodo.stacks[AGENT_STACK]["config"].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                self.run_glances(apply=True)
        self.komodo.stacks["3" * 24] = target
        with self.assertRaisesRegex(ValueError, "More than one"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_hub_refuses_to_change_occupied_slots_or_overwrite_an_inconsistent_server_list(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        existing, slot, _ = glances.hub_source(hub, "pi-lab")
        for contents, reason in (
            (existing.replace("server_2_name = ${PI_LAB_IP}", "server_2_name = ${OTHER_IP}"), "conflicting"),
            (existing.replace("server_2_protocol = rest", "server_2_protocol = snmp"), "differs"),
            (existing.replace("location /hosts/pi-lab/", "location /hosts/other/"), "conflict"),
            (HUB.replace("[serverlist]", "[other]"), "missing"),
        ):
            hub["file_contents"] = contents
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.run_glances(apply=True)
        with self.assertRaisesRegex(ValueError, "conflict"):
            glances.hub_source({"file_contents": HUB}, "pi-lab", slot - 1)
        self.assertFalse(self.komodo.writes)

    def test_a_full_server_list_never_allocates_a_colliding_slot_or_creates_an_agent(self):
        hub = self.komodo.stacks[HUB_ID]["config"]
        slots = "\n".join(f"      server_{number}_alias = peer-{number}" for number in range(2, 256))
        hub["file_contents"] = HUB.replace("[serverlist]", "[serverlist]\n" + slots)
        with self.assertRaisesRegex(ValueError, "server list is full"):
            self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_alias_propagation_waits_before_writes_and_preview_never_waits(self):
        request = self.komodo._request
        replies = iter([[], [], ["PI_LAB_HOSTNAME", "PI_LAB_IP", "GLANCES_PORT", "DOCKER_API_PORT", "TZ"]])

        def pending(route, action, params):
            if action == "ListSecrets":
                self.assertFalse(self.komodo.writes)
                return next(replies)
            return request(route, action, params)

        with patch.object(self.komodo, "_request", side_effect=pending), patch.object(glances, "sleep") as pause:
            with self.assertRaisesRegex(ValueError, "GLANCES_PORT"):
                self.run_glances()
            pause.assert_not_called()
            self.assertEqual(self.run_glances(apply=True)["status"], "enrolled")
            pause.assert_called_once()

    def test_incomplete_or_unsafe_agent_templates_cannot_replace_the_host_configuration(self):
        template = self.komodo.stacks[TEMPLATE_ID]["config"]
        for content in ("services: {}", TEMPLATE.replace("network_mode: host", "network_mode: bridge"),
                        TEMPLATE.replace("test: [CMD, test]", "test: null")):
            template["file_contents"] = content
            with self.subTest(template=content), self.assertRaisesRegex(ValueError, "template"):
                self.run_glances(apply=True)
        self.assertFalse(self.komodo.writes)
        self.assertIsNone(glances.read_registration(self.database, self.device["id"]))

    def test_bad_vault_port_or_address_never_triggers_a_deployment(self):
        from onboardrr.http_json import HttpStatusError

        with (patch.object(glances, "configured_openbao", return_value=None),
              self.assertRaisesRegex(ValueError, "Configure OpenBao")):
            self.run_glances(apply=True)
        with patch.object(glances, "configured_openbao") as vault:
            vault.return_value.read.side_effect = [
                HttpStatusError("OpenBao", "read", 403), HttpStatusError("OpenBao", "read", 503), ("65536",),
            ]
            with self.assertRaisesRegex(ValueError, "services/glances/PORT"):
                self.run_glances(apply=True)
            with self.assertRaises(HttpStatusError):
                self.run_glances(apply=True)
            with self.assertRaisesRegex(ValueError, "valid Glances port"):
                self.run_glances(apply=True)
        with self.assertRaisesRegex(ValueError, "address differs"):
            self.run_glances(apply=True, ipv4="192.168.1.19")
        self.assertFalse(self.komodo.writes)


class AgentProjectTest(unittest.TestCase):
    row = "glances-agent|running|baseline|glances-agent|/home/user/.docker/compose/compose.baseline.yml"

    def setUp(self):
        self.device = {"host": "lab.local", "ssh_port": 2222, "ssh_user": "operator"}
        self.hosts = Path(self.enterContext(tempfile.TemporaryDirectory())) / "known_hosts"
        self.hosts.touch()
        self.run_ssh = self.enterContext(patch.object(glances.subprocess, "run"))

    def probe(self, stdout, key=None):
        self.run_ssh.return_value.stdout = stdout
        return glances.agent_project(self.device, "192.168.1.20", self.hosts, key)

    def test_scoped_ssh_probe_distinguishes_local_legacy_and_missing_agents(self):
        self.assertEqual(self.probe("baseline\n" + self.row, Path("lab.pub")), (True, "baseline"))
        args = self.run_ssh.call_args.args[0]
        self.assertIn("HostKeyAlias=[lab.local]:2222", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("BatchMode=yes", args)
        self.assertIn("lab.pub", args)
        self.assertIn("192.168.1.20", args)
        self.assertIn("docker --host unix:///var/run/docker.sock ps --all", args[-1])
        self.assertEqual(self.probe("other\n"), (False, None))
        self.assertEqual(self.probe("other\nnewt|running|baseline|newt|file"), (True, None))
        self.assertEqual(self.probe("other\nglances-agent|running|monitoring|glances-agent|compose.yaml"),
                         (False, "monitoring"))

    def test_ambiguous_stopped_or_unverifiable_local_agent_fails_closed(self):
        for value in ("", "noise", "baseline\nmalformed", "other\n" + self.row, "baseline\n" + self.row + ".bak",
                      "baseline\n" + self.row.replace("running", "exited"), "baseline\n" + self.row.replace("baseline|", "|"),
                      "baseline\n" + self.row.replace("glances-agent|", "foreign|", 1),
                      "baseline\n" + self.row + "\n" + self.row):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "SSH access"):
                self.probe(value)
        self.run_ssh.side_effect = subprocess.CalledProcessError(1, ["ssh"])
        with self.assertRaisesRegex(ValueError, "SSH access"):
            self.probe("other\n")


class GlancesSourceTest(unittest.TestCase):
    def test_removing_an_already_missing_config_preserves_the_source(self):
        for source in (SHARED, "configs:\n  peer:\n    content: keep\n" + SHARED):
            with self.subTest(source=source):
                self.assertEqual(glances.patch_entries(source, "configs", {glances.AGENT: None}), source)

    def test_shared_stack_without_a_final_newline_keeps_the_last_peer_service(self):
        source = "services:\n  exporter:\n    image: exporter:1.0"
        desired = glances.patch_entries(source, "services", {glances.AGENT: {"image": "glances:4"}})
        self.assertTrue(desired.startswith(source + "\n"))
        self.assertEqual(yaml.safe_load(desired)["services"], {
            "exporter": {"image": "exporter:1.0"}, glances.AGENT: {"image": "glances:4"},
        })

    def test_compose_edits_fail_closed_for_ambiguous_mappings(self):
        for source, reason in (
            ("services: {peer: {image: peer}}", "block mapping"),
            ("services:\n  glances-agent: {}\n  glances-agent: {}", "more than one"),
            ("services:\n  alpha: {}\nservices:\n  beta: {}", "safely edit"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                glances.patch_entries(source, "services", {glances.AGENT: {"image": "glances:4"}})


class GlancesReadinessTest(unittest.TestCase):
    def test_removal_requires_a_valid_server_list_and_an_actual_404(self):
        for listing, status in ((b"{}", 404), (b"[]", 200), (b'[{"ip":"192.168.1.20"}]', 404)):
            with (
                self.subTest(listing=listing, status=status),
                patch.object(glances.http.client, "HTTPConnection") as connect,
                patch.object(glances, "monotonic", side_effect=[0, 1, 61]),
                patch.object(glances, "sleep"),
            ):
                first, second = Mock(status=200), Mock(status=status)
                first.read.return_value = listing
                second.read.return_value = b"null"
                connect.return_value.getresponse.side_effect = [first, second]
                with self.assertRaisesRegex(ValueError, "hub has not applied"):
                    glances.await_hub("hub", 61208, "pi")

    def test_gateway_must_match_the_enrolled_address_then_disappear_with_the_server_entry(self):
        old = {"alias": "pi", "ip": "192.168.1.30", "status": "ONLINE"}
        address = "192.168.1.20"
        current = {**old, "ip": address}
        responses = [
            OSError("restarting"), [old], {"version": "4"}, [current], {"version": "4"},
            [], {"version": "4"}, [], None,
        ]
        with patch.object(glances, "health_json", side_effect=responses), patch.object(glances, "sleep") as pause:
            glances.await_hub("hub", 61208, "pi", address)
            self.assertEqual(pause.call_count, 2)
            glances.await_hub("hub", 61208, "pi")
            self.assertEqual(pause.call_count, 3)

    def test_partial_agent_and_hub_readiness_expire_without_unbounded_retry(self):
        with (
            patch.object(glances, "health_json", side_effect=[OSError(), {}, [], None]),
            patch.object(glances, "monotonic", side_effect=[0, 1, 61, 0, 1, 61]),
            patch.object(glances, "sleep"),
        ):
            with self.assertRaisesRegex(ValueError, "agent is unreachable"):
                glances.await_agent("agent", 61208)
            with self.assertRaisesRegex(ValueError, "hub has not applied"):
                glances.await_hub("hub", 61208, "pi", "192.168.1.20")

    def test_health_requests_are_bounded_and_only_accept_missing_routes_during_removal(self):
        with patch.object(glances.http.client, "HTTPConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 404
            self.assertIsNone(glances.health_json("hub", 61208, "/route", missing=True))
            with self.assertRaisesRegex(ValueError, "not ready"):
                glances.health_json("hub", 61208, "/status")
            response.status = 200
            response.read.side_effect = [b"x" * 262145, b'{"version":"4"}']
            with self.assertRaisesRegex(ValueError, "size"):
                glances.health_json("hub", 61208, "/status")
            self.assertTrue(glances.agent_ready("hub", 61208))
            response.read.assert_called_with(262145)
            self.assertEqual(connection.close.call_count, 4)
