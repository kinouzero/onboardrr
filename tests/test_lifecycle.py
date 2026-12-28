import json
import sys
import unittest
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr.glances import save_registration
from onboardrr.goku_retirement import (
    DATA_ROOT,
    mount_points,
    purge_goku,
    retire_goku_files,
)
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.monitoring import save_monitoring_registration
from onboardrr.periphery import COMPOSE
from onboardrr.retirement import (
    retire_baseline,
    retire_komodo_registration,
    retire_komodo_server,
    retirement_plan,
)
from onboardrr.runs import NAS_STEPS, Ownership, Resource, ResourceKind, RunStore
from onboardrr.verification import verify_run


class MountTableTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS mount table")
    @patch("subprocess.check_output", side_effect=AssertionError("Do not spawn mount"))
    def test_reads_the_cached_mount_table_without_spawning_mount(self, command):
        self.assertIn(Path("/"), mount_points())
        command.assert_not_called()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "inventory.sqlite3"
        self.device = Inventory(self.database).add("lab", "lab.local", "operator", 22, PROFILE)
        self.runs = RunStore(self.database)
        self.run_id = self.runs.open("lab")["id"]
        self.server = "1" * 24
        self.stacks = {"docker": "2" * 24, "monitoring": "3" * 24, "network": "4" * 24}
        self.cifs = "/home/operator/.docker/compose"
        self.nfs = str(directory / "lab")
        data = Path(self.nfs)
        data.mkdir()
        self.data_file = data / "persisted.txt"
        self.data_file.write_text("disposable data")

        self.runs.complete_step(self.run_id, "ssh")
        self.record("komodo-registration", ResourceKind.KOMODO_SERVER, self.server)
        self.runs.complete_step(self.run_id, "komodo-registration")
        self.record("goku-files", ResourceKind.GOKU_DIRECTORY, f"{DATA_ROOT}/lab")
        self.runs.complete_step(self.run_id, "goku-files")
        for mount in (self.cifs, self.nfs):
            self.record("linux", ResourceKind.MOUNT, mount)
        for step in ("linux", "periphery"):
            self.runs.complete_step(self.run_id, step)
        for kind, identifier in self.stacks.items():
            owner = Ownership.REUSED if kind == "monitoring" else Ownership.CREATED
            self.record("komodo-stacks", ResourceKind.KOMODO_STACK, identifier, owner)
        self.runs.complete_step(self.run_id, "komodo-stacks")
        self.record("pangolin", ResourceKind.PANGOLIN_SITE, "9")
        self.runs.complete_step(self.run_id, "pangolin")

    def record(self, step, kind, reference, ownership=Ownership.CREATED):
        self.runs.record_resource(self.run_id, step, Resource(kind, reference, ownership))

    def server_list(self, state="Ok"):
        return [{"id": self.server, "name": "lab", "info": {"state": state}}]

    def stack_list(self, state="running"):
        return [{"id": identifier, "name": f"lab-{kind}", "info": {"server_id": self.server, "state": state}}
                for kind, identifier in self.stacks.items()]

    def test_transferred_komodo_stacks_are_never_destroyed_during_host_retirement(self):
        komodo = Mock()
        self.runs.retire_komodo_stacks(self.device["id"], self.stacks.values())
        report = retire_baseline(self.database, self.device, komodo)
        kinds = {item["kind"] for item in report["actions"]}
        self.assertNotIn(ResourceKind.KOMODO_STACK, kinds)
        self.assertIn(ResourceKind.KOMODO_SERVER, kinds)
        self.assertIn(ResourceKind.PANGOLIN_SITE, kinds)
        komodo._request.assert_not_called()
        self.assertEqual(self.runs.latest("lab")["next_step"], "verify")

    def test_local_nas_baseline_requires_its_agent_storage_and_every_monitoring_service(self):
        nas = Inventory(self.database).add("nas", "nas.local", "operator", 22, NAS_PROFILE)
        run_id = self.runs.open("nas")["id"]
        for step in NAS_STEPS:
            if step == "verify":
                break
            if step == "komodo-registration":
                self.runs.record_resource(run_id, step, Resource(ResourceKind.KOMODO_SERVER, self.server, Ownership.REUSED))
            if step == "pangolin":
                self.runs.record_resource(run_id, step, Resource(ResourceKind.PANGOLIN_SITE, "9", Ownership.CREATED))
            self.runs.complete_step(run_id, step)
        for component in ("docker-proxy", "monitoring-agents", "newt", "openbao-agent"):
            self.runs.complete_component(run_id, component)

        komodo, pangolin = Mock(), Mock()
        komodo._request.return_value = [{"id": self.server, "name": "nas", "info": {"state": "Ok"}}]
        pangolin.site.return_value = {"siteId": 9, "niceId": "nas", "type": "newt", "online": True}
        baseline = dict.fromkeys(("docker-api", "newt", "node-exporter", "beszel-agent"), True)
        host = {"docker": "27.1.0", "compose": "2.3.4", "mounts": {}, "periphery_local": False,
                "projects": {"baseline": True}, "baseline": baseline}
        options = {"known_hosts": "known", "public_key_path": "lab.pub", "apply": True}
        with (patch("onboardrr.ssh.load_public_key"), patch("onboardrr.ssh.agent_identity"),
              patch("onboardrr.ssh.connect"), patch("onboardrr.ssh.script") as remote):
            remote.return_value = json.dumps(host)
            failed = verify_run(nas, self.runs, komodo, pangolin, **options)
            self.assertEqual(self.runs.show(run_id)["next_step"], "verify")
            self.assertEqual({name for name, ok in failed["checks"].items() if not ok},
                             {"openbao-agent", "periphery-storage", "containers:monitoring"})
            self.assertTrue(remote.call_args.kwargs["entware"])
            self.assertEqual(json.loads(remote.call_args.args[2])["projects"], ["baseline", "secrets"])

            baseline.update({"beszel-proxy": True, "openbao-agent-compose": True})
            remote.return_value = json.dumps({**host, "periphery_local": True})
            with patch.dict("os.environ", {"ONBOARDRR_MONITORING_HOST": "hub.local"}):
                missing = verify_run(nas, self.runs, komodo, pangolin, **options)
                self.assertEqual({name for name, ok in missing["checks"].items() if not ok},
                                 {"containers:monitoring"})
            with patch.dict("os.environ", {"ONBOARDRR_MONITORING_HOST": "nas.local"}):
                preview = verify_run(nas, self.runs, komodo, pangolin, **{**options, "apply": False})
                self.assertEqual(preview["status"], "ready")
            baseline["glances-agent"] = True
            remote.return_value = json.dumps({**host, "periphery_local": True})
            self.assertEqual(verify_run(nas, self.runs, komodo, pangolin, **options)["status"], "ready")
            self.assertEqual(self.runs.show(run_id)["status"], "completed")
        self.assertEqual({call.args[1] for call in komodo._request.call_args_list}, {"ListServers"})

    @patch("onboardrr.verification.host_snapshot")
    def test_verification_keeps_failed_checkpoint_and_resumes_after_ssh_recovers(self, host):
        komodo, pangolin = Mock(), Mock()
        core = [self.server_list(), self.stack_list()] + [
            {"config": {"project_name": kind}} for kind in self.stacks
        ]
        komodo._request.side_effect = core * 2
        pangolin.site.return_value = {"siteId": 9, "niceId": "lab", "type": "newt", "online": True}
        host.side_effect = [
            ValueError("fixture-credential"),
            {"docker": "26.1.5", "compose": "2.26.1", "mounts": {self.cifs: "cifs", self.nfs: "nfs4"},
             "projects": dict.fromkeys(self.stacks, True)},
        ]
        options = {"known_hosts": None, "public_key_path": None, "apply": True}
        failed = verify_run(self.device, self.runs, komodo, pangolin, **options)
        self.assertEqual(failed["status"], "incomplete")
        self.assertNotIn("fixture-credential", str(failed))
        self.assertEqual(self.runs.show(self.run_id)["status"], "failed")
        recovered = verify_run(self.device, self.runs, komodo, pangolin, **options)
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(self.runs.show(self.run_id)["status"], "completed")

    @patch("onboardrr.verification.host_snapshot")
    def test_final_apply_enrolls_monitoring_before_completing_the_run(self, host):
        komodo, pangolin = Mock(), Mock()
        core = [self.server_list(), self.stack_list()] + [
            {"config": {"project_name": kind}} for kind in self.stacks
        ]
        komodo._request.side_effect = core * 2
        pangolin.site.return_value = {"siteId": 9, "niceId": "lab", "type": "newt", "online": True}
        host.return_value = {
            "docker": "26.1.5", "compose": "2.26.1", "mounts": {self.cifs: "cifs", self.nfs: "nfs4"},
            "projects": dict.fromkeys(self.stacks, True),
        }
        monitoring = Mock(side_effect=[ValueError("temporary enrollment error"), {"checks": {"beszel": True}}])
        options = {"known_hosts": None, "public_key_path": None, "apply": True, "monitoring": monitoring}
        failed = verify_run(self.device, self.runs, komodo, pangolin, **options)
        self.assertFalse(failed["checks"]["monitoring"])
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "verify")
        recovered = verify_run(self.device, self.runs, komodo, pangolin, **options)
        self.assertEqual(recovered["status"], "ready")
        monitoring.assert_called_with(self.device, apply=True)
        self.assertEqual(self.runs.show(self.run_id)["status"], "completed")

    @patch("onboardrr.verification.host_snapshot")
    def test_verifies_reused_https_agent_with_existing_storage_and_site(self, host):
        device = Inventory(self.database).add("old", "old.local", "operator", 22, PROFILE)
        run_id = self.runs.open("old")["id"]
        self.runs.complete_step(run_id, "ssh")
        self.runs.record_resource(run_id, "komodo-registration", Resource(
            ResourceKind.KOMODO_SERVER, self.server, Ownership.REUSED,
        ))
        for step in ("komodo-registration", "goku-files", "linux", "periphery"):
            self.runs.complete_step(run_id, step)
        for stack in self.stacks.values():
            self.runs.record_resource(run_id, "komodo-stacks", Resource(ResourceKind.KOMODO_STACK, stack, Ownership.REUSED))
        self.runs.complete_step(run_id, "komodo-stacks")
        self.runs.record_resource(run_id, "pangolin", Resource(ResourceKind.PANGOLIN_SITE, "9", Ownership.REUSED))
        self.runs.complete_step(run_id, "pangolin")
        komodo, pangolin = Mock(), Mock()
        komodo._request.side_effect = [
            [{"id": self.server, "name": "old", "info": {"state": "Ok", "address": "https://192.0.2.1:8120"}}],
            [{**entry, "name": entry["name"].replace("lab-", "old-")} for entry in self.stack_list()],
            *({"config": {"project_name": kind}} for kind in self.stacks),
        ]
        pangolin.site.return_value = None
        pangolin.site_by_id.return_value = {
            "siteId": 9, "name": "old", "niceId": "generated-site-name", "type": "newt", "online": True,
        }
        host.return_value = {"docker": "26.1.5", "compose": "2.26.1", "mounts": {},
                             "projects": dict.fromkeys(self.stacks, True)}
        output = verify_run(device, self.runs, komodo, pangolin, known_hosts=None, public_key_path=None, apply=True)
        self.assertEqual(output["status"], "ready")
        self.assertEqual(self.runs.show(run_id)["status"], "completed")

    def test_retirement_resumes_and_preserves_reused_stacks_and_disposable_data(self):
        komodo = Mock()
        entries = {entry["id"]: entry for entry in self.stack_list()}
        online = False
        operations = []

        def request(route, action, params):
            if action == "ListServers":
                return self.server_list("Ok" if online else "NotOk")
            if action == "ListStacks":
                return list(entries.values())
            if action == "GetStack":
                return {"config": {"project_name": entries[params["stack"]]["name"]}}
            operations.append((route, action, params))
            if action == "DestroyStack":
                entries[params["stack"]]["info"]["state"] = "down"
                return {"_id": {"$oid": "5" * 24}, "status": "Complete", "success": True}
            if action == "DeleteStack":
                identifier = params["id"]
                del entries[identifier]
                return {"_id": {"$oid": identifier}}
            self.fail(f"Unexpected operation: {action}")

        komodo._request.side_effect = request
        offline = retire_baseline(self.database, self.device, komodo)
        self.assertEqual({item.get("reason") for item in offline["actions"] if "reason" in item},
                         {"periphery-unavailable"})
        self.assertEqual(operations, [])
        online = True
        retire_baseline(self.database, self.device, komodo, stack_kind="network")
        self.assertEqual(set(entries), {self.stacks["docker"], self.stacks["monitoring"]})
        removed = [params["id"] for _, action, params in operations if action == "DeleteStack"]
        self.assertEqual(removed, [self.stacks["network"]])
        retire_baseline(self.database, self.device, komodo)
        self.assertEqual(set(entries), {self.stacks["monitoring"]})
        previous = operations.copy()
        retire_baseline(self.database, self.device, komodo)
        self.assertEqual(operations, previous)
        for _, action, params in operations:
            if action == "DestroyStack":
                self.assertEqual(set(params), {"stack", "remove_orphans"})
                self.assertFalse(params["remove_orphans"])
        self.assertEqual(self.data_file.read_text(), "disposable data")
        preview = retirement_plan(self.database, self.device["name"], purge=True)
        self.assertEqual(next(item["action"] for item in preview["actions"] if item["kind"] == "goku-directory"),
                         "remove")
        self.assertTrue(self.data_file.is_file())

    def test_retirement_leaves_shared_compose_projects_pending(self):
        komodo = Mock()
        komodo._request.side_effect = [
            self.server_list(), self.stack_list(),
            {"config": {"project_name": "shared"}},
            {"config": {"project_name": "shared"}},
            {"config": {"project_name": "shared"}},
        ]
        result = retire_baseline(self.database, self.device, komodo)
        self.assertEqual(sum(item.get("reason") == "compose-project-shared" for item in result["actions"]), 2)
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_unregister_keeps_server_used_by_a_builder(self):
        komodo = Mock()
        komodo._request.side_effect = [
            self.server_list("NotOk"), [], [], [], [{"id": "builder"}],
            {"config": {"type": "Server", "params": {"server_ids": [self.server]}}},
        ]
        actions = retirement_plan(self.database, "lab")["actions"]
        retire_komodo_server(self.device, komodo, actions)
        server = next(item for item in actions if item["kind"] == ResourceKind.KOMODO_SERVER)
        self.assertEqual(server["reason"], "komodo-server-has-dependencies")
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_retirement_does_not_detach_shared_routes_or_unregister_a_server_with_onboarding_keys(self):
        self.record("verify", ResourceKind.PACKAGE, "docker-ce")
        site = Mock(organization="org")
        site.retire_site.return_value = "removed"
        komodo = Mock()
        komodo._request.side_effect = [
            self.server_list("Disabled"), [], [], [],
            [{"id": "cloud"}, {"id": "another-host"}],
            {"config": {"type": "Aws"}},
            {"config": {"type": "Server", "params": {"server_id": "other"}}},
            [{"onboarded": [self.server]}],
        ]
        result = retire_baseline(self.database, self.device, komodo, pangolin=site, remove_stacks=False,
                                 unregister_server=True)
        actions = {item["kind"]: item for item in result["actions"]}
        self.assertEqual(actions["package"]["action"], "review-package-use")
        self.assertEqual(actions["package"]["status"], "pending")
        self.assertEqual(actions["komodo-server"]["reason"], "komodo-server-has-dependencies")
        self.assertEqual(actions["pangolin-site"]["status"], "removed")
        site.retire_site.assert_called_once_with("lab", "9", detach_private_routes=False, owned_routes=None)
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_unregister_rejects_repurposed_servers_before_checking_or_deleting_secrets(self):
        server, = self.server_list("Disabled")
        for change in ({"template": True}, {"name": "other"}):
            komodo, bao = Mock(), Mock()
            komodo._request.return_value = [{**server, **change}]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "no longer matches"):
                retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
            komodo._request.assert_called_once_with("/read", "ListServers", {"limit": 0})
            bao.secret_metadata.assert_not_called()
            bao.delete_secret.assert_not_called()
            self.assertEqual(self.runs.show(self.run_id)["next_step"], "verify")

    def test_unregister_removes_recorded_offline_server_only_once(self):
        komodo = Mock()
        komodo._request.side_effect = [
            self.server_list("NotOk"), [], [], [], [], [],
            {"_id": {"$oid": self.server}}, [],
        ]
        actions = retirement_plan(self.database, "lab")["actions"]
        retire_komodo_server(self.device, komodo, actions)
        server = next(item for item in actions if item["kind"] == ResourceKind.KOMODO_SERVER)
        self.assertEqual(server["status"], "removed")
        retire_komodo_server(self.device, komodo, actions)
        self.assertEqual(server["status"], "absent")
        writes = [call.args for call in komodo._request.call_args_list if call.args[0] == "/write"]
        self.assertEqual(writes, [("/write", "DeleteServer", {"id": self.server})])

    def test_unregister_retains_passkey_and_reopens_checkpoint_then_allows_passkey_removal(self):
        komodo, bao = Mock(), Mock()
        attached = self.server_list("Disabled")

        def request(route, action, params):
            if action == "ListServers":
                return list(attached)
            if action == "DeleteServer":
                attached.clear()
                return {"_id": {"$oid": self.server}}
            return []

        komodo._request.side_effect = request
        preview = retire_komodo_registration(self.database, self.device, komodo, bao=bao)
        self.assertEqual(preview["passkey"], "pending")
        self.assertTrue(attached)
        applied = retire_komodo_registration(self.database, self.device, komodo, apply=True)
        self.assertEqual(applied["passkey"], "preserved")
        run = self.runs.show(self.run_id)
        self.assertEqual(run["next_step"], "komodo-registration")
        self.assertNotIn(self.server, [resource["reference"] for resource in run["resources"]])
        self.assertFalse(attached)
        bao.delete_secret.assert_not_called()
        missing = HttpStatusError("OpenBao", "KV metadata read", 404)
        bao.secret_metadata.side_effect = [{}, missing, missing]
        complete = retire_komodo_registration(self.database, self.device, komodo, bao=bao, apply=True)
        self.assertEqual(complete["passkey"], "removed")
        self.assertEqual(retire_komodo_registration(self.database, self.device, komodo, bao=bao, apply=True)["passkey"], "absent")
        bao.delete_secret.assert_called_once_with("deployments/periphery/lab")

    def test_combined_unregister_removes_the_server_before_deleting_the_passkey(self):
        komodo, bao = Mock(), Mock()
        servers = self.server_list("Disabled")

        def request(route, action, params):
            if action == "ListServers":
                return list(servers)
            if action == "DeleteServer":
                servers.clear()
                return {"_id": {"$oid": self.server}}
            return []

        def delete_secret(path):
            self.assertFalse(servers)
            self.assertEqual(path, "deployments/periphery/lab")

        komodo._request.side_effect = request
        bao.delete_secret.side_effect = delete_secret
        bao.secret_metadata.side_effect = [{}, HttpStatusError("OpenBao", "KV metadata read", 404)]
        outcome = retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
        self.assertEqual(outcome["actions"][0]["status"], "removed")
        self.assertEqual(outcome["passkey"], "removed")
        bao.delete_secret.assert_called_once()

    def test_unregister_blocks_passkey_removal_on_connected_komodo_server(self):
        komodo, bao = Mock(), Mock()
        komodo._request.return_value = self.server_list("Ok")
        result = retire_komodo_registration(self.database, self.device, komodo, bao=bao, apply=True)
        self.assertEqual(result["blockers"], ["periphery-still-connected"])
        self.assertEqual(result["passkey"], "preserved")
        bao.delete_secret.assert_not_called()
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    @patch("onboardrr.goku_retirement.check_host_mounts")
    def test_purge_requires_detachment_and_removes_only_the_owned_directory(self, detached):
        root = self.database.parent
        sibling = root / "shared"
        sibling.mkdir()
        kept = sibling / "keep.txt"
        kept.write_text("shared data")
        (Path(self.nfs) / "shared-link").symlink_to(sibling, target_is_directory=True)
        komodo, pangolin = Mock(), Mock()
        komodo._request.return_value = []
        pangolin.site.return_value = None
        pangolin.site_by_id.return_value = None
        args = {"roots": {DATA_ROOT: root}, "known_hosts": None, "public_key": None}

        detached.return_value = False
        with self.assertRaisesRegex(ValueError, "recorded mounts"):
            purge_goku(self.database, self.device, komodo, pangolin, **args)
        self.assertTrue(self.data_file.exists())
        detached.return_value = True
        first = purge_goku(self.database, self.device, komodo, pangolin, **args)
        self.assertFalse(Path(self.nfs).exists())
        self.assertEqual(kept.read_text(), "shared data")
        repeated = purge_goku(self.database, self.device, komodo, pangolin, **args)
        for result, status in ((first, "removed"), (repeated, "absent")):
            entry = next(item for item in result["actions"] if item["kind"] == "goku-directory")
            self.assertEqual(entry["status"], status)

    def test_purge_protects_stacks_on_a_reregistered_server_with_different_casing(self):
        komodo, pangolin = Mock(), Mock()
        replacement = "a" * 24
        komodo._request.side_effect = [
            [{"id": replacement, "name": "Lab"}],
            [{"id": "b" * 24, "info": {"server_id": replacement}}],
        ]
        pangolin.site.return_value = pangolin.site_by_id.return_value = None
        with patch("onboardrr.goku_retirement.check_host_mounts", return_value=True) as inspect:
            with self.assertRaisesRegex(ValueError, "Komodo stacks"):
                purge_goku(self.database, self.device, komodo, pangolin,
                           roots={DATA_ROOT: self.database.parent}, known_hosts=None, public_key=None)
            inspect.assert_not_called()
        self.assertTrue(self.data_file.exists())

    def test_retirement_defers_stacks_with_an_unknown_state_until_komodo_confirms_shutdown(self):
        komodo = Mock()
        for state in ("unknown", None):
            stack = self.stack_list(state)[0]
            with self.subTest(state=state):
                komodo._request.side_effect = [self.server_list(), [stack], {"config": {"project_name": "docker"}}]
                result = retire_baseline(self.database, self.device, komodo)
                action = next(item for item in result["actions"] if item["reference"] == stack["id"])
                self.assertEqual(action["reason"], "stack-state-unavailable")
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_retirement_rechecks_stack_identity_and_state_before_deletion(self):
        stack = self.stack_list("down")[0]
        komodo = Mock()

        def retire(current, *more):
            komodo._request.side_effect = [
                self.server_list(), [stack], {"config": {"project_name": stack["name"]}}, current, *more,
            ]
            report = retire_baseline(self.database, self.device, komodo)
            return next(item for item in report["actions"] if item["reference"] == stack["id"])

        self.assertEqual(retire([])["status"], "absent")
        self.assertEqual(retire(self.stack_list("running"))["reason"], "stack-still-present")
        self.assertEqual(retire(self.stack_list(None))["reason"], "stack-still-present")
        with self.assertRaisesRegex(ValueError, "changed during retirement"):
            retire([{**stack, "template": True}])
        with self.assertRaisesRegex(ValueError, "changed during retirement"):
            retire([{**stack, "info": {**stack["info"], "swarm_id": "other"}}], {"_id": {"$oid": stack["id"]}})
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))
        for receipt in (None, {"_id": None}, {"_id": {"$oid": self.server}}):
            with self.subTest(receipt=receipt), self.assertRaisesRegex(ValueError, "expected stack"):
                retire([stack], receipt)

    def test_retirement_refuses_ambiguous_projects_before_destroying_any_stack(self):
        komodo = Mock()
        stacks = self.stack_list()
        for changed, expected in (({"name": "unrelated"}, "baseline"), ({"template": True}, "baseline"),
                                  ({}, "project names")):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, expected):
                komodo._request.side_effect = [
                    self.server_list(), [stacks[0], {**stacks[-1], **changed}],
                    {"config": {"project_name": "docker"}}, {"config": {}},
                ]
                retire_baseline(self.database, self.device, komodo)
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_retirement_rejects_stacks_on_a_server_converted_to_a_template(self):
        komodo = Mock()
        server, = self.server_list()
        stack = self.stack_list("down")[0]
        komodo._request.side_effect = [
            [{**server, "template": True}], [stack], {"config": {"project_name": "docker"}},
            [stack], {"_id": {"$oid": stack["id"]}},
        ]
        with self.assertRaisesRegex(ValueError, "baseline"):
            retire_baseline(self.database, self.device, komodo)
        self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))

    def test_site_retirement_scopes_owned_routes_and_waits_for_preserved_stacks(self):
        site = Mock(organization="org")
        selected = "org/9/10/192.0.2.1"
        for reference in (selected, "other/9/10/192.0.2.1", "org/99/10/192.0.2.1", "org/9/11/192.0.2.2"):
            owner = Ownership.REUSED if reference.endswith(".2") else Ownership.CREATED
            self.record("verify", ResourceKind.PANGOLIN_PRIVATE_ROUTE, reference, owner)
        komodo = Mock()
        komodo._request.return_value = []

        def retire(**options):
            result = retire_baseline(self.database, self.device, komodo, pangolin=site, **options)
            return next(entry for entry in result["actions"] if entry["kind"] == "pangolin-site")

        self.assertEqual(retire()["reason"], "komodo-stacks-pending")
        site.retire_site.assert_not_called()
        site.retire_site.side_effect = ["site-online", "removed", "absent"]
        options = {"remove_stacks": False, "detach_private_routes": True, "delete_owned_private_route": True}
        self.assertEqual(retire(**options)["reason"], "site-online")
        self.assertEqual(retire(**options)["status"], "removed")
        self.assertEqual(retire(**options)["status"], "absent")
        for call in site.retire_site.call_args_list:
            self.assertEqual(call.args, ("lab", "9"))
            self.assertEqual(set(call.kwargs["owned_routes"]), {selected})

    def test_unregister_rechecks_replacements_and_new_dependencies_before_deleting(self):
        servers = self.server_list("Disabled")
        other = [{"id": "a" * 24, "name": "Lab"}]
        for first, second, stacks, reason in (
            (other, [], [], "confirm ownership"),
            (servers, other, [], "changed during retirement"),
            (servers, servers, self.stack_list(), "has-dependencies"),
        ):
            with self.subTest(reason=reason):
                komodo, bao = Mock(), Mock()
                komodo._request.side_effect = [first, [], [], [], [], [], second, stacks]
                report = retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
                self.assertIn(reason, report["blockers"][0])
                self.assertTrue(all(call.args[0] == "/read" for call in komodo._request.call_args_list))
                bao.delete_secret.assert_not_called()
                self.assertEqual(self.runs.show(self.run_id)["next_step"], "verify")

    def test_unregister_keeps_passkey_if_server_removal_cannot_be_confirmed(self):
        komodo, bao = Mock(), Mock()
        servers = self.server_list("Disabled")
        preflight = [servers, [], [], [], [], []] * 2
        for response, error in (({}, "expected server"), ({"_id": None}, "expected server"),
                                ({"_id": {"$oid": self.server}}, "still registered")):
            with self.subTest(response=response), self.assertRaisesRegex(ValueError, error):
                komodo._request.side_effect = [*preflight, response, servers]
                retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
            bao.delete_secret.assert_not_called()

    def test_unregister_distinguishes_forbidden_metadata_from_an_absent_secret(self):
        komodo, bao = Mock(), Mock()
        komodo._request.return_value = []
        bao.secret_metadata.side_effect = HttpStatusError("OpenBao", "KV metadata read", 403)
        with self.assertRaises(HttpStatusError):
            retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
        bao.delete_secret.assert_not_called()
        bao.secret_metadata.side_effect = None
        with self.assertRaisesRegex(ValueError, "did not confirm removal"):
            retire_komodo_registration(self.database, self.device, komodo, apply=True, bao=bao)
        bao.delete_secret.assert_called_once_with("deployments/periphery/lab")

    def test_retiring_goku_files_rechecks_device_and_file_identity_after_remote_probes(self):
        target = self.database.parent.resolve() / "compose"
        folder = target / "lab"
        folder.mkdir(parents=True)
        manifest = folder / COMPOSE
        content = b"services: {}\n"
        manifest.write_bytes(content)
        self.runs.record_resource(self.run_id, "verify", Resource(
            ResourceKind.GOKU_FILE, f"/share/compose/lab/{COMPOSE}", Ownership.CREATED,
            content_sha256=sha256(content).hexdigest(),
        ))
        komodo = Mock()
        komodo._request.return_value = []

        def retire():
            return retire_goku_files(self.database, self.device, komodo, compose_root=target,
                                     known_hosts=None, public_key="fixture.pub", apply=True)["files"][0]["status"]

        def reply(compose, **changes):
            paths = [self.cifs, self.nfs, f"{DATA_ROOT}/lab", compose]
            return json.dumps({"compose_mount": compose, "detached": {**dict.fromkeys(paths, True), **changes}})

        with (
            patch("onboardrr.ssh.load_public_key"),
            patch("onboardrr.ssh.agent_identity", return_value=nullcontext()),
            patch("onboardrr.ssh.connect", return_value=nullcontext()),
            patch("onboardrr.ssh.script") as probe,
        ):
            with (
                patch("onboardrr.goku_retirement.mount_points", return_value={folder / "mounted"}),
                self.assertRaisesRegex(ValueError, "filesystem mount"),
            ):
                retire()
            komodo._request.assert_not_called()
            for response in (reply("/home/../.docker/compose"), reply(self.cifs, **{self.nfs: False})):
                probe.return_value = response
                with self.assertRaisesRegex(ValueError, "fstab entries"):
                    retire()
                self.assertEqual(manifest.read_bytes(), content)

            def replace_file(*args, **kwargs):
                manifest.rename(folder / "original")
                manifest.write_bytes(content)
                return reply(self.cifs)

            def replace_directory(*args, **kwargs):
                folder.rename(target / "original")
                folder.mkdir()
                manifest.write_bytes(content)
                return reply(self.cifs)

            for replacement, message in ((replace_file, "file changed"), (replace_directory, "directory changed")):
                probe.side_effect = replacement
                with self.assertRaisesRegex(ValueError, message):
                    retire()
                self.assertEqual(manifest.read_bytes(), content)
            folder.rename(target / "replacement")
            self.assertEqual(retire(), "absent")

    def test_purge_protects_active_sites_mounts_and_reused_descendants(self):
        komodo, site = Mock(), Mock()
        komodo._request.return_value = []
        site.site.return_value = None
        site.site_by_id.return_value = {"id": "9"}

        def purge():
            return purge_goku(self.database, self.device, komodo, site, roots={DATA_ROOT: self.database.parent},
                              known_hosts=None, public_key=None)

        with patch("onboardrr.goku_retirement.check_host_mounts", return_value=True) as inspect:
            with self.assertRaisesRegex(ValueError, "Pangolin site"):
                purge()
            inspect.assert_not_called()
            site.site_by_id.return_value = None
            with (
                patch("onboardrr.goku_retirement.mount_points", return_value={Path(self.nfs).resolve() / "data"}),
                self.assertRaisesRegex(ValueError, "active filesystem mount"),
            ):
                purge()
            self.record("verify", ResourceKind.GOKU_FILE, f"{DATA_ROOT}/lab/persisted.txt", Ownership.REUSED)
            report = purge()
        entry = next(item for item in report["actions"] if item["kind"] == "goku-directory")
        self.assertEqual(entry["reason"], "contains-preserved-resource")
        self.assertTrue(self.data_file.exists())

    def test_retirement_keeps_monitoring_pending_when_hub_is_missing_or_deselected(self):
        save_monitoring_registration(self.database, self.device["id"], {"owned": ["wud"]})
        save_registration(self.database, self.device["id"], {"agent": "glances-agent"})
        komodo = Mock()
        with patch("onboardrr.glances.reconcile_glances", return_value={"status": "removed"}) as glances:
            result = retire_baseline(self.database, self.device, komodo, remove_stacks=False, remove_monitoring=False)
            self.assertEqual(result["glances"], {"status": "pending"})
            self.assertEqual(result["monitoring"], {"status": "pending", "components": ["wud"]})
            glances.assert_not_called()
            result = retire_baseline(self.database, self.device, komodo, remove_stacks=False)
            self.assertEqual(result["monitoring"]["reason"], "monitoring-hub-not-configured")
            glances.assert_called_once_with(komodo, self.database, self.device, apply=True, remove=True)
        save_registration(self.database, self.device["id"], None)
        with self.assertRaisesRegex(ValueError, "monitoring hub"):
            retire_baseline(self.database, self.device, komodo, adopt_monitoring=True)
        komodo._request.assert_not_called()
