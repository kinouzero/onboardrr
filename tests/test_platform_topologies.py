import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import yaml

from onboardrr import automatic, platform_topologies
from onboardrr.http_json import HttpStatusError, HttpTransportError
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from onboardrr.platform_topologies import (
    PARKED_TOPOLOGIES,
    PG18_TOPOLOGIES,
    TOPOLOGIES,
    registered_projects,
    topology_payload,
)
from onboardrr.remote.compose_update import dcu_command
from onboardrr.remote.platform_stack import deploy_topology, topology_prerequisites
from onboardrr.tui import auto_checklist, command_args

DEVICE = {"name": "lab-pi", "profile": PROFILE}


class PlatformTopologiesTest(unittest.TestCase):
    def test_role_selection_rejects_unknown_roles_other_families_and_unsupported_devices(self):
        nas = {**DEVICE, "profile": NAS_PROFILE}
        for device, family, role in ((DEVICE, "komodo", "invalid"), (DEVICE, "komodo", "openbao-raft"),
                                     (nas, "authentik", "authentik-ha"), (nas, "openbao", "openbao-raft")):
            with self.subTest(role=role, family=family), self.assertRaisesRegex(ValueError, "topology"):
                topology_payload(device, family, role, apply=True)

    def test_edited_templates_cannot_build_or_omit_upstream_images(self):
        for service in ({"build": ".", "image": "example:1"}, {"image": ""}):
            with self.subTest(service=service), patch.object(
                platform_topologies, "load_template", return_value={"services": {"worker": service}}
            ), self.assertRaisesRegex(ValueError, "prebuilt upstream images"):
                topology_payload(DEVICE, "pangolin", "failover-quorum")

    def test_parked_postgres18_replica_preserves_extra_read_only_mounts(self):
        template = platform_topologies.load_template("pangolin-replica")
        extra = {"type": "bind", "source": "/certificates", "target": "/tls", "read_only": True}
        template["services"]["postgres-logical"]["volumes"].append(extra.copy())
        with patch.object(platform_topologies, "load_template", return_value=template):
            result = topology_payload(DEVICE, "pangolin", "pangolin-replica-pg18")
        replica = yaml.safe_load(result["projects"][0]["compose"])["services"]["postgres-logical"]
        mounts = {mount["target"]: mount for mount in replica["volumes"]}
        self.assertEqual(mounts["/tls"], extra)
        self.assertIn("PANGOLIN_REPLICA_PG18_ROOT", mounts["/home/postgres/pgdata"]["source"])

    def test_all_roles_render_without_lab_specific_images_or_paths(self):
        for role, (family, _, _) in TOPOLOGIES.items():
            with self.subTest(role=role):
                request = topology_payload(DEVICE, family, role)
                self.assertEqual(request["stage_only"], role in PARKED_TOPOLOGIES)
                for project in request["projects"]:
                    contents = project["compose"]
                    model = yaml.safe_load(contents)
                    self.assertEqual(project["name"], model["name"])
                    self.assertTrue(project["services"])
                    self.assertEqual(list(model["networks"]), ["default"])
                    self.assertNotIn("/home/kinou", contents)
                    self.assertNotIn("192.168.1.", contents)
                    self.assertNotIn("kinou.xyz", contents)
                    for service in model["services"].values():
                        self.assertIn("image", service)
                        self.assertNotIn("build", service)
                        self.assertNotIn("local/", service["image"])
                        self.assertIn("komodo.skip", service["labels"])
                        self.assertEqual(list(service), sorted(service))
                        if role in PARKED_TOPOLOGIES:
                            self.assertEqual(service["restart"], "no")
                            self.assertEqual(service["profiles"], ["recovery"])
                        else:
                            self.assertEqual(service["restart"], "always")

    def test_postgres18_topologies_keep_services_and_assets_in_separate_parked_projects(self):
        preset_roles = {role for _, roles in automatic.PLATFORM_PRESETS.values() for role in roles}
        for role, base in PG18_TOPOLOGIES.items():
            with self.subTest(role=role):
                family = TOPOLOGIES[role][0]
                current = topology_payload(DEVICE, family, base)
                candidate = topology_payload(DEVICE, family, role, apply=True)
                self.assertTrue(candidate["stage_only"])
                self.assertEqual(candidate["assets"], current["assets"])
                self.assertIn(role, preset_roles)
                self.assertNotIn(base, preset_roles)
                for old, new in zip(current["projects"], candidate["projects"], strict=True):
                    self.assertEqual(new["name"], f"{old['name']}-pg18")
                    self.assertEqual(new["services"], old["services"])
                with self.assertRaisesRegex(ValueError, "separate projects"):
                    topology_payload(DEVICE, family, role, apply=True, adopt=True)

    def test_postgres18_authentik_mounts_match_and_backup_uses_native_pg_dump(self):
        def model(role):
            request = topology_payload(DEVICE, "authentik", f"authentik-logical-{role}-pg18")
            return yaml.safe_load(request["projects"][0]["compose"])["services"]

        primary = model("primary")
        replica = model("replica")["authentik-replica"]
        database = primary["authentik-postgres"]
        for postgres in (database, replica):
            self.assertEqual(postgres["environment"]["PGDATA"], "/var/lib/postgresql/18/docker")
            self.assertRegex(postgres["image"], r"^postgres:18\.7-bookworm@sha256:[0-9a-f]{64}$")
            mount, = [mount for mount in postgres["volumes"] if isinstance(mount, dict)
                      and mount["target"] == "/var/lib/postgresql"]
            self.assertFalse(mount["bind"]["create_host_path"])
            self.assertIn("_PG18_ROOT:", mount["source"])
        self.assertIn("listen_addresses=", replica["command"])
        socket, = [mount["source"] for mount in replica["volumes"] if mount["target"] == "/var/run/postgresql"]
        for service in model("standby").values():
            self.assertTrue(any(mount["source"] == socket and mount["target"] == "/run/authentik-sql"
                                for mount in service["volumes"]))
        backup = primary["authentik-snapshot"]
        self.assertEqual(backup["image"], database["image"])
        self.assertNotIn("postgresql16-client", backup["command"][-1])
        self.assertIn("exec gosu 1000:1000 python3 -I -B /app/backup.py --schedule", backup["command"][-1])
        self.assertEqual(backup["healthcheck"]["test"][1:3], ["gosu", "1000:1000"])
        mount, = [mount for mount in backup["volumes"] if isinstance(mount, dict) and mount["target"] == "/recovery"]
        self.assertEqual(mount["source"], "${AUTHENTIK_PRIMARY_PG18_SNAPSHOT_DIR:-"
                         "${AUTHENTIK_PRIMARY_PG18_ROOT:?Set the separate Authentik PostgreSQL 18 primary root}"
                         "/snapshot-recovery}")
        self.assertFalse(mount["bind"]["create_host_path"])

    def test_zero_postgres18_keeps_the_three_firewall_container_names(self):
        zero = {"name": "zero", "profile": SERVER_PROFILE}
        cases = (
            ("authentik", "authentik-logical-primary", "authentik-pg18",
             "authentik-snapshot", "authentik-authentik-snapshot-1"),
            ("pangolin", "pangolin-primary", "zero-pangolin-recovery-pg18",
             "postgres-recovery", "zero-pangolin-recovery-postgres-recovery-1"),
            ("pangolin", "pangolin-primary", "zero-pangolin-ha-pg18", "pangolin-sql", "zero-pangolin-ha-pangolin-sql-1"),
        )
        for family, role, project_name, service, fixed_name in cases:
            with self.subTest(service=service):
                candidate = topology_payload(zero, family, f"{role}-pg18", apply=True)
                project, = [project for project in candidate["projects"] if project["name"] == project_name]
                model = yaml.safe_load(project["compose"])["services"][service]
                self.assertEqual(model["container_name"], fixed_name)
                self.assertEqual(model["profiles"], ["recovery"])
                self.assertTrue(candidate["stage_only"])
                for device, topology in ((DEVICE, f"{role}-pg18"), (zero, role)):
                    existing = topology_payload(device, family, topology)
                    old_project, = [project for project in existing["projects"] if service in project["services"]]
                    old_service = yaml.safe_load(old_project["compose"])["services"][service]
                    self.assertNotIn("container_name", old_service)

    def test_only_zero_postgres18_pangolin_reuses_the_existing_startup_wrapper(self):
        def ingress(device, role):
            project = topology_payload(device, "pangolin", role)["projects"][-1]
            return yaml.safe_load(project["compose"])["services"]["pangolin"]

        zero = {"name": "zero", "profile": SERVER_PROFILE}
        candidate = ingress(zero, "pangolin-primary-pg18")
        wrapper = "/usr/local/lib/pangolin/startup.cjs"
        self.assertEqual(candidate["entrypoint"], ["node", wrapper, "/usr/local/bin/docker-entrypoint.sh"])
        self.assertEqual(candidate["command"], ["npm", "run", "start"])
        self.assertNotIn("depends_on", candidate)
        mount, = [mount for mount in candidate["volumes"] if isinstance(mount, dict)]
        self.assertEqual(mount, {"bind": {"create_host_path": False}, "read_only": True,
                                 "source": "${PANGOLIN_PG18_STARTUP_FILE:-${HOME}/.config/docker/pangolin/startup.cjs}",
                                 "target": wrapper, "type": "bind"})
        self.assertNotIn("entrypoint", ingress(zero, "pangolin-primary"))
        self.assertNotIn("entrypoint", ingress(DEVICE, "pangolin-primary-pg18"))

    def test_postgres18_requires_the_restored_major_before_starting_any_database(self):
        cases = (("authentik", "authentik-logical-primary", "authentik-postgres"),
                 ("authentik", "authentik-logical-replica", "authentik-replica"),
                 ("pangolin", "pangolin-primary", "postgres-recovery"),
                 ("pangolin", "pangolin-replica", "postgres-logical"))
        with TemporaryDirectory() as directory:
            marker = Path(directory) / "PG_VERSION"
            for family, role, service in cases:
                with self.subTest(role=role):
                    project = topology_payload(DEVICE, family, f"{role}-pg18")["projects"][0]
                    model = yaml.safe_load(project["compose"])
                    database = model["services"][service]
                    if family == "authentik":
                        self.assertTrue(database["image"].startswith("postgres:18."))
                        path = "/usr/local/bin/docker-entrypoint.sh"
                    else:
                        self.assertRegex(database["image"], r"^docker.io/timescale/timescaledb-ha:pg18\.7-.*@sha256:[0-9a-f]{64}$")
                        self.assertEqual(database["healthcheck"]["test"][1], "/usr/lib/postgresql/18/bin/pg_isready")
                        self.assertNotIn("/usr/lib/postgresql/17/bin/", project["compose"])
                        path = "/usr/lib/postgresql/18/bin/postgres"
                    script = database["entrypoint"][2].replace("$$", "$").replace(path, "/bin/echo")
                    script = script.replace("/home/postgres/pgdata/pgdata", directory)
                    for version in (None, "16", "17", "18"):
                        if version is None:
                            marker.unlink(missing_ok=True)
                        else:
                            marker.write_text(version + "\n")
                        result = subprocess.run(["/bin/sh", "-ec", script, "pg18", "postgres"],
                                                env={**os.environ, "PGDATA": directory}, capture_output=True, check=False)
                        self.assertEqual(result.returncode == 0, version == "18", result.stderr)
                        self.assertEqual(bool(result.stdout), version == "18")

    @patch("onboardrr.remote.platform_stack.topology_config")
    @patch("onboardrr.remote.platform_stack.subprocess")
    def test_postgres18_stages_without_replacing_postgres16_or_starting_services(self, process, config):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-replica-pg18", apply=True)
        request["kuma_tcp"] = {"HOST_IP": "192.0.2.1"}
        candidate, = request["projects"]
        model = yaml.safe_load(candidate["compose"])
        model["networks"]["default"]["name"] = DEVICE["name"]
        config.return_value = (model, [])
        process.check_output.return_value = ""
        with TemporaryDirectory() as directory:
            home = Path(directory)
            workspace = home / ".docker/compose"
            workspace.mkdir(parents=True)
            legacy = workspace / "compose.lab-pi-authentik-replica.yml"
            legacy.write_text("previous PostgreSQL 16 manifest")
            self.assertEqual(deploy_topology(request, home)["status"], "staged")
            self.assertEqual(legacy.read_text(), "previous PostgreSQL 16 manifest")
            staged = workspace / "compose.lab-pi-authentik-replica-pg18.yml"
            self.assertEqual(staged.read_text(), candidate["compose"])
            staged.write_text("enrolled PG18 database")
            refused = deploy_topology(request, home)
            self.assertIn("platform-sync", refused["blockers"][0])
            self.assertEqual(staged.read_text(), "enrolled PG18 database")
            process.run.assert_not_called()

    def test_authentik_primary_only_uses_the_restricted_writer_for_app_connections(self):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-primary")
        project, = request["projects"]
        self.assertEqual(project["name"], "authentik")
        services = yaml.safe_load(project["compose"])["services"]
        self.assertNotIn("authentik-valkey", services)
        database = services["authentik-postgres"]
        self.assertTrue(database["image"].startswith("postgres:16."))
        self.assertIn("${HOME}/.config/docker/authentik/db:/var/lib/postgresql/data", database["volumes"])
        backup = services["authentik-snapshot"]
        self.assertEqual(backup["environment"]["AUTHENTIK_SNAPSHOT_DB_HOST"], "authentik-postgres")
        for key in ("authentik-server", "authentik-worker"):
            service = services[key]
            self.assertNotIn("ports", service)
            self.assertNotIn("${POSTGRES_PASSWORD}", str(service))
            env = service["environment"]
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__USER"], "authentik_app")
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__HOST"], "authentik-writer")
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__SSLMODE"], "verify-full")
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__NAME"], backup["environment"]["AUTHENTIK_SNAPSHOT_DB_NAME"])
            self.assertTrue(any(v.endswith(":/run/authentik-writer:ro") for v in service["volumes"]))

    def test_primary_requires_both_private_writer_inputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mount = {"type": "bind", "source": directory, "target": "/run/authentik-writer"}
            model = {"services": {"authentik-server": {"volumes": [mount]}}}
            for name in ("server.crt", "db-password"):
                self.assertIn(str(root / name), topology_prerequisites(model, {}, False, "docker", {}))
                (root / name).touch(mode=0o600)
                (root / name).write_text("fixture")
            self.assertFalse(topology_prerequisites(model, {}, False, "docker", {}))

    def test_handoff_has_no_docker_socket_and_requires_a_private_identity(self):
        project, = topology_payload(DEVICE, "pangolin", "platform-handoff")["projects"]
        service = yaml.safe_load(project["compose"])["services"]["platform-handoff"]
        self.assertNotIn("docker.sock", project["compose"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["cap_drop"], ["ALL"])
        with TemporaryDirectory() as directory:
            for mount in service["volumes"]:
                self.assertTrue(mount["read_only"])
                mount["source"] = str(Path(directory) / "passwd") if mount["target"] == "/etc/passwd" else directory
            model = {"services": {"platform-handoff": service}}
            missing = topology_prerequisites(model, {}, False, "docker", {})
            self.assertIn(str(Path(directory) / "controller.json"), missing)
            self.assertIn(str(Path(directory) / "platform_handoff.py"), missing)
            for name in missing:
                Path(name).touch(mode=0o600)
                Path(name).write_text("controller:x:1000:1000::/tmp:/bin/false\n" if name.endswith("/passwd") else "fixture")
            self.assertFalse(topology_prerequisites(model, {}, False, "docker", {}))

    def test_primary_pangolin_keeps_projects_and_requires_the_existing_database(self):
        request = topology_payload(DEVICE, "pangolin", "pangolin-primary")
        self.assertEqual([p["name"] for p in request["projects"]],
                         ["lab-pi-pangolin-recovery", "lab-pi-pangolin-ha", "pangolin"])
        database, relay, edge = (yaml.safe_load(project["compose"]) for project in request["projects"])
        self.assertTrue(database["volumes"]["postgres-recovery"]["external"])
        self.assertNotIn("initdb", database["services"]["postgres-recovery"]["entrypoint"][-1])
        self.assertNotIn("pangolin-postgres", edge["services"])
        self.assertIn("postgres-recovery:5432", request["assets"]["pangolin-primary-relay.cfg"])
        self.assertIn("pangolin-sql", relay["services"])

    def test_pangolin_recovery_uses_the_same_database_client_release_as_primary(self):
        digests = []
        for topology in ("pangolin-primary", "pangolin-standby"):
            request = topology_payload(DEVICE, "pangolin", topology)
            services = yaml.safe_load(request["projects"][-1]["compose"])["services"]
            image = services["pangolin"]["image"]
            self.assertRegex(image, r"^fosrl/pangolin(?::postgresql-[0-9.]+)?@sha256:[0-9a-f]{64}$")
            digests.append(image.split("@", 1)[1])
        self.assertEqual(*digests)

    def test_pangolin_fences_both_listeners_on_primary_and_standby(self):
        for topology in ("pangolin-primary", "pangolin-standby"):
            request = topology_payload(DEVICE, "pangolin", topology)
            ingress = yaml.safe_load(request["projects"][-1]["compose"])
            for name in ("pangolin-gerbil", "pangolin-traefik"):
                with self.subTest(topology=topology, service=name):
                    service = ingress["services"][name]
                    self.assertEqual(service["environment"]["PANGOLIN_FENCE_RUNTIME_DIR"],
                                     "${PANGOLIN_FENCE_RUNTIME_DIR:-}")
                    self.assertIn("/run/onboardrr-pangolin/fence-ready", service["entrypoint"][2])
                    mount, = [mount for mount in service["volumes"] if isinstance(mount, dict)
                              and mount["target"] == "/run/onboardrr-pangolin"]
                    self.assertTrue(mount["read_only"])
                    self.assertFalse(mount["bind"]["create_host_path"])

    def test_pangolin_bridge_fence_requires_matching_fixed_service_identity(self):
        mac = "02:00:00:00:00:11"
        attachment = {"mac_address": mac}
        model = {"services": {"postgres-recovery": {"networks": {"default": attachment}}}}
        with TemporaryDirectory() as root:
            runtime = Path(root)
            marker = runtime / "direct-endpoints"
            with patch("onboardrr.remote.platform_stack.PANGOLIN_FENCE_RUNTIME", runtime):
                self.assertTrue(topology_prerequisites(model, {}, False, "docker", {}))
                marker.write_text(json.dumps({"postgres-recovery": mac}))
                with patch.object(Path, "lstat", return_value=Mock(st_mode=0o100644, st_uid=0)):
                    self.assertFalse(topology_prerequisites(model, {}, False, "docker", {}))
                    attachment["mac_address"] = "02:00:00:00:00:12"
                    self.assertTrue(topology_prerequisites(model, {}, False, "docker", {}))

    def test_subscriber_uses_its_local_relay_and_has_no_published_database(self):
        request = topology_payload(DEVICE, "pangolin", "pangolin-replica")
        services = yaml.safe_load(request["projects"][0]["compose"])["services"]
        self.assertEqual(set(services), {"pangolin-sql", "postgres-logical"})
        self.assertNotIn("ports", services["postgres-logical"])
        self.assertNotIn("initdb", services["postgres-logical"]["entrypoint"][-1])
        self.assertIn("postgres-logical:5432", request["assets"]["pangolin-logical-relay.cfg"])

    def test_authentik_replica_is_a_separate_socket_only_project(self):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-replica")
        project, = request["projects"]
        service = yaml.safe_load(project["compose"])["services"]["authentik-replica"]
        self.assertEqual(project["name"], "lab-pi-authentik-replica")
        self.assertIn("listen_addresses=", service["command"])
        self.assertIn("wal_level=logical", service["command"])
        self.assertRegex(service["image"], r"@sha256:[0-9a-f]{64}$")
        self.assertNotIn("ports", service)
        self.assertTrue(service["volumes"][0]["read_only"])
        self.assertIn("AUTHENTIK_LOGICAL_REPLICA_ROOT", project["required"])
        self.assertIn("hba_file=/etc/postgresql/authentik-replica-hba.cfg", service["command"])
        hba = request["assets"]["authentik-replica-hba.cfg"]
        self.assertIn("local all postgres peer", hba)
        self.assertEqual([row for row in hba.splitlines() if "replication" in row],
                         ["local replication postgres peer"])
        self.assertIn("local authentik authentik_app scram-sha-256", hba)
        self.assertNotIn("trust", hba)
        self.assertTrue(hba.strip().endswith("local all all reject"))

    def test_logical_application_stays_parked_without_the_legacy_database(self):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-standby", apply=True)
        self.assertTrue(request["stage_only"])
        project, = request["projects"]
        model = yaml.safe_load(project["compose"])
        self.assertEqual(set(model["services"]), {"authentik-origin-server", "authentik-origin-worker"})
        self.assertNotIn("sql-relay", project["compose"])
        self.assertNotIn("patroni", project["compose"])
        for service in model["services"].values():
            env = service["environment"]
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__USER"], "authentik_app")
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__HOST"], "/run/authentik-sql")
            self.assertNotIn("ports", service)
            self.assertEqual(service["profiles"], ["recovery"])
            self.assertEqual(service["restart"], "no")
            mounts = {mount["target"]: mount for mount in service["volumes"]}
            self.assertEqual(mounts["/recovery/armed"]["source"], "/run/onboardrr-authentik/armed")
            self.assertEqual(env["AUTHENTIK_POSTGRESQL__PASSWORD"], "file:///recovery/armed")
            self.assertNotIn("/run/authentik", mounts)
            self.assertNotIn("db-password", project["compose"])
            for value in env.values():
                if isinstance(value, str) and value.startswith("file://"):
                    self.assertTrue(mounts[value.removeprefix("file://")]["read_only"])
            for key in ("/recovery/armed", "/run/authentik-sql"):
                self.assertTrue(mounts[key]["read_only"])
                self.assertFalse(mounts[key]["bind"]["create_host_path"])

    def test_writer_requires_its_own_authority_and_does_not_publish_sql(self):
        request = topology_payload(DEVICE, "authentik", "authentik-writer")
        project, = request["projects"]
        model = yaml.safe_load(project["compose"])
        gate = model["services"]["authentik-admission"]
        sql = model["services"]["authentik-writer"]
        self.assertNotIn("ports", gate)
        self.assertNotIn("ports", sql)
        self.assertIn("AUTHENTIK_WRITER_IP", project["required"])
        self.assertTrue(gate["volumes"][0]["read_only"])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gate["volumes"][0]["source"] = directory
            env = {"HOSTNAME": DEVICE["name"]}
            assets = {Path(sql["volumes"][0]["source"]): ""}
            config = {"node": DEVICE["name"], "authority_key": "/homelab/failover/authentik",
                      "listen_address": "0.0.0.0", "listen_port": 8080, "username": "authority-reader",
                      "ca": "/admission/ca.pem", "cert": "/admission/certificate.pem",
                      "key": "/admission/key.pem", "password_file": "/admission/password",
                      "generation_file": "/admission/generation.json",
                      "endpoints": [f"https://voter{i}:2379" for i in range(3)],
                      "cluster_id": "123"}
            for name in ("admission_gate.py", "failover_authority.py", "ca.pem", "certificate.pem",
                         "key.pem", "password", "authentik.json", "generation.json"):
                (root / name).touch(mode=0o600)
                (root / name).write_text("fixture")
            (root / "generation.json").write_text(json.dumps({"node": DEVICE["name"], "generation": 2}))
            (root / "authentik.json").write_text(json.dumps(config))
            self.assertFalse(topology_prerequisites(model, assets, False, "docker", env))
            for change in ({"node": "other"}, {"authority_key": "/homelab/failover/komodo"},
                           {"endpoints": ["https://voter:2379"] * 3}, {"cluster_id": ""}):
                (root / "authentik.json").write_text(json.dumps({**config, **change}))
                self.assertTrue(topology_prerequisites(model, assets, False, "docker", env))

    def test_authentik_publisher_relay_has_a_wired_replica_allowlist(self):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-publisher")
        project, = request["projects"]
        service = yaml.safe_load(project["compose"])["services"]["authentik-logical-relay"]
        self.assertEqual(service["ports"], ["${HOST_IP}:46433:5432"])
        self.assertIn("AUTHENTIK_LOGICAL_REPLICA_FIRST_CIDR", project["required"])
        self.assertIn("AUTHENTIK_LOGICAL_REPLICA_SECOND_CIDR", project["required"])
        config = request["assets"]["authentik-logical-publisher.cfg"]
        self.assertIn("tcp-request connection reject unless replica", config)
        self.assertIn("authentik-postgres:5432", config)

    def test_authentik_publisher_relay_rechecks_the_docker_dns_backend(self):
        request = topology_payload(DEVICE, "authentik", "authentik-logical-publisher")
        config = request["assets"]["authentik-logical-publisher.cfg"]
        defaults, resolver, frontend, backend = config.strip().split("\n\n")
        self.assertIn("  timeout check 2s", defaults.splitlines())
        self.assertEqual(resolver.splitlines()[:4], ["resolvers docker", "  nameserver local 127.0.0.11:53",
                                                     "  timeout resolve 1s", "  timeout retry 1s"])
        self.assertEqual(set(resolver.splitlines()[4:]), {f"  hold {state} 2s" for state in (
            "valid", "nx", "refused", "timeout", "other",
        )})
        self.assertIn("  bind :5432", frontend.splitlines())
        self.assertEqual(backend.splitlines()[1].split(), [
            "server", "publisher", "authentik-postgres:5432", "check", "inter", "3s",
            "resolvers", "docker", "init-addr", "libc,none", "on-marked-down", "shutdown-sessions",
        ])

    def test_topologies_are_selectable_without_changing_defaults(self):
        options = {key: chosen for _, key, chosen in auto_checklist("auto-install", DEVICE)}
        linux_presets = automatic.PLATFORM_PRESETS.keys() - {"platform-quorum"}
        self.assertEqual(automatic.PLATFORM_PRESETS.keys() & options.keys(), linux_presets)
        self.assertEqual(TOPOLOGIES.keys() & options.keys(), {"failover-quorum"})
        self.assertFalse(options["failover-quorum"])
        self.assertFalse(any(options[preset] for preset in linux_presets))
        nas_options = automatic.choices("auto-install", {**DEVICE, "profile": NAS_PROFILE})
        self.assertEqual(TOPOLOGIES.keys() & nas_options.keys(), {"failover-quorum"})
        nas_wizard = {key for _, key, _ in auto_checklist("auto-install", {**DEVICE, "profile": NAS_PROFILE})}
        self.assertEqual(automatic.PLATFORM_PRESETS.keys() & nas_wizard, {"platform-quorum"})
        self.assertIn("failover-quorum", nas_wizard)
        args = command_args("authentik-ha", DEVICE, "", public_key="/lab.pub")
        self.assertEqual(args[:5], ["install-stack", "authentik", "--topology", "authentik-ha", "lab-pi"])

    def test_quorum_voter_on_nas_uses_distinct_tls_and_local_management(self):
        device = {"name": "lab-nas", "profile": NAS_PROFILE}
        request = topology_payload(device, "pangolin", "failover-quorum")
        project, = request["projects"]
        service = yaml.safe_load(project["compose"])["services"]["failover-etcd"]
        self.assertEqual(project["name"], "lab-nas-failover-quorum")
        self.assertEqual(service["environment"]["ETCD_PEER_TRUSTED_CA_FILE"], "/tls/peer-ca.crt")
        self.assertEqual(service["environment"]["ETCD_TRUSTED_CA_FILE"], "/tls/client-ca.crt")
        self.assertTrue(service["volumes"][1]["read_only"])
        self.assertEqual(service["labels"]["komodo.skip"], "")

    def test_central_ownership_check_only_matches_this_host(self):
        client = Mock()
        client._request.return_value = [
            {"name": "lab-pi-openbao-raft", "info": {"server_name": "lab-pi"}},
            {"name": "lab-pi-authentik", "info": {"server_name": "lab-pi"}},
            {"name": "other-openbao-raft", "info": {"server_name": "other"}},
        ]
        request = topology_payload(DEVICE, "openbao", "openbao-raft")
        self.assertEqual(registered_projects(client, "lab-pi", request["projects"]), ["lab-pi-openbao-raft"])

    def test_komodo_standby_unix_socket_requires_writer_admission(self):
        request = topology_payload(DEVICE, "komodo", "komodo-standby")
        project, = request["projects"]
        services = yaml.safe_load(project["compose"])["services"]
        service = services["standby-socket"]
        self.assertIn("haproxy:", service["image"])
        self.assertNotIn("ports", service)
        self.assertEqual(service["networks"], ["default"])
        self.assertTrue(service["volumes"][1]["read_only"])
        self.assertIn("standby-admission", service["depends_on"])
        self.assertEqual(services["standby-admission"]["network_mode"], "host")
        self.assertTrue(services["standby-admission"]["volumes"][0]["read_only"])
        asset = request["assets"]["komodo-standby-socket.cfg"]
        self.assertIn("init-state fully-down", asset)
        self.assertIn("nbsrv(writer_authority)", asset)
        self.assertIn("on-marked-down shutdown-sessions", asset)

    @patch("onboardrr.remote.platform_stack.subprocess.run")
    def test_standby_oidc_is_parked_and_confined_to_the_registered_bridge(self, run):
        request = topology_payload(DEVICE, "komodo", "komodo-standby-oidc", apply=True)
        self.assertTrue(request["stage_only"])
        model = yaml.safe_load(request["projects"][0]["compose"])
        core = model["services"]["core"]
        self.assertIn("standby-oidc", core["depends_on"])
        self.assertNotIn("KOMODO_OIDC_CLIENT_SECRET", core["environment"])
        for key in ("ID", "SECRET"):
            target = core["environment"][f"KOMODO_OIDC_CLIENT_{key}_FILE"]
            self.assertTrue(any(v["target"] == target and v["read_only"] for v in core["volumes"]))
        self.assertTrue(all(not service.get("ports") for service in model["services"].values()))
        self.assertIn("req.ssl_sni", request["assets"]["komodo-standby-oidc.cfg"])
        network = model["networks"]["default"]
        network["name"] = "komodo-standby_default"
        relay = model["services"]["standby-oidc"]
        relay["environment"].update(BRIDGE_GATEWAY="172.21.0.1", BRIDGE_SUBNET="172.21.0.0/16")
        model["services"] = {"standby-oidc": relay}
        model.pop("volumes", None)
        assets = {Path(relay["volumes"][0]["source"]): ""}
        bridge = {"Internal": True, "Driver": "bridge", "IPAM": {
            "Config": [{"Gateway": "172.21.0.1", "Subnet": "172.21.0.0/16"}],
        }}
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps([bridge]), "")
        self.assertFalse(topology_prerequisites(model, assets, True, "docker", {}))
        relay["environment"]["BRIDGE_GATEWAY"] = "0.0.0.0"
        self.assertTrue(topology_prerequisites(model, assets, True, "docker", {}))
        relay["environment"]["BRIDGE_GATEWAY"] = "172.21.0.1"
        bridge["Internal"] = False
        run.return_value.stdout = json.dumps([bridge])
        self.assertTrue(topology_prerequisites(model, assets, True, "docker", {}))

    def test_raft_refuses_the_retired_directory_after_an_ethernet_rejoin(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config/raft.hcl").touch()
            (root / "data").mkdir()
            mounts = [{"type": "bind", "source": str(root / name), "target": f"/openbao/{name}"}
                      for name in ("config", "data")]
            model = {"services": {"openbao-raft": {"volumes": mounts}}}
            self.assertFalse(topology_prerequisites(model, {}, False, "docker", {}))
            (root / "data-ethernet/raft").mkdir(parents=True)
            self.assertTrue(topology_prerequisites(model, {}, False, "docker", {}))
            mounts[1]["source"] = str(root / "data-ethernet")
            self.assertFalse(topology_prerequisites(model, {}, False, "docker", {}))
            mounts[1]["source"] = str(root / "config")
            self.assertTrue(topology_prerequisites(model, {}, False, "docker", {}))

    def test_existing_recognized_postgres_but_incomplete_subscriber_is_blocked(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            (data / "pgdata").mkdir()
            (data / "pgdata/PG_VERSION").touch()
            model = {"services": {"postgres-logical": {"volumes": [
                {"type": "bind", "source": str(data), "target": "/home/postgres/pgdata"},
            ]}}}
            missing = topology_prerequisites(model, {}, False, "docker", {})
            self.assertEqual({Path(item).name for item in missing}, {"logical-server.crt", "logical-server.key"})

    @patch("onboardrr.remote.platform_stack.topology_config")
    @patch("onboardrr.remote.platform_stack.subprocess")
    def test_parked_staging_persists_manifests_and_never_uses_compose_up(self, process, config):
        request = topology_payload(DEVICE, "komodo", "komodo-standby", apply=True)
        request["kuma_tcp"] = {"HOST_IP": "10.44.0.5"}
        project = request["projects"][0]
        config.return_value = (yaml.safe_load(project["compose"]), [])
        process.check_output.return_value = ""
        with TemporaryDirectory() as directory, patch.object(Path, "home", return_value=Path(directory)):
            home = Path(directory)
            cache = home / ".config/docker/openbao/compose/cache"
            cache.mkdir(parents=True)
            env = cache / "komodo-standby.env"
            env.write_text("KOMODO_STANDBY_DB_USER=fixture\n")
            env.chmod(0o600)
            result = deploy_topology(request, home)
            self.assertEqual(result["status"], "staged")
            self.assertTrue((home / ".docker/compose/compose.komodo-standby.yml").is_file())
            command = dcu_command(["--profile", "recovery", "komodo-standby"], home / ".docker/compose")
            self.assertIn(str(env), command)
            self.assertIn("recovery", command)
            process.run.assert_not_called()

    @patch("onboardrr.remote.platform_stack.topology_config")
    @patch("onboardrr.remote.platform_stack.subprocess")
    def test_foreign_compose_owner_blocks_writes(self, process, config):
        request = topology_payload(DEVICE, "openbao", "openbao-raft", apply=True)
        request["kuma_tcp"] = {"HOST_IP": "10.44.0.5"}
        process.check_output.return_value = "/old-manager/compose.yaml\n"
        process.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        config.return_value = (yaml.safe_load(request["projects"][0]["compose"]), [])
        with TemporaryDirectory() as directory:
            home = Path(directory)
            result = deploy_topology(request, home)
            self.assertTrue(any("before adopting" in blocker for blocker in result["blockers"]))
            self.assertFalse((home / ".docker/compose").exists())


class TopologyActivationTest(unittest.TestCase):
    def setUp(self):
        self.device = {**DEVICE, "host": "10.44.0.5"}
        self.komodo = Mock()
        self.komodo._request.return_value = []
        self.enterContext(patch.object(platform_topologies, "device_lock"))
        self.kuma = self.enterContext(patch.object(platform_topologies, "kuma_tcp_values", return_value={}))
        for name in ("load_public_key", "agent_identity", "connect"):
            self.enterContext(patch.object(platform_topologies.ssh, name))
        self.command = self.enterContext(patch.object(platform_topologies.ssh, "command"))
        self.command.return_value = self.receipt()
        self.backup = self.enterContext(patch("onboardrr.zerobyte.sync_if_available"))
        self.prepare = Mock()

    def receipt(self, role="failover-quorum", status="running", **fields):
        return (0, json.dumps({"device": self.device["name"], "topology": role, "stack": TOPOLOGIES[role][0],
                               "status": status, "blockers": [], **fields}).encode())

    def install(self, role="failover-quorum", **overrides):
        options = {"apply": True, "stage_only": False, "adopt": False, "prepare_agent": self.prepare,
                   "komodo_client": lambda: self.komodo}
        return platform_topologies.install_topology(
            "db", self.device, TOPOLOGIES[role][0], role, "key", "trust", **{**options, **overrides}
        )

    def test_nas_quorum_uses_the_entware_interpreter_path(self):
        self.device["profile"] = NAS_PROFILE
        self.assertEqual(self.install()["status"], "running")
        command = self.command.call_args.args[1]
        self.assertIn("/opt/bin", command.split("python3 -c")[0])
        self.assertIn(".config/onboardrr/bin", command.split("python3 -c")[0])

    def test_registration_claimed_during_agent_preparation_blocks_the_retry(self):
        self.command.side_effect = [
            self.receipt(status="preview", blockers=["The OpenBao Compose environment needs: FAILOVER_ROOT."]),
            self.command.return_value,
        ]
        registration = {"name": "lab-pi-failover-quorum", "info": {"server_name": "lab-pi"}}
        self.komodo._request.side_effect = [[], [registration]]
        result = self.install()
        self.assertEqual((result["status"], result["komodo_ownership"]), ("blocked", "managed"))
        self.prepare.assert_called_once_with()
        self.command.assert_called_once()
        self.backup.assert_not_called()

    def test_invalid_registration_metadata_blocks_even_explicit_offline_recovery(self):
        name = "lab-pi-failover-quorum"
        for rows, servers in (
            ([{"name": "custom", "config": {"project_name": []}}], []),
            ([{"name": "custom", "config": {"project_name": 5}}], []),
            ([{"name": name, "config": {"server_id": "a"}, "info": {"server_id": "b"}}],
             [{"id": "a", "name": "other"}, {"id": "b", "name": "lab-pi"}]),
            ([{"name": name, "config": {"server_id": "a"}}], {}),
            ([{"name": name, "config": {"server_id": "a"}}], [{"id": "a", "name": "other"}] * 2),
        ):
            with self.subTest(rows=rows, servers=servers):
                self.komodo._request.side_effect = [rows, servers]
                result = self.install(offline_recovery=True)
                self.assertEqual((result["status"], result["komodo_ownership"]), ("blocked", "unknown"))
        self.command.assert_not_called()

    def test_matching_custom_projects_check_all_servers_once_and_ignore_templates(self):
        self.komodo._request.side_effect = [
            [{"name": "pangolin", "template": True},
             {"name": "remote", "config": {"project_name": "pangolin", "server_id": "other"}},
             {"name": "active", "config": {"project_name": " LAB-PI-PANGOLIN-HA "}, "info": {"server_id": "local"}}],
            [{"id": "local", "name": " Lab-Pi "}, {"id": "other", "name": "other"}],
        ]
        result = self.install("pangolin-primary")
        self.assertEqual(result["komodo_ownership"], "managed")
        self.assertEqual(result["blockers"], ["Release the Komodo registrations before local deployment: active."])
        self.assertEqual([call.args[1] for call in self.komodo._request.call_args_list],
                         ["ListFullStacks", "ListServers"])
        self.command.assert_not_called()

    def test_transient_store_outage_uses_local_ip_but_does_not_override_an_access_denial(self):
        for error in (HttpTransportError("offline"), HttpStatusError("OpenBao", "read", 503)):
            with self.subTest(error=error):
                self.kuma.side_effect = error
                self.command.return_value = self.receipt("pangolin-replica-pg18", "staged")
                self.assertEqual(self.install("pangolin-replica-pg18")["status"], "staged")
                payload = json.loads(self.command.call_args.args[2])
                self.assertEqual(payload["kuma_tcp"], {"HOST_IP": self.device["host"]})
                self.assertTrue(payload["stage_only"])
        self.command.reset_mock()
        self.kuma.side_effect = HttpStatusError("OpenBao", "read", 403)
        with self.assertRaises(HttpStatusError):
            self.install(offline_recovery=True)
        self.command.assert_not_called()
        self.backup.assert_not_called()

    def test_missing_variables_trigger_one_agent_refresh_and_one_backup_after_success(self):
        missing = self.receipt(status="preview", blockers=["The OpenBao Compose environment needs: FAILOVER_ROOT."])
        self.command.side_effect = [missing, self.command.return_value]
        result = self.install()
        self.assertEqual(result["status"], "running")
        self.prepare.assert_called_once_with()
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual(self.command.call_args_list[0].args[2], self.command.call_args_list[1].args[2])
        self.backup.assert_called_once()

    def test_remote_error_prevents_agent_preparation_and_backup(self):
        self.command.return_value = (0, b'{"error":"Private manifest required."}')
        with self.assertRaisesRegex(ValueError, "Private manifest required"):
            self.install()
        self.prepare.assert_not_called()
        self.backup.assert_not_called()

    def test_invalid_or_unrelated_remote_reports_cannot_claim_a_successful_installation(self):
        valid = json.loads(self.receipt()[1])
        for report in ([], {}, {"status": "running", "blockers": []}, {**valid, "status": []},
                       {**valid, "device": "another-host"}, {**valid, "topology": "pangolin-primary"},
                       {**valid, "stack": "authentik"}, {**valid, "blockers": "invalid"},
                       {key: value for key, value in valid.items() if key != "blockers"}):
            with self.subTest(report=report):
                self.command.return_value = (0, json.dumps(report).encode())
                with self.assertRaisesRegex(ValueError, "invalid.*topology"):
                    self.install()
        self.prepare.assert_not_called()
        self.backup.assert_not_called()

    def test_inconsistent_success_status_never_triggers_a_backup(self):
        for options, status in (({"stage_only": True}, "running"), ({"apply": False}, "staged"), ({}, "preview")):
            with self.subTest(options=options, status=status):
                self.command.return_value = self.receipt(status=status)
                with self.assertRaisesRegex(ValueError, "invalid.*topology"):
                    self.install(**options)
        self.backup.assert_not_called()
