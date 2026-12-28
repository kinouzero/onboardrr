"""Reconcile reviewed PG18 databases without activating old clusters or parked applications."""

import hashlib
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr.platform_topologies import AUTHENTIK_PG18_IMAGE
from onboardrr.remote import platform_stack as worker

PROJECT = "fly-authentik-replica-pg18"
DB = "authentik-replica"
IMAGE = AUTHENTIK_PG18_IMAGE
LABELS = (PROJECT, DB)
RUNNING = ("running", IMAGE.split("@")[0], False, "db01")
CONTENTS = "name: fly-authentik-replica-pg18\n"
DEFINITION = {"role": "authentik-logical-replica-pg18", "digest": hashlib.sha256(CONTENTS.encode()).hexdigest()}


class ActivationTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = self.home / ".docker/compose"
        self.workspace.mkdir(parents=True)
        self.file = self.workspace / f"compose.{PROJECT}.yml"
        self.file.write_text(CONTENTS)
        self.file.chmod(0o600)
        self.request = {
            "name": "fly", "projects": {PROJECT: [DB], "relay": ["proxy"], "standby": []},
            "apply": True, "stage_only": False, "activate": True,
            "komodo": ["relay"], "definitions": {PROJECT: DEFINITION}, "databases": {PROJECT: (DB, IMAGE)},
        }
        self.initial = {("relay", "proxy"): [("running", "relay", False, "other")]}
        self.ready = {**self.initial, LABELS: [RUNNING]}
        self.docker = self.enterContext(patch.object(worker, "compose_cli", return_value=["docker", "compose"]))
        self.observe = self.enterContext(patch.object(worker, "layout_containers", return_value=self.initial))
        self.start = self.enterContext(patch.object(worker.subprocess, "run", return_value=CompletedProcess([], 0)))
        self.data = {"type": "bind", "source": str(self.home), "target": "/var/lib/postgresql",
                     "bind": {"create_host_path": False}}
        self.spec = {"image": IMAGE, "restart": "always", "entrypoint": ["check PG_VERSION"], "volumes": [self.data]}
        self.model = {"services": {DB: self.spec}, "networks": {"default": {"external": True, "name": "fly"}}}
        self.config = self.enterContext(patch.object(worker, "topology_config", return_value=(self.model, [])))

    def sync(self, **kwargs):
        return worker.reconcile_layout({**self.request, **kwargs}, self.home)

    def test_preview_and_guarded_apply_target_only_the_missing_service(self):
        self.assertEqual(self.sync(apply=False)["projects"][PROJECT]["state"], "start")
        self.start.assert_not_called()
        self.observe.side_effect = [self.initial, self.initial, self.ready]
        self.assertEqual(self.sync()["projects"][PROJECT]["state"], "started")
        cmd = self.start.call_args.args[0]
        self.assertEqual(cmd[-1], DB)
        for option in ("--no-deps", "--no-build", "--no-recreate", "never"):
            self.assertIn(option, cmd)
        self.assertIn(str(self.file), cmd)
        self.assertNotIn("standby", cmd)
        self.observe.side_effect = None
        self.observe.return_value = self.ready
        self.assertEqual(self.sync(activate=False)["status"], "ready")
        self.start.assert_called_once()

    def test_restore_never_opens_docker_and_a_wrong_owner_stops_activation(self):
        with patch.object(worker, "stage_layout", return_value={"status": "staged"}):
            self.assertEqual(self.sync(stage_only=True)["status"], "staged")
        self.docker.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Invalid platform project"):
            self.sync(name="../unsafe")
        with self.assertRaisesRegex(ValueError, "owner"):
            self.sync(definitions={})
        self.assertIn("activate-pg18", self.sync(activate=False)["blockers"][0])
        self.file.write_text("changed")
        self.assertEqual(self.sync()["projects"][PROJECT]["state"], "review")
        self.start.assert_not_called()

    def test_old_cluster_standby_unhealthy_missing_or_ambiguous_service_blocks_before_start(self):
        for state in (
            {("old", DB): [RUNNING]}, {("standby", "worker"): [RUNNING]},
            {LABELS: [("running", "postgres:16", False, "other")]},
            {LABELS: [("running", IMAGE, True, "other")]},
            {LABELS: [("restarting", IMAGE, False, "other")]}, {LABELS: [RUNNING, RUNNING]},
            {("relay", "proxy"): []},
        ):
            with self.subTest(state=state):
                self.observe.return_value = {**self.initial, **state}
                self.assertEqual(self.sync()["status"], "blocked")
        self.start.assert_not_called()

    def test_wrong_digest_on_the_same_tag_blocks_before_and_after_start(self):
        wrong = IMAGE.partition("@")[0] + "@sha256:" + "0" * 64
        self.assertTrue(worker.matches_pg18_image("docker.io/" + IMAGE, IMAGE))
        for state in ("exited", "running"):
            drift = {**self.initial, LABELS: [(state, wrong, False, "db01")]}
            self.observe.return_value = drift
            self.assertIn("image", self.sync()["blockers"][0])
        self.start.assert_not_called()
        self.observe.side_effect = [self.initial, self.initial, drift]
        self.assertEqual(self.sync()["status"], "blocked")

    def test_compose_failure_and_unexpected_post_start_state_are_not_success(self):
        self.start.return_value = CompletedProcess([], 1)
        self.assertIn("could not start", self.sync()["blockers"][0])
        self.start.return_value = CompletedProcess([], 0)
        self.assertIn("after starting", self.sync()["blockers"][0])
        self.observe.side_effect = [self.initial, self.initial, {LABELS: [RUNNING]}]
        self.assertIn("after starting", self.sync()["blockers"][0])

    def test_rechecks_files_and_inventory_immediately_before_start(self):
        self.observe.side_effect = [self.initial, self.ready]
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            self.sync()
        self.observe.side_effect = None
        with (
            patch.object(worker, "layout_manifest", side_effect=[(CONTENTS, False), ("changed", False)]),
            self.assertRaisesRegex(ValueError, "definition changed"),
        ):
            self.sync()
        self.start.assert_not_called()

    def test_refuses_untrusted_images_unrestored_mounts_and_networks(self):
        for change in ({"image": "postgres:latest"}, {"build": {"context": "/tmp"}},
                       {"restart": "no"}, {"entrypoint": []}, {"volumes": []},
                       {"volumes": [{**self.data, "type": "tmpfs"}]},
                       {"volumes": [{**self.data, "bind": {"create_host_path": True}}]},
                       {"volumes": [{**self.data, "source": str(self.home / "missing")}]}):
            with self.subTest(change=change):
                self.model["services"][DB] = {**self.spec, **change}
                self.assertEqual(self.sync()["status"], "blocked")
        self.model["services"][DB] = self.spec
        self.model["networks"]["default"]["external"] = False
        self.assertIn("network", self.sync()["blockers"][0])
        self.config.return_value = (None, ["missing credentials"])
        self.assertEqual(self.sync()["blockers"], ["missing credentials"])
        self.start.assert_not_called()

    def test_replica_uses_base_role_secrets_and_checked_host_settings_with_older_compose(self):
        cache = self.home / ".config/docker/openbao/compose/cache"
        cache.mkdir(parents=True)
        credentials = cache / "authentik-logical-replica.env"
        credentials.write_text("AUTHENTIK_LOGICAL_REPLICA_ROOT=/mnt/ssd/replica\n")
        credentials.chmod(0o600)
        settings = self.home / ".config/onboardrr/platform" / f"{PROJECT}.env"
        settings.parent.mkdir(parents=True)
        settings.write_text('ONBOARDRR_TOPOLOGY="another"\n')
        settings.chmod(0o600)
        self.data["bind"] = {}
        self.assertIn("settings", self.sync()["blockers"][0])
        settings.write_text('ONBOARDRR_TOPOLOGY="authentik-logical-replica-pg18"\nHOST_IP="192.0.2.3"\n')
        self.assertEqual(self.sync(apply=False)["status"], "preview")
        self.assertEqual(self.config.call_args.args[0][-4:], ["--env-file", str(credentials), "--env-file", str(settings)])
        self.start.assert_not_called()

    def test_stopped_container_must_match_the_resolved_compose_configuration(self):
        digest = "d" * 64
        mismatched = "a" * 64 + f"\t{self.file}"
        foreign = f"{digest}\t/other/compose.yml"
        valid = f"{digest}\t{self.file}"
        for state in ("exited", "running"):
            self.observe.return_value = {**self.initial, LABELS: [(state, IMAGE, False, "db00")]}
            for label in (mismatched, foreign, valid):
                with (self.subTest(state=state, label=label),
                      patch.object(worker.subprocess, "check_output", side_effect=[f"{DB} {digest}", label])):
                    if label != valid:
                        self.assertIn("differs", self.sync()["blockers"][0])
                    elif state == "exited":
                        self.assertEqual(self.sync(apply=False)["status"], "preview")
                    else:
                        self.assertEqual(self.sync()["status"], "ready")
        self.start.assert_not_called()

    def test_pangolin_replica_refuses_an_existing_but_incomplete_database_directory(self):
        service = "postgres-logical"
        self.spec["volumes"] = [{**self.data, "target": "/home/postgres/pgdata"}]
        self.model["services"] = {service: self.spec}
        with self.assertRaisesRegex(ValueError, "logical-server.crt"):
            worker.pg18_command(self.home, ["docker", "compose"], {"HOSTNAME": "fly"}, "replica",
                                DEFINITION, (service, IMAGE), CONTENTS, [])
        self.start.assert_not_called()

    def test_pangolin_must_reuse_an_existing_external_volume(self):
        self.spec["volumes"] = [{"type": "volume", "source": "writer", "target": "/home/postgres/pgdata"}]
        self.model.update(volumes={"writer": {"name": "reviewed-db", "external": True}},
                          services={"postgres-recovery": self.spec})
        with patch.object(worker.subprocess, "run", return_value=CompletedProcess([], 0)) as command:
            cmd = worker.pg18_command(self.home, ["docker", "compose"], {"HOSTNAME": "zero"}, "primary",
                                      DEFINITION, ("postgres-recovery", IMAGE), CONTENTS, [])
        self.assertEqual(command.call_args.args[0], ["docker", "volume", "inspect", "reviewed-db"])
        self.assertEqual(cmd[-1], "postgres-recovery")


class InventoryTest(unittest.TestCase):
    def test_docker_output_tracks_ambiguity_and_ignores_uptime_and_unlabelled_containers(self):
        output = ("a\tproject\tdb\trunning\timage\tUp 30 minutes\n"
                  "b\tproject\tdb\trunning\timage\tUp 2 minutes (unhealthy)\n"
                  "c\t\t\trunning\timage\tUp 10 minutes")
        with patch.object(worker.subprocess, "check_output", return_value=output):
            result = worker.layout_containers("docker", {})
        self.assertEqual(result, {("project", "db"): [
            ("running", "image", False, "a"), ("running", "image", True, "b"),
        ]})
