"""Verify that partial reports never complete a NAS run."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr.inventory import NAS_PROFILE, Inventory
from onboardrr.runs import NAS_STEPS, Ownership, Resource, ResourceKind, RunStore
from onboardrr.stacks import BASELINE
from onboardrr.verification import verify_run


class FinalVerificationTest(unittest.TestCase):
    def setUp(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "inventory.sqlite3"
        self.device = Inventory(database).add("nas", "nas.local", "operator", 22, NAS_PROFILE)
        self.runs = RunStore(database)
        self.run_id = self.runs.open("nas")["id"]
        server = "1" * 24
        self.stacks = [{"id": str(i) * 24, "name": f"nas-{kind}", "info": {"server_id": server, "state": "running"}}
                       for i, kind in enumerate(BASELINE, 2)]
        resources = {
            "komodo-registration": [(ResourceKind.KOMODO_SERVER, server)],
            "komodo-stacks": [(ResourceKind.KOMODO_STACK, stack["id"]) for stack in self.stacks],
            "pangolin": [(ResourceKind.PANGOLIN_SITE, "9")],
        }
        for step in NAS_STEPS[:NAS_STEPS.index("verify")]:
            for kind, identifier in resources.get(step, ()):
                self.runs.record_resource(self.run_id, step, Resource(kind, identifier, Ownership.CREATED))
            self.runs.complete_step(self.run_id, step)
        self.komodo, self.pangolin, self.monitoring = Mock(), Mock(), Mock(return_value={"checks": {"wud": True}})
        self.pangolin.site.return_value = {"siteId": 9, "niceId": "nas", "type": "newt", "online": True}
        projects = {row["id"]: row["name"].removeprefix("nas-") for row in self.stacks}

        def request(route, action, params):
            self.assertEqual(route, "/read")
            if action == "ListServers":
                return [{"id": server, "name": "nas", "info": {"state": "Ok"}}]
            if action == "ListStacks":
                return self.stacks
            self.assertEqual(action, "GetStack")
            return {"config": {"project_name": projects[params["stack"]]}}

        self.komodo._request.side_effect = request
        self.host = {"docker": "27.1.0", "compose": "2.3.4", "mounts": {}, "projects": dict.fromkeys(BASELINE, True),
                     "nas_storage": True, "nas_shares": True}
        self.enterContext(patch("onboardrr.verification.host_snapshot", return_value=self.host))

    def verify(self):
        return verify_run(self.device, self.runs, self.komodo, self.pangolin, known_hosts=None, public_key_path=None,
                          apply=True, monitoring=self.monitoring)

    def test_verification_requires_explicit_monitoring_results_and_keeps_the_checkpoint_for_retry(self):
        for checks in ({}, {"wud": "false"}, None):
            with self.subTest(checks=checks):
                self.monitoring.return_value = {"checks": checks}
                report = self.verify()
                self.assertFalse(report["checks"]["monitoring"])
                self.assertEqual(self.runs.latest("nas")["next_step"], "verify")
        self.monitoring.return_value = {"checks": {"wud": True}}
        report = self.verify()
        self.assertEqual(report["status"], "ready")
        self.assertNotIn("openbao-agent", report["checks"])
        self.assertEqual(self.runs.latest("nas")["status"], "completed")

    def test_unverified_storage_or_missing_stack_state_prevents_monitoring(self):
        self.host["periphery_local"] = "false"
        self.assertFalse(self.verify()["checks"]["periphery-storage"])
        self.host["periphery_local"] = True
        for info in ({**self.stacks[0]["info"], "state": None}, None):
            with self.subTest(info=info):
                self.stacks[0]["info"] = info
                report = self.verify()
                self.assertEqual(report["status"], "incomplete")
                self.assertFalse(report["checks"][f"stack:{BASELINE[0]}"])
        self.monitoring.assert_not_called()
        self.assertEqual(self.runs.latest("nas")["next_step"], "verify")
