import io
import json
import runpy
import subprocess
import unittest
from base64 import b64encode
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import PROFILE, Inventory
from onboardrr.portabase import (
    Portabase,
    available_projects,
    catalog_actions,
    configured_portabase,
    create_project,
)
from onboardrr.portabase import sync as sync_portabase
from onboardrr.remote import portabase_sync
from onboardrr.remote.portabase_sync import discover, project_hints, sync
from onboardrr.storage import connect
from onboardrr.tui import command_args


def container(name, image, *, running=True, networks=("main",), env=(), labels=None):
    return {
        "Id": name, "Name": "/" + name,
        "Config": {"Image": image, "Env": env, "Labels": labels or {}},
        "State": {"Running": running},
        "NetworkSettings": {"Networks": {network: {} for network in networks}},
    }


class PortabaseTest(unittest.TestCase):
    @patch.dict("os.environ", {"PORTABASE_API_KEY": "fixture"}, clear=True)
    def test_api_calls_require_a_matching_controller_origin_even_on_preview(self):
        device = {"name": "lab", "id": "lab", "profile": PROFILE}
        report = {"origin": "https://agent.example", "agent_id": str(UUID(int=1)), "project_hints": {}}
        with (
            TemporaryDirectory() as directory,
            patch("onboardrr.portabase.ssh.load_public_key"),
            patch("onboardrr.portabase.ssh.agent_identity"),
            patch("onboardrr.portabase.ssh.connect"),
            patch("onboardrr.portabase.agent_report", return_value=report) as probe,
            patch("onboardrr.portabase.configured_openbao", return_value=None),
            patch("onboardrr.portabase.JsonService.request") as request,
        ):
            for url in ("", "https://trusted.example", "https://agent.example:8443", "http://agent.example",
                        "https://agent.example:0", "https://agent.example\n"):
                for apply in (False, True):
                    with self.subTest(url=url, apply=apply), patch.dict("os.environ", {"ONBOARDRR_PORTABASE_URL": url}):
                        with self.assertRaisesRegex(ValueError, "portabase_url|Portabase"):
                            sync_portabase(Path(directory) / "inventory", device, Path("key"), Path("hosts"),
                                           apply=apply, purge=True)
                        request.assert_not_called()
                        self.assertFalse(probe.call_args.kwargs.get("apply"))

    @patch.dict("os.environ", {}, clear=True)
    def test_api_uses_the_openbao_origin_and_accepts_explicit_https_port(self):
        device = {"name": "lab", "id": "lab", "profile": PROFILE}
        report = {"origin": "https://PORTABASE.example:443/", "agent_id": str(UUID(int=1)),
                  "project_hints": {}, "managed": [], "retired": {}}
        with (
            TemporaryDirectory() as directory,
            patch("onboardrr.portabase.ssh.load_public_key"),
            patch("onboardrr.portabase.ssh.agent_identity"),
            patch("onboardrr.portabase.ssh.connect"),
            patch("onboardrr.portabase.agent_report", return_value=report),
            patch("onboardrr.portabase.configured_openbao") as bao,
            patch("onboardrr.portabase.JsonService.request", autospec=True, return_value={"data": []}) as request,
        ):
            bao.return_value.fields_with_version.return_value = ({"url": "https://portabase.example",
                                                                  "api_token": "fixture"}, 1)
            sync_portabase(Path(directory) / "inventory", device, Path("key"), Path("hosts"), apply=False, purge=True)
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0].host, "portabase.example")
            self.assertIsNone(request.call_args.args[0].port)

    def test_discovers_without_deleting_stopped_or_unreachable_sources(self):
        agent = container("portabase-agent", "portabase/agent:1.26.3")
        postgres = container("sample-db", "registry.example:5000/library/postgres:17",
                             env=["POSTGRES_USER=owner", "POSTGRES_PASSWORD=fixture", "POSTGRES_DB=app"],
                             labels={"com.docker.compose.project": "sample", "com.docker.compose.service": "db"})
        redis = container("cache", "valkey/valkey:8", running=False)
        unavailable = container("unavailable", "mysql:8", networks=("elsewhere",),
                                env=["MYSQL_DATABASE=app", "MYSQL_USER=user", "MYSQL_PASSWORD=fixture"])
        targets, known, skipped = discover([agent, postgres, redis, unavailable], agent)
        self.assertEqual(set(targets), {"sample/db"})
        self.assertEqual(targets["sample/db"]["type"], "postgresql")
        self.assertEqual(known, {"portabase-agent", "sample/db", "cache", "unavailable"})
        self.assertEqual({entry["container"] for entry in skipped}, {"cache", "unavailable"})

    def test_file_apply_and_retirement_preserve_manual_sources_and_ids(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            config = folder / "config.json"
            manual = {"generated_id": "manual", "type": "mysql", "host": "external", "database": "app"}
            config.write_text(json.dumps({"databases": [manual]}))
            edge = json.dumps({"agentId": "00000000-0000-4000-8000-000000000001",
                               "serverUrl": "https://portabase.example", "masterKeyB64": "fixture-edge-key"})
            agent = container("portabase-agent", "portabase/agent:1.26.3", env=["EDGE_KEY=" + edge])
            agent["Mounts"] = [{"Source": str(folder), "Destination": "/config", "Type": "bind"}]
            database = container("app-postgres", "postgres:17",
                                 env=["POSTGRES_USER=owner", "POSTGRES_PASSWORD=fixture", "POSTGRES_DB=app"],
                                 labels={"com.docker.compose.project": "app", "com.docker.compose.service": "db"})
            agent["Id"], database["Id"] = "agent", "database"
            snapshot = ["agent database", json.dumps([agent, database]), "agent database"]
            with (
                patch("onboardrr.remote.portabase_sync.docker", side_effect=snapshot[:2]),
                self.assertRaisesRegex(ValueError, "dashboard changed"),
            ):
                sync({"apply": True, "expected": {"agent_id": str(UUID(int=2)), "origin": "https://other.example"}})
            with patch("onboardrr.remote.portabase_sync.docker", side_effect=snapshot[:2]):
                preview = sync({"apply": False})
            self.assertEqual(preview["added"], ["app-postgres"])
            self.assertNotIn("fixture", json.dumps(preview))
            self.assertEqual(list(folder.iterdir()), [config])
            with (
                patch("onboardrr.remote.portabase_sync.docker", side_effect=[
                    *snapshot, subprocess.CalledProcessError(1, "docker"), "agent",
                ]),
                self.assertRaisesRegex(ValueError, "previous configuration was restored"),
            ):
                sync({"apply": True})
            self.assertEqual(json.loads(config.read_text())["databases"], [manual])
            with patch("onboardrr.remote.portabase_sync.docker", side_effect=[*snapshot, "agent", "true"]):
                applied = sync({"apply": True})
            database_id, = applied["managed"]
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            with patch("onboardrr.remote.portabase_sync.docker", side_effect=snapshot):
                self.assertEqual(sync({"apply": True})["updated"], [])
            stopped = {**database, "State": {"Running": False}}
            with patch("onboardrr.remote.portabase_sync.docker", side_effect=["agent database", json.dumps([agent, stopped])]):
                self.assertFalse(sync({"apply": False})["retired"])
            with patch("onboardrr.remote.portabase_sync.docker", side_effect=[
                "agent", json.dumps([agent]), "agent", "agent", "true",
            ]):
                removed = sync({"apply": True})
            self.assertEqual(removed["retired"], {"app/db": database_id})
            self.assertEqual(json.loads(config.read_text())["databases"], [manual])

    @patch.dict("os.environ", {"PORTABASE_API_KEY": "fixture"}, clear=True)
    def test_public_api_accepts_an_explicit_environment_token(self):
        with patch("onboardrr.portabase.configured_openbao") as bao:
            api = configured_portabase("https://portabase.example")
        self.assertEqual(api.headers["x-api-key"], "fixture")
        bao.assert_not_called()

    @patch.dict("os.environ", {"PORTABASE_API_KEY": "invalid\nfixture"}, clear=True)
    def test_invalid_token_is_rejected_without_echoing_its_value(self):
        with self.assertRaisesRegex(ValueError, "valid Portabase API token") as error:
            configured_portabase("https://backup.example")
        self.assertNotIn("fixture", str(error.exception))

    @patch.dict("os.environ", {}, clear=True)
    def test_public_api_accepts_only_a_private_controller_token_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "portabase.token"
            path.write_text("fixture\n")
            with patch.dict("os.environ", {"ONBOARDRR_PORTABASE_API_TOKEN_FILE": str(path)}):
                path.chmod(0o640)
                with self.assertRaisesRegex(ValueError, "Portabase token must be a private file"):
                    configured_portabase("https://portabase.example")
                path.chmod(0o600)
                self.assertEqual(configured_portabase("https://portabase.example").headers["x-api-key"], "fixture")

    def test_projects_follow_compose_then_existing_application_then_stack(self):
        def identifier(number):
            return str(UUID(int=number))

        stacks = {
            "authentik-postgres": ("authentik", "authentik"),
            "authentik-valkey": ("authentik", "authentik"),
            "komodo-mongo": ("komodo", "komodo"),
            "komodo-postgres": ("komodo", "komodo"),
            "plane-valkey": ("projects", "track"),
            "jobs-postgres": ("", "track"),
            "missing-mysql": ("unknown", "unknown"),
            "ambiguous-postgres": ("duplicates", "unknown"),
            "existing-mysql": ("projects", "track"),
        }
        sources = {name: identifier(index) for index, name in enumerate(stacks, 1)}
        containers = [
            container(name, "postgres", running=name != "komodo-mongo",
                      labels={"docker.stack": stack, "com.docker.compose.project": compose})
            for name, (stack, compose) in stacks.items()
        ]
        hints = project_hints({"databases": [
            {"generated_id": source, "host": name} for name, source in sources.items()
        ]}, containers)
        names = {identifier(10): "auth", identifier(11): "monitoring", identifier(12): "projects",
                 identifier(13): "track", identifier(14): "duplicates", identifier(15): "Duplicates"}
        linked = {"authentik-postgres": identifier(10), "komodo-mongo": identifier(11),
                  "existing-mysql": identifier(13)}
        agent, organization = identifier(16), identifier(17)
        rows = [{"id": identifier(index), "agentDatabaseId": source, "agentId": agent,
                 "projectId": linked.get(name)} for index, (name, source) in enumerate(sources.items(), 20)]
        api = Mock()
        api.rows.side_effect = {"/databases": rows, "/organizations": [{"id": organization}],
                                f"/organizations/{organization}/projects": [
                                    {"id": project, "name": name} for project, name in names.items()
                                ]}.__getitem__
        report = {"managed": [source for name, source in sources.items() if name != "jobs-postgres"],
                  "retired": {}, "agent_id": agent, "project_hints": hints}
        preview = catalog_actions(api, report, project=None, purge=False, apply=False)
        api.request.assert_not_called()
        self.assertEqual(preview["projects_unmatched"], ["ambiguous-postgres", "missing-mysql"])
        self.assertEqual({item["source"]: item["project"] for item in preview["project_assignments"]}, {
            "authentik-valkey": "auth", "komodo-postgres": "monitoring", "plane-valkey": "track",
            "jobs-postgres": "track",
        })
        result = catalog_actions(api, report, project=None, purge=False, apply=True)
        self.assertEqual(result["projects_linked"], 4)
        self.assertEqual(api.request.call_count, 4)
        api.request.assert_any_call("PATCH", f"/databases/{identifier(24)}", {"projectId": identifier(13)})
        self.assertNotIn(f"/databases/{identifier(28)}", [call.args[1] for call in api.request.call_args_list])

    @patch("onboardrr.portabase.sleep")
    def test_apply_waits_for_new_source_to_register(self, sleep_mock):
        api = Mock()
        agent, identifier, source, project = (str(UUID(int=number)) for number in range(1, 5))
        row = {"id": source, "agentDatabaseId": identifier, "agentId": agent}
        report = {"managed": [identifier], "retired": {}, "agent_id": agent, "added": ["app-postgres"]}
        api.rows.side_effect = [[], [row]]
        result = catalog_actions(api, report, project=project, purge=False, apply=True)
        self.assertEqual(result["projects_linked"], 1)
        self.assertEqual(result["awaiting_agent_report"], 0)
        sleep_mock.assert_called_once()
        api.request.assert_called_once_with("PATCH", f"/databases/{source}", {"projectId": project})

    def project_policy_fixture(self):
        agent, organization, reference, target, source, database, storage, notification = (
            str(UUID(int=number)) for number in range(1, 9)
        )
        org = f"/organizations/{organization}"
        target_path = f"/projects/{target}"
        report = {
            "agent_id": agent, "managed": [source], "retired": {},
            "project_hints": {source: {"container": "service-db", "application": "service",
                                      "compose": "new-stack", "stack": "medias"}},
        }
        database_row = {"id": database, "agentDatabaseId": source, "agentId": agent, "projectId": None}
        policy_row = {"backupPolicy": "0 0 * * *", "retentionPolicy": {
            "type": "gfs", "count": 7, "days": 30, "gfsHourly": 24, "gfsDaily": 7,
            "gfsWeekly": 4, "gfsMonthly": 12, "gfsYearly": 3,
        }}
        storage_policy = {"storageChannelId": storage, "enabled": True}
        alert_policy = {"notificationChannelId": notification, "enabled": True, "eventKinds": ["error_backup"]}
        rows = {"/databases": [database_row], "/organizations": [{"id": organization}],
                org + "/agents": [{"id": agent}], org + "/projects": [{"id": reference, "name": "medias"}],
                org + "/storage-channels": [{"id": storage}], org + "/notification-channels": [{"id": notification}]}
        for path in (f"/projects/{reference}", target_path):
            rows[path + "/storage-policy"] = [storage_policy]
            rows[path + "/alert-policy"] = [alert_policy]
        api = Mock()
        api.rows.side_effect = rows.__getitem__
        api.resource.side_effect = lambda method, path, data=None: (
            {"id": target, "name": "new-stack", "organizationId": organization} if method == "POST" else policy_row
        )
        return api, rows, report, org, target_path, f"/databases/{database}", target

    def test_creates_and_verifies_project_policies_before_linking(self):
        api, rows, report, org, target_path, database_path, target = self.project_policy_fixture()
        preview = catalog_actions(api, report, project=None, purge=False, apply=False, policy_project="medias")
        self.assertEqual(preview["projects_to_create"], ["new-stack"])
        self.assertEqual(preview["project_assignments"], [{"source": "service-db", "project": "new-stack"}])
        api.request.assert_not_called()
        self.assertTrue(all(call.args[0] == "GET" for call in api.resource.call_args_list))

        api.reset_mock()
        result = catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        self.assertEqual(result["projects_created"], ["new-stack"])
        self.assertEqual(result["projects_linked"], 1)
        api.resource.assert_any_call("POST", org + "/projects", {"name": "new-stack"})
        policy_writes = [call.args[:2] for call in api.request.call_args_list]
        self.assertEqual(policy_writes, [("PUT", target_path + f"/{name}-policy")
                                        for name in ("storage", "alert", "backup", "retention")]
                         + [("PATCH", database_path)])
        self.assertEqual(api.request.call_args.args[2], {"projectId": target})
        trace = [call.args[:2] for call in api.mock_calls if call[0] in {"resource", "request"}]
        self.assertLess(trace.index(("GET", target_path)), trace.index(("PATCH", database_path)))

        rows[org + "/projects"].append({"id": target, "name": "new-stack"})
        rows["/databases"][0]["projectId"] = target
        api.reset_mock()
        repeat = catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        self.assertFalse(repeat["projects_created"] or repeat["projects_linked"])
        api.resource.assert_not_called()
        api.request.assert_not_called()

    def test_missing_optional_alerts_preserve_an_empty_notification_policy(self):
        api, rows, report, org, target, _, _ = self.project_policy_fixture()
        for path in rows:
            if path.endswith("/alert-policy"):
                rows[path] = []
        del rows[org + "/notification-channels"]
        result = catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        api.request.assert_any_call("PUT", target + "/alert-policy", {"policies": []})
        self.assertEqual(result["projects_linked"], 1)

    def test_project_policy_preflight_rejects_unavailable_storage(self):
        api, rows, report, org, _, _, _ = self.project_policy_fixture()
        rows[org + "/storage-channels"] = []
        with self.assertRaisesRegex(ValueError, "storage channels available"):
            catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        self.assertTrue(all(call.args[0] == "GET" for call in api.resource.call_args_list))
        api.request.assert_not_called()

    def test_failed_project_policy_archives_only_new_empty_project(self):
        api, _, report, _, target_path, _, _ = self.project_policy_fixture()
        api.request.side_effect = [None, HttpStatusError("Portabase", "save alerts", 422), None]
        with self.assertRaisesRegex(ValueError, "Could not configure backup policies"):
            catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        api.request.assert_called_with("DELETE", target_path)
        self.assertFalse(any(call.args[0] == "PATCH" for call in api.request.call_args_list))

    def test_template_requires_a_unique_active_project_in_the_agent_organization(self):
        for scenario, reason in (("duplicates", "unique"), ("archived-agent", "organization"),
                                 ("missing-retention", "retention")):
            api, rows, report, org, _, _, _ = self.project_policy_fixture()
            if scenario == "duplicates":
                rows[org + "/projects"].append({"name": "Medias", "id": str(UUID(int=99))})
            elif scenario == "archived-agent":
                rows[org + "/agents"][0]["isArchived"] = True
            else:
                api.resource.side_effect = None
                api.resource.return_value = {"backupPolicy": "0 0 * * *"}
            with self.subTest(scenario=scenario), self.assertRaisesRegex(ValueError, reason):
                catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
            api.request.assert_not_called()
            self.assertTrue(all(call.args[0] == "GET" for call in api.resource.call_args_list))

    def test_policy_mismatch_preserves_project_if_a_database_was_linked_concurrently(self):
        api, rows, report, _, path, _, identifier = self.project_policy_fixture()
        rows[path + "/alert-policy"] = []

        def link_after_creation(method, endpoint, data):
            if endpoint.endswith("/retention-policy"):
                rows["/databases"].append({"projectId": identifier})

        api.request.side_effect = link_after_creation
        with self.assertRaisesRegex(ValueError, "complete backup policy"):
            catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        self.assertTrue(all(call.args[0] == "PUT" for call in api.request.call_args_list))

    def test_failed_template_cleanup_requests_review_before_retry(self):
        api, _, report, _, target_path, _, _ = self.project_policy_fixture()
        api.request.side_effect = [OSError("write failed"), OSError("cleanup failed")]
        with self.assertRaisesRegex(ValueError, "Check the project before retrying"):
            catalog_actions(api, report, project=None, purge=False, apply=True, policy_project="medias")
        api.request.assert_called_with("DELETE", target_path)

    def test_project_catalog_excludes_archived_rows_and_creation_requires_matching_organization(self):
        primary, project, other = (str(UUID(int=number)) for number in range(1, 4))
        api = Portabase("https://backup.example", "fixture")
        with patch.object(api.service, "request", side_effect=[
            {"data": [{"id": primary}]},
            {"data": [{"name": "active", "id": project}, {"name": "old", "isArchived": True},
                      {"name": "deleted", "deletedAt": "yesterday"}, {"name": ""}]},
            {"data": {"name": "archive", "id": project, "organizationId": other}},
            {"data": []}, {"data": [None]},
        ]) as request:
            self.assertEqual(available_projects(api), {project: "active"})
            with self.assertRaisesRegex(ValueError, "organization"):
                create_project(api, primary, "archive", {"storage": {}})
            with self.assertRaisesRegex(ValueError, "invalid resource"):
                create_project(api, primary, "archive", {"storage": {}})
            with self.assertRaisesRegex(ValueError, "invalid resource list"):
                available_projects(api)
            self.assertTrue(all(call.args[0] in {"GET", "POST"} for call in request.call_args_list))

    def test_api_cleanup_respects_scope_opt_in_and_active_jobs(self):
        api = Mock()
        agent = "00000000-0000-4000-8000-000000000001"
        identifier = "00000000-0000-4000-8000-000000000002"
        source = "00000000-0000-4000-8000-000000000003"
        backup = "00000000-0000-4000-8000-000000000004"
        report = {"agent_id": agent, "managed": [], "retired": {"app/db": identifier}}
        owned = {"id": source, "agentDatabaseId": identifier, "agentId": agent, "projectId": "project"}
        api.rows.side_effect = [[owned]]
        catalog_actions(api, report, project=None, purge=False, apply=True)
        api.request.assert_not_called()
        api.rows.side_effect = [[{**owned, "agentId": "another-agent"}]]
        self.assertEqual(catalog_actions(api, report, project=None, purge=True, apply=True)["backups_deleted"], 0)
        api.request.assert_not_called()
        api.rows.side_effect = [[owned], [{"id": backup, "status": "ongoing"}]]
        self.assertEqual(catalog_actions(api, report, project=None, purge=True, apply=True)["backup_jobs_active"], ["app/db"])
        api.request.assert_not_called()
        api.rows.side_effect = [[owned], [{"id": backup, "status": "success"}]]
        self.assertEqual(catalog_actions(api, report, project=None, purge=True, apply=True)["backups_deleted"], 1)
        api.request.assert_called_once_with("DELETE", f"/databases/{source}/backup/{backup}")

    def test_tui_action_is_a_preview_until_explicitly_applied(self):
        host = {"name": "zero", "profile": "server"}
        options = command_args("portabase-sync", host, "--purge-backups", public_key="id.pub")
        self.assertEqual(options, ["portabase-sync", "zero", "--public-key", "id.pub", "--purge-backups"])
        self.assertIn("--apply", command_args("portabase-sync", host, "", public_key="id.pub", apply=True))


class PortabaseAgentRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.folder / "config.json"
        self.index = self.folder / ".onboardrr-databases.json"
        self.agent_id, self.source_id = str(UUID(int=1)), str(UUID(int=2))
        edge = json.dumps({"agentId": self.agent_id, "serverUrl": "https://backup.example"})
        self.agent = container("agent", "portabase/agent:1.26.3", env=["EDGE_KEY=" + edge])
        self.agent["Mounts"] = [{"Source": str(self.folder), "Destination": "/config", "Type": "bind"}]
        self.db = container("app-db", "postgres:17", env=["POSTGRES_DB=app", "POSTGRES_PASSWORD=fixture"],
                            labels={"com.docker.compose.project": "app", "com.docker.compose.service": "db"})
        self.entry = {"name": "app-db", "type": "postgresql", "database": "app"}
        self.index.write_text(json.dumps({"app/db": {**self.entry, "id": self.source_id}}))
        self.config.write_text(json.dumps({"databases": [
            {**self.entry, "host": "app-db", "generated_id": self.source_id, "username": "postgres",
             "password": "prior-fixture", "port": 5432},
        ]}))
        self.docker = self.enterContext(patch("onboardrr.remote.portabase_sync.docker"))

    def snapshot(self, *databases):
        rows = [self.agent, *databases]
        ids = " ".join(row["Id"] for row in rows)
        return [ids, json.dumps(rows), ids]

    @patch.dict("os.environ", {"DOCKER_CONTEXT": "other-engine"}, clear=True)
    def test_remote_preview_pins_local_docker_and_returns_only_public_status(self):
        edge = self.agent["Config"]["Env"][0].split("=", 1)[1]
        encoded = b64encode(edge.encode()).decode()
        self.agent["Config"]["Env"] = ["EDGE_KEY=" + encoded]
        before = self.config.read_bytes()
        for replies, expected in (
            (self.snapshot(self.db)[:2], "updated"),
            ([""], "No containers"),
            (["agent", "not-json-fixture"], "Invalid Portabase"),
            ([subprocess.CalledProcessError(1, ["docker", "fixture"])], "Could not inspect Docker"),
        ):
            with (
                self.subTest(expected=expected),
                patch("subprocess.check_output", side_effect=replies) as docker,
                patch("sys.stdin", io.StringIO('{"apply": false}')),
                redirect_stdout(io.StringIO()) as output,
            ):
                runpy.run_path(portabase_sync.__file__, run_name="__main__")
                result = json.loads(output.getvalue())
                if expected == "updated":
                    self.assertEqual(result["updated"], ["app-db"])
                    self.assertEqual(result["agent_id"], self.agent_id)
                else:
                    self.assertIn(expected, result["error"])
                self.assertNotIn("fixture", output.getvalue())
                self.assertNotIn(encoded, output.getvalue())
                for call in docker.call_args_list:
                    self.assertEqual(call.args[0][:3], ["docker", "--host", "unix:///var/run/docker.sock"])
                    self.assertNotIn("DOCKER_CONTEXT", call.kwargs["env"])
        self.assertEqual(self.config.read_bytes(), before)

    def test_only_one_running_agent_with_a_valid_identity_can_change_sources(self):
        for rows in ((self.db,), (self.agent, {**self.agent, "Id": "other"})):
            self.docker.side_effect = [" ".join(row["Id"] for row in rows), json.dumps(rows)]
            with self.assertRaisesRegex(ValueError, "single running"):
                sync({"apply": True})
        for identity in ({"agentId": self.agent_id, "serverUrl": None},
                         {"agentId": self.agent_id, "serverUrl": ""},
                         {"agentId": 123, "serverUrl": "https://backup.example"}):
            self.agent["Config"]["Env"] = ["EDGE_KEY=" + json.dumps(identity)]
            self.docker.side_effect = [*self.snapshot(), "agent", "true"]
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, "invalid Edge Key"):
                sync({"apply": True})
        self.assertNotIn("restart", [call.args[0] for call in self.docker.call_args_list])

    def test_configuration_requires_one_safe_bind_mount(self):
        mount, = self.agent["Mounts"]
        for mounts in ([], [mount, mount], [{**mount, "Type": "volume"}], [{**mount, "Source": "relative"}]):
            self.agent["Mounts"] = mounts
            self.docker.side_effect = self.snapshot()
            with self.subTest(mounts=mounts), self.assertRaisesRegex(ValueError, "Mount the Portabase"):
                sync({"apply": True})
        self.agent["Mounts"] = [mount]
        self.folder.chmod(0o770)
        self.docker.side_effect = self.snapshot()
        with self.assertRaisesRegex(ValueError, "operator-owned"):
            sync({"apply": True})

    def test_retirement_can_be_retried_without_restarting_then_rediscovered_with_the_same_id(self):
        self.docker.side_effect = [*self.snapshot(), "agent", "true"]
        first = sync({"apply": True})
        self.assertEqual(first["removed"], ["app-db"])
        self.docker.side_effect = self.snapshot()
        again = sync({"apply": True})
        self.assertEqual(again["removed"], [])
        self.assertEqual(again["retired"], {"app/db": self.source_id})
        self.docker.side_effect = [*self.snapshot(self.db), "agent", "true"]
        recovered = sync({"apply": True})
        self.assertFalse(recovered["retired"])
        self.assertEqual(recovered["added"], ["app-db"])
        self.assertEqual(recovered["managed"], [self.source_id])

    def test_unrepresentable_container_name_preserves_known_compose_database(self):
        renamed = {**self.db, "Name": "/" + "a" * 129}
        self.docker.side_effect = [*self.snapshot(renamed), "agent", "true"]
        before = self.config.read_bytes()
        report = sync({"apply": True})
        self.assertFalse(report["retired"] or report["removed"])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(report["managed"], [self.source_id])
        self.assertEqual(len(report["skipped"]), 1)

    def test_inconsistent_inspect_results_cannot_retire_a_database_even_if_counts_match(self):
        ids = self.snapshot(self.db)[0]
        before = self.config.read_bytes()
        for listing, rows in ((ids, [self.agent, container("other", "example/service")]),
                              (ids, [self.agent, {"Id": []}]), ("agent agent", [self.agent, self.agent])):
            self.docker.reset_mock()
            self.docker.side_effect = [listing, json.dumps(rows)]
            with self.subTest(listing=listing), self.assertRaisesRegex(ValueError, "inventory changed"):
                sync({"apply": True})
            self.assertEqual(self.config.read_bytes(), before)
            self.assertEqual(self.docker.call_count, 2)

    def test_retirement_refuses_to_delete_a_database_reassigned_under_an_old_generated_id(self):
        document = json.loads(self.config.read_text())
        document["databases"][0].update(host="manual-db", database="unrelated")
        self.config.write_text(json.dumps(document))
        self.docker.side_effect = [*self.snapshot(), "agent", "true"]
        with self.assertRaisesRegex(ValueError, "identity|changed|inventory"):
            sync({"apply": True})
        self.assertEqual(json.loads(self.config.read_text()), document)
        self.assertNotIn("restart", [call.args[0] for call in self.docker.call_args_list])

    def test_password_rotation_rolls_back_after_an_unhealthy_restart_then_reuses_the_id(self):
        before = self.config.read_bytes()
        self.docker.side_effect = [*self.snapshot(self.db), "agent", "false", OSError("fixture")]
        with self.assertRaisesRegex(ValueError, "Restart the agent"):
            sync({"apply": True})
        self.assertEqual(json.loads(self.config.read_text()), json.loads(before))
        self.docker.side_effect = [*self.snapshot(self.db), "agent", "true"]
        result = sync({"apply": True})
        self.assertEqual(result["updated"], ["app-db"])
        self.assertEqual(result["managed"], [self.source_id])
        self.assertNotIn("fixture", json.dumps(result))
        self.docker.side_effect = self.snapshot(self.db)
        self.assertEqual(sync({"apply": True})["updated"], [])

    def test_new_database_identity_and_ambiguous_replicas_preserve_the_old_source(self):
        other = {**self.db, "Id": "replica", "Name": "/replica"}
        for rows, reason in (((self.db, other), "Several containers"), ((self.db,), "database identity")):
            if len(rows) == 1:
                self.db["Config"]["Env"][0] = "POSTGRES_DB=unrelated"
            before = self.config.read_bytes()
            self.docker.side_effect = self.snapshot(*rows)
            report = sync({"apply": True})
            self.assertIn(reason, report["skipped"][0]["reason"])
            self.assertFalse(report["retired"])
            self.assertEqual(self.config.read_bytes(), before)

    @patch.dict("os.environ", {}, clear=True)
    def test_controller_preserves_dashboard_sources_without_requiring_api_access(self):
        database = self.folder / "inventory.db"
        device = Inventory(database).add("lab", "192.0.2.1", "operator", 22, PROFILE)
        with connect(database, write=True) as connection:
            connection.execute(
                "INSERT INTO portabase_dashboard_sources (device_id,origin,agent_id,source,generated_id,name) "
                "VALUES (?,?,?,?,?,?)",
                (device["id"], "https://backup.example", self.agent_id, "app/db", self.source_id, "app-db"),
            )
        self.index.unlink()
        self.config.unlink()
        self.docker.side_effect = self.snapshot(self.db)[:2] + self.snapshot(self.db)

        def remote(_client, _script, payload, **_kwargs):
            return json.dumps(sync(json.loads(payload)))

        with (
            patch("onboardrr.portabase.ssh.load_public_key"),
            patch("onboardrr.portabase.ssh.agent_identity"),
            patch("onboardrr.portabase.ssh.connect"),
            patch("onboardrr.portabase.ssh.script", side_effect=remote),
            patch("onboardrr.portabase.configured_portabase") as api,
        ):
            report = sync_portabase(database, device, Path("key"), Path("hosts"), apply=True, purge=False)
        self.assertIn("dashboard", report["skipped"][0]["reason"])
        self.assertFalse(report["added"] or self.config.exists() or self.index.exists())
        self.assertNotIn("project_assignment_status", report)
        api.assert_not_called()

    def test_dashboard_and_manual_cluster_assignments_prevent_duplicate_sources(self):
        self.index.unlink()
        self.config.write_text(json.dumps({"databases": [
            {"generated_id": self.source_id, "host": "APP-DB.", "type": "postgresql-cluster"},
        ]}))
        for mapping, reason in (({}, "manual source"), ({self.agent_id: ["app/db"]}, "dashboard")):
            self.docker.side_effect = self.snapshot(self.db)
            report = sync({"apply": True, "dashboard_sources": mapping})
            self.assertFalse(report["managed"] or report["added"])
            self.assertIn(reason, report["skipped"][0]["reason"])
            self.assertFalse(self.index.exists())

    def test_conflicting_inventory_or_concurrent_edit_never_restarts_the_agent(self):
        snapshot = self.snapshot(self.db)
        for replies in ([""], ["agent", "[]"], [*snapshot[:2], "agent"]):
            self.docker.side_effect = replies
            with self.assertRaisesRegex(ValueError, "No containers|inventory changed"):
                sync({"apply": True})
        before = self.index.read_bytes()
        replacement = {"databases": [], "operator": "edit"}

        replies = iter(snapshot)

        def edit(*args):
            if args[0] == "ps" and self.docker.call_count == 3:
                self.config.write_text(json.dumps(replacement))
            return next(replies)

        self.docker.reset_mock()
        self.docker.side_effect = edit
        with self.assertRaisesRegex(ValueError, "changed concurrently"):
            sync({"apply": True})
        self.assertEqual(json.loads(self.config.read_text()), replacement)
        self.assertEqual(self.index.read_bytes(), before)
        self.assertNotIn("restart", [call.args[0] for call in self.docker.call_args_list])

    def test_failed_rename_restores_both_files_then_reuses_the_original_source_id(self):
        before = {path: json.loads(path.read_text()) for path in (self.config, self.index)}
        renamed = {**self.db, "Id": "new", "Name": "/renamed"}
        self.docker.side_effect = [*self.snapshot(renamed), OSError("restart failed"), "agent", "true"]
        with self.assertRaisesRegex(ValueError, "restored"):
            sync({"apply": True})
        self.assertEqual({path: json.loads(path.read_text()) for path in before}, before)
        self.docker.side_effect = [*self.snapshot(renamed), "agent", "true"]
        result = sync({"apply": True})
        self.assertEqual(result["updated"], ["renamed"])
        self.assertEqual(result["managed"], [self.source_id])
        self.assertEqual(json.loads(self.index.read_text())["app/db"]["name"], "renamed")
        self.assertEqual(json.loads(self.config.read_text())["databases"][0]["host"], "renamed")

    def test_concurrent_operator_edits_during_failed_restart_are_never_overwritten(self):
        renamed = {**self.db, "Id": "new", "Name": "/renamed"}
        replies = iter(self.snapshot(renamed))
        replacement = {"databases": [], "operator": "edit"}

        def edit_on_restart(*args):
            if args[0] == "restart":
                self.config.write_text(json.dumps(replacement))
                self.index.write_text("{}")
                raise OSError("restart failed")
            return next(replies)

        self.docker.side_effect = edit_on_restart
        with self.assertRaisesRegex(ValueError, "changed|concurrent|review"):
            sync({"apply": True})
        self.assertEqual(json.loads(self.config.read_text()), replacement)
        self.assertEqual(json.loads(self.index.read_text()), {})
        self.assertEqual(sum(call.args[0] == "restart" for call in self.docker.call_args_list), 1)

    def test_failed_configuration_write_reverts_only_the_unchanged_new_index(self):
        renamed = {**self.db, "Id": "new", "Name": "/renamed"}
        original = json.loads(self.index.read_text())
        before = self.config.read_bytes()
        replace = Path.replace

        def fail_write(path, target):
            if target == self.config:
                if operator_edit:
                    self.index.write_text("{}")
                raise OSError("no space")
            return replace(path, target)

        for operator_edit in (False, True):
            self.docker.side_effect = self.snapshot(renamed)
            with (
                self.subTest(operator_edit=operator_edit),
                patch.object(Path, "replace", fail_write),
                self.assertRaisesRegex(OSError, "no space"),
            ):
                sync({"apply": True})
            self.assertEqual(json.loads(self.index.read_text()), {} if operator_edit else original)
            self.assertEqual(self.config.read_bytes(), before)
            self.assertEqual(set(self.folder.iterdir()), {self.config, self.index})

    def test_invalid_source_inventory_or_duplicate_ids_fail_before_mutation(self):
        state = json.loads(self.index.read_text())
        entry = json.loads(self.config.read_text())["databases"][0]
        for inventory, document in (
            ([], {"databases": []}), ({**state, "other/db": state["app/db"]}, {"databases": []}),
            (state, {}), (state, {"databases": [{}]}), (state, {"databases": [entry, entry]}),
        ):
            self.index.write_text(json.dumps(inventory))
            self.config.write_text(json.dumps(document))
            self.docker.side_effect = self.snapshot()
            with self.assertRaisesRegex(ValueError, "inventory|configuration|database"):
                sync({"apply": True})
            self.assertEqual(json.loads(self.config.read_text()), document)
            self.assertEqual(json.loads(self.index.read_text()), inventory)

    def test_agent_configuration_cannot_redirect_updates_or_expose_databases(self):
        self.agent["Config"]["Env"].append("DATABASES_CONFIG_FILE=dashboard_databases.json")
        self.docker.side_effect = self.snapshot()
        with self.assertRaisesRegex(ValueError, "JSON configuration"):
            sync({"apply": True})
        self.agent["Config"]["Env"].pop()
        self.agent["Config"]["User"] = "other-user"
        self.docker.side_effect = self.snapshot()
        with self.assertRaisesRegex(ValueError, "cannot read"):
            sync({"apply": True})
        self.config.unlink()
        self.config.symlink_to(self.index)
        self.docker.side_effect = self.snapshot()
        with self.assertRaisesRegex(ValueError, "regular"):
            sync({"apply": True})
        self.assertTrue(self.config.is_symlink())

    def test_discovery_uses_engine_defaults_and_never_guesses_hidden_credentials(self):
        private_cache = container("private-cache", "redis")
        private_cache["Config"]["Cmd"] = ["redis-server", "--requirepass", "private-fixture"]
        rows = [
            container("pg", "postgres", env=["POSTGRES_USER=owner", "POSTGRES_PASSWORD=fixture"]),
            container("maria", "mariadb", env=["MYSQL_DATABASE=app", "MARIADB_ROOT_PASSWORD=fixture"]),
            container("cache", "valkey/valkey:8"),
            container("ms", "mcr.microsoft.com/mssql/server:2022", env=["MSSQL_SA_PASSWORD=fixture"],
                      labels={"onboardrr.portabase.database": "main", "onboardrr.portabase.port": "1434"}),
            container("other", "example/server:1"),
            private_cache,
            container("unknown", "postgres", env=["POSTGRES_PASSWORD=fixture"]),
            container("hidden", "mysql", env=["MYSQL_DATABASE=app", "MYSQL_PASSWORD_FILE=/run/protected"]),
            container("invalid", "redis", labels={"onboardrr.portabase.port": "65536"}),
        ]
        targets, known, skipped = discover(rows, self.agent)
        self.assertEqual({name: (item["username"], item["database"], item["port"]) for name, item in targets.items()},
                         {"pg": ("owner", "owner", 5432), "maria": ("root", "app", 3306),
                          "cache": ("", "0", 6379), "ms": ("sa", "main", 1434)})
        self.assertEqual({row["container"] for row in skipped}, {"private-cache", "unknown", "hidden", "invalid"})
        self.assertNotIn("fixture", json.dumps(skipped))
        self.assertEqual(len(known), len(rows))


