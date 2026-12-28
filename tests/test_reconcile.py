import io
import json
import runpy
import subprocess
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr import ssh
from onboardrr.baseline import COMPONENTS, SERVICES, deploy_baseline
from onboardrr.goku_retirement import DATA_ROOT
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.pangolin import enroll_site
from onboardrr.periphery import COMPOSE, TEMPLATE, GokuPeripheryError
from onboardrr.primary_storage import StorageEndpoint
from onboardrr.reconcile import host_resources, reconcile, staged_resources
from onboardrr.retirement import retirement_plan
from onboardrr.runs import NAS_STEPS, Ownership, Resource, ResourceKind, RunStore
from onboardrr.verification import verify_run


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        database = root / "inventory.sqlite3"
        self.device = Inventory(database).add("lab", "192.168.1.55", "operator", 22, PROFILE)
        self.runs = RunStore(database)
        run = self.runs.open("lab")
        self.run_id = run["id"]
        self.server = "1" * 24
        self.runs.complete_step(self.run_id, "ssh")
        self.runs.record_resource(self.run_id, "komodo-registration", Resource(
            ResourceKind.KOMODO_SERVER, self.server, Ownership.CREATED,
        ))
        self.runs.complete_step(self.run_id, "komodo-registration")
        self.compose_root, self.data_root = root / "compose", root / "data"
        for parent in (self.compose_root, self.data_root):
            (parent / "lab").mkdir(parents=True)
        (self.compose_root / "lab" / COMPOSE).write_text("name: ${DOCKER_HOSTNAME}\n")
        (self.compose_root / "lab" / TEMPLATE).write_text("DOCKER_HOSTNAME='lab'\n{{_KOMODO_SECRETS}}\n")
        self.data = self.data_root / "lab/persisted.txt"
        self.data.write_text("disposable")
        self.komodo = Mock()
        self.live = {"name": "lab", "id": self.server, "info": {"state": "Ok"}}
        self.komodo._request.return_value = [self.live]
        self.cifs = "/home/operator/.docker/compose"
        self.nfs = f"{DATA_ROOT}/lab"
        self.mounts = [Resource(ResourceKind.MOUNT, path, Ownership.REUSED) for path in (self.cifs, self.nfs)]

    def reconcile(self, *, apply, **scope):
        return reconcile(
            self.device, self.runs, self.komodo, compose_root=self.compose_root, data_root=self.data_root,
            known_hosts=None, public_key=None, cifs_source=None, nfs_source=None, apply=apply, **scope,
        )

    @patch("onboardrr.reconcile.host_resources")
    def test_single_checkpoint_does_not_run_earlier_or_later_checks(self, host):
        result = self.reconcile(apply=True, only="linux")
        self.assertEqual((result["status"], result["next_step"]), ("incomplete", "goku-files"))
        host.assert_not_called()
        self.reconcile(apply=True, only="goku-files")
        self.reconcile(apply=True, only="goku-files")
        host.assert_not_called()
        host.return_value = self.mounts
        result = self.reconcile(apply=True, only="linux")
        self.assertEqual((result["checks"], result["next_step"]), ({"linux": True}, "periphery"))
        self.assertEqual(host.call_args.kwargs, {"stage": "linux", "mounts_only": True})
        self.komodo._request.assert_not_called()

    @patch("onboardrr.pangolin.configure_private_network")
    @patch("onboardrr.verification.host_snapshot")
    @patch("onboardrr.reconcile.host_resources")
    def test_reconciles_interrupted_preparation_then_deploys_local_baseline_and_completes(self, host, snapshot, network):
        preview = self.reconcile(apply=False)
        self.assertEqual(preview["checks"], {"goku-files": True})
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "goku-files")
        host.side_effect = [ValueError("fixture-sensitive"), self.mounts, []]
        stalled = self.reconcile(apply=True)
        self.assertEqual(stalled["next_step"], "linux")
        self.assertNotIn("fixture-sensitive", str(stalled))
        self.assertEqual(self.runs.show(self.run_id)["status"], "failed")
        ready = self.reconcile(apply=True)
        self.assertEqual(ready["next_step"], "komodo-stacks")
        self.assertEqual(ready["checks"], {"linux": True, "periphery": True})

        kinds = tuple(SERVICES)
        self.komodo._request.side_effect = [[self.live]]
        pangolin, bao = Mock(), Mock()
        pangolin.site.return_value = {
            "siteId": 9, "niceId": "lab", "type": "newt", "online": True, "newtId": "fixture-id",
        }
        bao.fields_with_version.return_value = ({"LAB_NEWT_ID": "fixture-id", "LAB_NEWT_SECRET": "fixture-secret"}, 1)
        observed = enroll_site(pangolin, self.device, runs=self.runs, bao=bao, apply=True)
        self.assertEqual(observed["action"], "reuse")
        with (
            patch("onboardrr.baseline.ssh.load_public_key"),
            patch("onboardrr.baseline.ssh.agent_identity", side_effect=lambda _key: nullcontext()),
            patch("onboardrr.baseline.ssh.connect", side_effect=lambda *_args, **_kwargs: nullcontext()),
            patch("onboardrr.baseline.ssh.script", side_effect=[
                json.dumps({"compose": "", "agents": {}}), json.dumps({"status": "running"}),
            ] * 2) as remote,
            patch("onboardrr.baseline.resolve_deployment_images", return_value={}),
            patch("onboardrr.baseline.target_architecture", return_value="arm64"),
            patch("onboardrr.baseline.kuma_tcp_values", return_value={"HOST_IP": "192.168.1.55", "DOCKER_API_PORT": "2380"}),
            patch("onboardrr.baseline.stored_host_ipv4",
                  side_effect={"lab": None, "zero": "10.20.30.10", "goku": "10.20.30.11"}.get),
            patch("onboardrr.baseline.baseline_values", return_value={}),
            patch("onboardrr.baseline.configured_openbao", return_value=None),
        ):
            for _ in range(2):
                report = deploy_baseline(self.runs.database, self.device, kinds, "/fixture.pub", None, apply=True)
                self.assertEqual(report["status"], "running")
        requested = json.loads(remote.call_args.args[2])
        self.assertEqual(requested["baseline_selected"], sorted(service for group in SERVICES.values() for service in group))
        self.assertEqual(requested["baseline_values"]["KUMA_DOCKER_ALLOWED_IPS"], "10.20.30.10,10.20.30.11")
        self.assertEqual(requested["baseline_values"]["AUTOKUMA_DOCKER_CLIENT_IPS"], "10.20.30.11")
        self.assertIn("DOCKER_SOCKET_GID", requested["required"])
        enroll_site(pangolin, self.device, runs=self.runs, bao=bao, apply=True)
        network.assert_called_once()
        bao.patch.assert_not_called()
        snapshot.return_value = {"docker": "26.1.5", "compose": "2.26.1",
                                 "mounts": {self.cifs: "cifs", self.nfs: "nfs4"},
                                 "projects": {"baseline": True},
                                 "baseline": dict.fromkeys((service for group in SERVICES.values() for service in group), True)}
        final = verify_run(self.device, self.runs, self.komodo, pangolin,
                           known_hosts=None, public_key_path=None, apply=True)
        self.assertEqual(final["status"], "ready")
        self.assertEqual(self.runs.show(self.run_id)["status"], "completed")
        self.assertTrue(all(call.args[0] == "/read" for call in self.komodo._request.call_args_list))

        plan = retirement_plan(self.runs.database, "lab", purge=True)
        preserved = {item["reference"] for item in plan["actions"] if item["action"] == "preserve"}
        self.assertTrue({self.nfs, self.cifs, "9"} <= preserved)
        self.assertEqual(self.data.read_text(), "disposable")

    def test_wrong_device_template_cannot_advance_the_run(self):
        (self.compose_root / "lab" / TEMPLATE).write_text("DOCKER_HOSTNAME=other\n{{_KOMODO_SECRETS}}\n")
        result = self.reconcile(apply=True)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "goku-files")
        self.komodo._request.assert_not_called()

    def test_reconcile_reports_a_verified_goku_directory_blocker(self):
        message = "Create /share/docker/komodo/data/lab on Goku and configure the device's NFS export."
        with patch("onboardrr.reconcile.verify_goku_data", side_effect=GokuPeripheryError(message)) as read:
            result = reconcile(
                self.device, self.runs, self.komodo, compose_root=None, data_root=None, known_hosts=None,
                public_key=None, cifs_source=None, nfs_source=None, apply=True, goku_host="goku.local",
            )
        read.assert_called_once_with("goku.local", "lab", local=False)
        self.assertEqual(result["blockers"], [message])
        self.assertEqual(self.runs.show(self.run_id)["next_step"], "goku-files")

    def test_staged_verification_refuses_incomplete_redirected_or_mismatched_deployments(self):
        manifest = self.compose_root / "lab" / COMPOSE
        template = self.compose_root / "lab" / TEMPLATE
        with self.assertRaisesRegex(ValueError, "both Goku"):
            staged_resources("lab", self.compose_root, None)
        with self.assertRaisesRegex(ValueError, "real directories"):
            staged_resources("lab", self.compose_root, self.data_root / "missing")
        manifest.unlink()
        manifest.symlink_to(template)
        with self.assertRaisesRegex(ValueError, "missing or invalid"):
            staged_resources("lab", self.compose_root, self.data_root)
        manifest.unlink()
        manifest.write_text("name: ${HOSTNAME}\n")
        with self.assertRaisesRegex(ValueError, "does not reference"):
            staged_resources("lab", self.compose_root, self.data_root)
        manifest.write_text("name: ${DOCKER_HOSTNAME}\n")
        with self.assertRaisesRegex(ValueError, "local Periphery data bind"):
            staged_resources("lab", self.compose_root, self.data_root, nas=True)
        self.assertEqual(self.runs.latest("lab")["next_step"], "goku-files")
        self.assertEqual(self.data.read_text(), "disposable")

    def test_preview_keeps_the_checkpoint_untouched_and_retry_preserves_original_ownership(self):
        resource = Resource(ResourceKind.GOKU_DIRECTORY, self.nfs, Ownership.CREATED)
        self.runs.record_resource(self.run_id, "goku-files", resource)
        snapshot = self.runs.show(self.run_id)
        endpoint = StorageEndpoint("nas.local", "192.0.2.1", "nas")
        with patch("onboardrr.reconcile.verify_goku_data", side_effect=[OSError("private"), None]) as verify:
            report = self.reconcile(apply=False, goku_host=endpoint)
            self.assertEqual(report["checks"], {"goku-files": False})
            self.assertNotIn("private", str(report))
            self.assertEqual(self.runs.show(self.run_id), snapshot)
            report = self.reconcile(apply=True, goku_host=endpoint, through="goku-files")
            verify.assert_called_with(endpoint, "lab", local=False)
        self.assertEqual(report["next_step"], "linux")
        self.assertEqual(self.runs.show(self.run_id)["resources"], snapshot["resources"])

    def test_unregistered_runs_cannot_skip_a_prerequisite_even_in_local_mode(self):
        self.device = Inventory(self.runs.database).add("new", "new.local", "operator", 22, NAS_PROFILE)
        with self.assertRaisesRegex(ValueError, "no onboarding run"):
            verify_run(self.device, self.runs, self.komodo, None, known_hosts=None, public_key_path=None)
        run_id = self.runs.open("new")["id"]
        for stage in ("ssh", "nas-prepare", "komodo-registration"):
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, "register this device"):
                self.reconcile(apply=True, local=True)
            self.assertEqual(self.runs.latest("new")["next_step"], stage)
            self.runs.complete_step(run_id, stage)
        self.komodo._request.assert_not_called()

    def test_primary_nas_checks_its_own_storage_and_surfaces_the_remote_blocker(self):
        self.device = Inventory(self.runs.database).add("nas", "nas.local", "operator", 22, NAS_PROFILE)
        run_id = self.runs.open("nas")["id"]
        for step in ("ssh", "nas-prepare", "komodo-registration"):
            self.runs.complete_step(run_id, step)
        endpoint = StorageEndpoint("nas.local", "192.0.2.1", "nas")
        with (
            patch("onboardrr.reconcile.verify_goku_data") as inspect,
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity"),
            patch.object(ssh, "connect"),
            patch.object(ssh, "script", return_value='{"error":"Docker unavailable"}') as remote,
        ):
            result = reconcile(self.device, self.runs, self.komodo, compose_root=None, data_root=None,
                               known_hosts=None, public_key="fixture.pub", cifs_source=None, nfs_source=None,
                               goku_host=endpoint, apply=True)
        inspect.assert_called_once_with(endpoint, "nas", local=True)
        self.assertTrue(remote.call_args.kwargs["entware"])
        self.assertTrue(json.loads(remote.call_args.args[2])["local_storage"])
        self.assertEqual(result["blockers"], ["Docker unavailable"])
        self.assertEqual(self.runs.latest("nas")["next_step"], "linux")
        self.assertEqual(self.runs.latest("nas")["status"], "failed")

    def test_local_agent_absence_is_distinct_from_failed_or_contradictory_probes(self):
        for step in ("goku-files", "linux"):
            self.runs.complete_step(self.run_id, step)
        with (
            patch.object(ssh, "load_public_key"), patch.object(ssh, "agent_identity"),
            patch.object(ssh, "connect"), patch.object(ssh, "script") as remote,
        ):
            for value in (None, {"ready": False}, {"ready": False, "periphery_absent": 1},
                          {"ready": False, "periphery_absent": True, "error": "failed"},
                          {"ready": False, "periphery_absent": True}):
                remote.return_value = json.dumps(value)
                report = reconcile(self.device, self.runs, self.komodo, compose_root=None, data_root=None,
                                   known_hosts=None, public_key="fixture.pub", cifs_source=None, nfs_source=None,
                                   local=True, apply=False)
                self.assertEqual(report["status"], "incomplete")
                absent = isinstance(value, dict) and value.get("periphery_absent") is True and "error" not in value
                self.assertEqual(report.get("periphery_absent", False), absent)
                self.assertEqual(bool(report.get("blockers")), not absent)
        self.komodo._request.assert_not_called()

    def test_local_recovery_resumes_at_periphery_until_the_recorded_server_is_online(self):
        self.komodo._request.side_effect = [
            [{**self.live, "id": "2" * 24}], [{**self.live, "info": {"state": "NotOk"}}], [self.live],
        ]
        options = {"compose_root": None, "data_root": None, "known_hosts": None, "public_key": "fixture.pub",
                   "cifs_source": None, "nfs_source": None, "apply": True, "local": True}
        with (
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity"),
            patch.object(ssh, "connect"),
            patch.object(ssh, "script", return_value='{"ready":true}') as remote,
            patch("onboardrr.reconcile.verify_goku_data") as storage,
        ):
            for expected in ("periphery", "periphery", "komodo-stacks"):
                report = reconcile(self.device, self.runs, self.komodo, **options)
                self.assertEqual(report["next_step"], expected)
                self.assertEqual(self.runs.latest("lab")["next_step"], expected)
            requests = [json.loads(call.args[2]) for call in remote.call_args_list]
            self.assertTrue(all(item["local_mode"] for item in requests))
            self.assertEqual([item["periphery"] for item in requests], [False, True, True, True])
            storage.assert_not_called()
        self.assertEqual([row["reference"] for row in self.runs.show(self.run_id)["resources"]], [self.server])

    def test_host_probe_records_only_verified_owned_network_ids_and_never_uses_ssh_without_inputs(self):
        def probe(key="fixture.pub", nfs="nas:/lab", mounts_only=False):
            return host_resources(self.device, None, key, None, nfs, stage="linux", mounts_only=mounts_only)

        with (
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity"),
            patch.object(ssh, "connect") as connect,
            patch.object(ssh, "script") as remote,
        ):
            for options in ({"key": None}, {"nfs": None}):
                with self.assertRaisesRegex(ValueError, "enrolled SSH key"):
                    probe(**options)
            connect.assert_not_called()
            for network in ("a" * 64, "a" * 63, None):
                remote.return_value = json.dumps({"ready": True, "owned_network": network})
                mount, bridge = probe()
                self.assertEqual(mount, self.mounts[1])
                expected = (Resource(ResourceKind.DOCKER_NETWORK, f"lab/{network}", Ownership.CREATED)
                            if network == "a" * 64 else Resource(ResourceKind.DOCKER_NETWORK, "lab", Ownership.REUSED))
                self.assertEqual(bridge, expected)
                self.assertEqual(probe(mounts_only=True), [mount])

    def test_remote_probe_for_a_persistent_mount_recovers_after_a_transient_command_error(self):
        def remote(_client, script, payload, **_kwargs):
            result = io.StringIO()
            with patch("sys.stdin", io.StringIO(payload.decode())), redirect_stdout(result):
                runpy.run_path(str(ssh.REMOTE / script), run_name="__main__")
            return result.getvalue()

        mounted = json.dumps({"filesystems": [{"source": "nas:/lab", "fstype": "nfs4"}]})
        with (
            patch.object(ssh, "load_public_key"),
            patch.object(ssh, "agent_identity"),
            patch.object(ssh, "connect"),
            patch.object(ssh, "script", side_effect=remote),
            patch.object(Path, "home", return_value=self.compose_root),
            patch.object(subprocess, "check_output", side_effect=[
                mounted, subprocess.CalledProcessError(1, "findmnt"), mounted, mounted,
            ]) as probe,
        ):
            options = {"known_hosts": None, "public_key": "fixture.pub", "cifs_source": None,
                       "nfs_source": "nas:/lab", "apply": True, "only": "linux"}
            self.reconcile(apply=True, only="goku-files")
            failed = reconcile(self.device, self.runs, self.komodo, compose_root=None, data_root=None, **options)
            self.assertEqual(failed["checks"], {"linux": False})
            self.assertNotIn(self.nfs, [item["reference"] for item in self.runs.show(self.run_id)["resources"]
                                        if item["kind"] == "mount"])
            restored = reconcile(self.device, self.runs, self.komodo, compose_root=None, data_root=None, **options)
            self.assertEqual(restored["next_step"], "periphery")
            self.assertEqual(["--fstab" in call.args[0] for call in probe.call_args_list], [False, True, False, True])
        mounts = [row for row in self.runs.show(self.run_id)["resources"] if row["kind"] == "mount"]
        self.assertEqual([(item["reference"], item["ownership"]) for item in mounts], [(self.nfs, "reused")])

    def test_final_verification_retries_failed_services_before_enabling_monitoring(self):
        for step in ("goku-files", "linux", "periphery", "komodo-stacks"):
            self.runs.complete_step(self.run_id, step)
        self.runs.record_resource(self.run_id, "pangolin", Resource(ResourceKind.PANGOLIN_SITE, "9", Ownership.CREATED))
        self.runs.complete_step(self.run_id, "pangolin")
        for component in COMPONENTS.values():
            self.runs.complete_component(self.run_id, component)
        host = {"docker": "27.0.0", "compose": "2.3.4", "mounts": {}, "periphery_local": True,
                "projects": {"baseline": True},
                "baseline": {name: True for group in SERVICES.values() for name in group}}
        self.komodo._request.side_effect = [OSError("private"), [self.live], [self.live]]
        pangolin = Mock()
        pangolin.site.side_effect = [ValueError("private"), None,
                                     {"siteId": 9, "niceId": "lab", "type": "newt", "online": True}]
        monitor = Mock(return_value={"checks": {"beszel": True}})
        with patch("onboardrr.verification.host_snapshot", return_value=host):
            for expected in ("incomplete", "incomplete", "ready"):
                result = verify_run(self.device, self.runs, self.komodo, pangolin, known_hosts=None,
                                    public_key_path=None, apply=True, monitoring=monitor)
                self.assertEqual(result["status"], expected)
                self.assertNotIn("private", str(result))
                if expected == "incomplete":
                    self.assertFalse(result["checks"]["pangolin"])
                    self.assertEqual(self.runs.latest("lab")["next_step"], "verify")
                    monitor.assert_not_called()
        monitor.assert_called_once_with(self.device, apply=True)
        self.assertEqual(self.runs.latest("lab")["status"], "completed")

    def test_existing_nas_projects_require_storage_secrets_and_named_running_stacks(self):
        nas = Inventory(self.runs.database).add("nas", "nas.local", "operator", 22, NAS_PROFILE)
        run_id = self.runs.open("nas")["id"]
        stack_ids = {kind: str(index) * 24 for index, kind in enumerate(SERVICES, 2)}
        for step in NAS_STEPS:
            if step == "verify":
                break
            if step == "komodo-registration":
                self.runs.record_resource(run_id, step, Resource(ResourceKind.KOMODO_SERVER, self.server, Ownership.CREATED))
            if step == "komodo-stacks":
                for identifier in stack_ids.values():
                    self.runs.record_resource(run_id, step, Resource(ResourceKind.KOMODO_STACK, identifier, Ownership.CREATED))
            if step == "pangolin":
                self.runs.record_resource(run_id, step, Resource(ResourceKind.PANGOLIN_SITE, "9", Ownership.CREATED))
            self.runs.complete_step(run_id, step)
        self.runs.complete_component(run_id, "openbao-agent")
        pangolin = Mock()
        pangolin.site.return_value = {"siteId": 9, "niceId": "nas", "type": "newt", "online": True}
        stacks = [{"id": identifier, "name": f"nas-{kind}", "info": {"server_id": self.server, "state": "running"}}
                  for kind, identifier in stack_ids.items()]
        host = {"docker": "27.0.0", "compose": "2.3.4", "mounts": {},
                "projects": dict.fromkeys(SERVICES, True), "nas_shares": False, "nas_storage": False}
        names = {identifier: kind for kind, identifier in stack_ids.items()}

        def request(route, operation, params):
            self.assertEqual(route, "/read")
            if operation == "ListServers":
                return [{**self.live, "name": "nas"}]
            if operation == "ListStacks":
                return stacks
            self.assertEqual(operation, "GetStack")
            return {"config": {"project_name": names.get(params["stack"])}}

        self.komodo._request.side_effect = request
        options = {"known_hosts": None, "public_key_path": None}
        with patch("onboardrr.verification.host_snapshot", return_value=host):
            stacks[0]["info"]["state"] = "stopped"
            del names[stacks[1]["id"]]
            failed = verify_run(nas, self.runs, self.komodo, pangolin, apply=True, **options)
            self.assertEqual({key for key, value in failed["checks"].items() if not value},
                             {"goku-storage", "nas-shares", "openbao-agent", "stack:docker",
                              "containers:docker", "containers:monitoring"})
            host.update(nas_shares=True, nas_storage=True)
            host["projects"]["secrets"] = True
            stacks[0]["info"]["state"] = "running"
            names[stacks[1]["id"]] = "monitoring"
            self.assertEqual(verify_run(nas, self.runs, self.komodo, pangolin, **options)["status"], "ready")
            self.assertEqual(self.runs.latest("nas")["next_step"], "verify")
            verify_run(nas, self.runs, self.komodo, pangolin, apply=True, **options)
            self.assertEqual(self.runs.latest("nas")["status"], "completed")