class PortabaseArchiveCleanupTest(unittest.TestCase):
    def setUp(self):
        self.agent, self.source, self.db, self.project, self.first, self.second = (
            str(UUID(int=number)) for number in range(1, 7)
        )
        self.report = {"agent_id": self.agent, "managed": [], "retired": {"app/db": self.source},
                       "project_hints": {}, "origin": "https://backup.example"}
        self.row = {"id": self.db, "agentDatabaseId": self.source, "agentId": self.agent, "projectId": self.project}
        self.archives = [{"id": key, "status": "success"} for key in (self.first, self.second)]
        self.api = Mock()

    def cleanup(self, *, apply=True):
        return catalog_actions(self.api, self.report, project=None, purge=True, apply=apply)

    def test_incomplete_or_conflicting_project_information_does_not_trigger_archive_deletion(self):
        self.api.rows.side_effect = [[{**self.row, "projectId": None}], [self.row, self.row]]
        self.assertEqual(self.cleanup()["backup_cleanup_unavailable"], ["app/db"])
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.cleanup()
        self.api.request.assert_not_called()

    def test_unknown_or_active_job_state_blocks_cleanup_for_the_entire_source(self):
        for status in (None, "", False, "queued", " ONGOING ", "Waiting"):
            with self.subTest(status=status):
                self.api.request.reset_mock()
                self.api.rows.side_effect = [[self.row], [self.archives[0], {"id": self.second, "status": status}]]
                result = self.cleanup()
                self.assertEqual(result["backups_deleted"], 0)
                active = status in (" ONGOING ", "Waiting")
                self.assertEqual(result["backup_jobs_active" if active else "backup_cleanup_unavailable"], ["app/db"])
                self.api.request.assert_not_called()

    def test_cleanup_allows_completed_failed_and_successful_backups(self):
        self.archives[0]["status"] = "failed"
        self.api.rows.side_effect = [[self.row], self.archives]
        self.assertEqual(self.cleanup()["backups_deleted"], 2)
        self.assertEqual(self.api.request.call_count, 2)

    def test_cleanup_resumes_after_partial_failure_and_ignores_only_missing_archives(self):
        self.api.rows.side_effect = [[self.row], self.archives] * 3
        self.assertEqual(self.cleanup(apply=False)["backups_to_delete"], 2)
        self.api.request.assert_not_called()
        self.api.request.side_effect = [None, HttpStatusError("Portabase", "delete", 503),
                                        HttpStatusError("Portabase", "delete", 404), None]
        with self.assertRaises(HttpStatusError):
            self.cleanup()
        self.assertEqual(self.cleanup()["backups_deleted"], 1)
        self.assertEqual([call.args for call in self.api.request.call_args_list],
                         [("DELETE", f"/databases/{self.db}/backup/{key}") for key in (self.first, self.second)] * 2)

    def test_cleanup_validates_the_entire_archive_list_before_deleting_anything(self):
        self.api.rows.side_effect = [[self.row], [*self.archives, {"id": None, "status": "success"}]]
        with self.assertRaisesRegex(ValueError, "invalid resource ID"):
            self.cleanup()
        self.api.request.assert_not_called()

    def test_delayed_registration_does_not_overwrite_an_assignment_made_while_waiting(self):
        report = {**self.report, "managed": [self.source], "added": ["app-db"], "retired": {}}
        self.api.rows.side_effect = [[], [self.row]]
        with patch("onboardrr.portabase.sleep"):
            result = catalog_actions(self.api, report, project=self.second, purge=False, apply=True)
        self.assertEqual(result["projects_linked"], 0)
        self.api.request.assert_not_called()

    def test_agent_registration_timeout_is_visible_and_retry_does_not_require_a_new_discovery(self):
        report = {**self.report, "managed": [self.source], "added": ["app-db"], "retired": {}}
        self.api.rows.side_effect = [[], [], [{**self.row, "projectId": None}]]
        with patch("onboardrr.portabase.monotonic", side_effect=[0, 21]):
            for apply in (False, True):
                result = catalog_actions(self.api, report, project=self.project, purge=False, apply=apply)
                self.assertEqual(result["awaiting_agent_report"], 1)
                self.api.request.assert_not_called()
        report["added"] = []
        result = catalog_actions(self.api, report, project=self.project, purge=False, apply=True)
        self.assertEqual(result["projects_linked"], 1)
        self.api.request.assert_called_once_with("PATCH", f"/databases/{self.db}", {"projectId": self.project})

    @patch.dict("os.environ", {"PORTABASE_API_KEY": "fixture",
                               "ONBOARDRR_PORTABASE_URL": "https://backup.example"}, clear=True)
    def test_sync_rechecks_remote_identity_and_retirement_before_any_archive_deletion(self):
        device = {"name": "lab", "id": "lab", "profile": PROFILE}
        with (
            TemporaryDirectory() as directory,
            patch("onboardrr.portabase.ssh.load_public_key"),
            patch("onboardrr.portabase.ssh.agent_identity"),
            patch("onboardrr.portabase.ssh.connect"),
            patch("onboardrr.portabase.ssh.script") as remote,
            patch("onboardrr.portabase.JsonService.request", return_value={"data": [self.row]}) as request,
        ):
            def apply():
                return sync_portabase(Path(directory) / "inventory", device, Path("key"), Path("hosts"),
                                      apply=True, purge=True, project=self.project)

            for changes, reason in (({"error": "Remote conflict"}, "Remote conflict"),
                                    ({"origin": "https://other.example"}, "dashboard changed"),
                                    ({"retired": {}}, "before backup cleanup")):
                remote.side_effect = [json.dumps(self.report)] * 2 + [json.dumps({**self.report, **changes})]
                with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                    apply()
            self.assertTrue(all(call.args[0] == "GET" for call in request.call_args_list))
            remote.reset_mock()
            remote.side_effect = [json.dumps(self.report)] * 3
            request.side_effect = [{}, {"data": [self.row]}, {"data": [self.row]}, {"data": self.archives}, {}, {}]
            report = apply()
            self.assertEqual(report["backups_deleted"], 2)
            self.assertEqual(report["retired"], ["app/db"])
            self.assertNotIn(self.agent, json.dumps(report))
            calls = [json.loads(call.args[2]) for call in remote.call_args_list]
            self.assertEqual([item["apply"] for item in calls], [False, True, False])
            self.assertEqual(calls[-1]["expected"], {"origin": self.report["origin"], "agent_id": self.agent})

    @patch.dict("os.environ", {}, clear=True)
    def test_optional_project_assignment_failure_is_visible_but_purge_requires_the_token(self):
        device = {"name": "lab", "id": "lab", "profile": PROFILE}
        report = {**self.report, "retired": {}, "managed": [self.source], "project_hints": {self.source: {}}}
        with (
            TemporaryDirectory() as directory,
            patch("onboardrr.portabase.ssh.load_public_key"),
            patch("onboardrr.portabase.ssh.agent_identity"),
            patch("onboardrr.portabase.ssh.connect"),
            patch("onboardrr.portabase.ssh.script", return_value=json.dumps(report)) as remote,
            patch("onboardrr.portabase.configured_openbao") as bao,
            patch("onboardrr.portabase.JsonService.request") as request,
        ):
            bao.return_value.fields_with_version.side_effect = HttpStatusError("OpenBao", "read", 403)
            args = (Path(directory) / "inventory", device, Path("key"), Path("hosts"))
            applied = sync_portabase(*args, apply=True, purge=False)
            self.assertIn("token unavailable", applied["project_assignment_status"])
            remote.reset_mock()
            with self.assertRaises(HttpStatusError):
                sync_portabase(*args, apply=True, purge=True)
            remote.assert_called_once()
            self.assertFalse(json.loads(remote.call_args.args[2])["apply"])
            request.assert_not_called()
