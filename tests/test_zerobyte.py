import json
import os
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr import zerobyte, zerobyte_retirement
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.primary_storage import write_selection
from onboardrr.remote import (
    install_key,
    zerobyte_pull,
    zerobyte_retire,
    zerobyte_sources,
)
from onboardrr.storage import connect

DEVICE = {"name": "fly", "host": "fly.local", "ssh_port": 22}
EXPORTED = {"path": "/home/operator/.config/docker/zerobyte-sources/fly", "sources": ["periphery-data"]}
FRESH = {**EXPORTED, "source_archive_status": "fresh", "source_exported_at": 1700000000}
SETTINGS = {"local_host": "fly", "local_mount": "/docker-local"}
REPO = {"id": "repo", "type": "s3", "name": "Rustfs", "status": "healthy"}
VOLUME = {"name": "critical-fly", "id": 1, "sourceKind": "managed",
          "config": {"backend": "directory", "path": "/docker-local/zerobyte-sources/fly"}}


class ZerobyteClientTests(unittest.TestCase):
    def test_nas_preview_limits_roles_and_reports_missing_archive_without_mutation(self):
        device = {**DEVICE, "profile": NAS_PROFILE}
        settings = {**SETTINGS, "url": "https://backup.invalid", "api_key": "fixture"}
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        preview = {**EXPORTED, "source_archive_status": "missing"}
        with (patch.object(zerobyte.ssh, "script", return_value=json.dumps(preview)) as script,
              patch.object(zerobyte.JsonService, "request", side_effect=[[VOLUME], [job], [REPO]]) as send):
            result = zerobyte.sync_connected(device, object(), apply=False, settings=settings)
        request = json.loads(script.call_args.args[2])
        script.assert_called_once()
        self.assertEqual(script.call_args.args[1], "zerobyte_sources.py")
        self.assertIs(request["primary_nas"], False)
        self.assertTrue(script.call_args.kwargs["entware"])
        self.assertNotIn("openbao-raft", request["catalog"])
        self.assertIn("failover-quorum", request["catalog"])
        self.assertFalse(request["apply"])
        self.assertEqual(result["status"], "preview")
        self.assertIn("no local source archive", result["warnings"][0])
        self.assertEqual([op.args[1] for op in send.call_args_list],
                         ["/api/v1/volumes", "/api/v1/backups", "/api/v1/repositories"])
        self.assertTrue(all(op.args[0] == "GET" for op in send.call_args_list))

    def test_bad_origin_or_invalid_api_key_never_reaches_transport(self):
        with patch.object(zerobyte.JsonService, "request") as send:
            for url, token in (("http://backup.invalid", "fixture"), ("https://backup.invalid/path", "fixture"),
                               ("https://backup.invalid", ""), ("https://backup.invalid", "fixture\r\nheader")):
                with self.subTest(url=url), self.assertRaises(ValueError) as error:
                    zerobyte.Zerobyte(url, token)
                self.assertNotIn("fixture", str(error.exception))
            send.assert_not_called()

    def test_malformed_api_response_stops_registration_without_revealing_source_details(self):
        settings = {**SETTINGS, "url": "https://backup.invalid", "api_key": "fixture"}
        with (patch.object(zerobyte, "configuration", return_value=settings),
              patch.object(zerobyte, "recovery_catalog", return_value={}),
              patch.object(zerobyte.ssh, "script", return_value=json.dumps(FRESH)) as script,
              patch.object(zerobyte.JsonService, "request") as send):
            for response in ({"private": "fixture"}, ["fixture"], [{**VOLUME, "config": "fixture"}]):
                with self.subTest(response=response):
                    send.return_value = response
                    result = zerobyte.sync_if_available({**DEVICE, "profile": PROFILE}, object())
                    self.assertEqual(result["status"], "unavailable")
                    self.assertNotIn("fixture", str(result))
                    self.assertEqual(send.call_args.args, ("GET", "/api/v1/volumes"))
                    self.assertFalse(json.loads(script.call_args.args[2])["apply"])
            self.assertEqual(send.call_count, 3)


@patch("onboardrr.zerobyte.stored_host_ipv4", return_value="192.168.1.42")
class RegistrationTests(unittest.TestCase):
    def api(self, volumes=(), jobs=(), repository=REPO):
        responses = {"volumes": list(volumes), "backups": list(jobs), "repositories": [repository]}
        api = Mock()

        def request(method, resource, data=None):
            if method == "GET":
                return responses[resource]
            return VOLUME if resource == "volumes" else data

        api.request.side_effect = request
        return api

    def storage_inventory(self):
        database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "inventory.sqlite3"
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(database.parent)))
        inventory = Inventory(database)
        nas = inventory.add("fly", "fly.local", "operator", 22, NAS_PROFILE)
        other = inventory.add("other", "other.local", "operator", 22, NAS_PROFILE)
        return database, nas, other

    def test_only_the_selected_nas_gets_primary_aliases_in_preview_and_apply(self, _address):
        database, nas, other = self.storage_inventory()
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        for selected, profile, expected in ((nas, NAS_PROFILE, True), (nas, PROFILE, False), (other, NAS_PROFILE, False)):
            with connect(database, write=True) as connection:
                write_selection(connection, "active", selected, "192.0.2.10")
            api = self.api([VOLUME], [job])
            with (self.subTest(primary=selected["name"], profile=profile),
                  patch.object(zerobyte, "Zerobyte", return_value=api),
                  patch.object(zerobyte.ssh, "script", return_value=json.dumps(FRESH)) as script):
                result = zerobyte.sync_connected({**nas, "profile": profile}, object(), apply=True,
                                                 settings=SETTINGS, database=database)
                self.assertEqual(result["status"], "scheduled")
                self.assertEqual([call.args[1] for call in script.call_args_list], ["zerobyte_sources.py"] * 2)
                for call, apply in zip(script.call_args_list, (False, True), strict=True):
                    request = json.loads(call.args[2])
                    self.assertIs(request["apply"], apply)
                    self.assertIs(request["primary_nas"], expected)

    def test_pending_storage_switch_blocks_both_nas_before_any_remote_work(self, _address):
        database, active, pending = self.storage_inventory()
        with connect(database, write=True) as connection:
            write_selection(connection, "active", active, "192.0.2.10")
            write_selection(connection, "pending", pending, "192.0.2.11")
        with (patch.object(zerobyte.ssh, "script") as script, patch.object(zerobyte, "Zerobyte") as api):
            for device in (active, pending):
                for apply in (False, True):
                    with (self.subTest(name=device["name"], apply=apply),
                          self.assertRaisesRegex(ValueError, "pending storage switch to other")):
                        zerobyte.sync_connected(device, object(), apply=apply, settings=SETTINGS, database=database)
            script.assert_not_called()
            api.assert_not_called()

    def test_optional_openbao_configuration_distinguishes_absence_from_denied_access(self, _address):
        with patch.object(zerobyte, "configured_openbao") as openbao, patch.object(zerobyte.ssh, "script") as script:
            fields = openbao.return_value.fields_with_version
            for code, expected in ((404, "skipped"), (403, "unavailable")):
                fields.side_effect = HttpStatusError("OpenBao", "read", code)
                result = zerobyte.sync_if_available(DEVICE, object())
                self.assertEqual(result["status"], expected)
            self.assertIn("403", result["reason"])
            openbao.assert_called_with(mount="services")
            self.assertEqual(fields.call_args.args[0], "zerobyte/onboardrr")
            script.assert_not_called()

    def test_sftp_snapshot_uses_the_mounted_volume_and_preserves_partial_restore_evidence(self, _address):
        source = {"backend": "sftp", "path": "/home/operator/.config/docker", "host": DEVICE["host"],
                  "port": DEVICE["ssh_port"], "skipHostKeyCheck": False}
        volume = {**VOLUME, "name": "shared", "shortId": "sftp-lab", "config": source}
        job = {"shortId": "shared", "name": "shared", "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        mount = "/var/lib/zerobyte/volumes/sftp-lab/_data"
        row = {"short_id": "abcd0002", "paths": [mount], "tags": ["shared"], "time": 30000}
        item = {"path": mount + "/zerobyte-sources/fly/critical.tar", "type": "file", "size": 10240}
        api = Mock()
        api.request.side_effect = [[volume], [job], [{**REPO, "shortId": "repo"}], [row],
                                   {"snapshot": row, "files": [item]}, HttpStatusError("Zerobyte", "history", 403)]
        result = zerobyte.reconcile(DEVICE, api, {}, FRESH, self.fail, apply=False, inspect_backups=True)
        self.assertEqual(result["snapshot_archive"]["status"], "listed")
        self.assertEqual(result["snapshot_restore"]["status"], "unverified")
        self.assertTrue(result["warnings"])
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_maintenance_matches_the_latest_shared_snapshot_and_its_own_restore(self, _address):
        repository = {**REPO, "shortId": "repo"}
        volume = {**VOLUME, "name": "shared", "config": {"backend": "directory", "path": "/docker-local"}}
        job = {"shortId": "schedule", "name": "shared", "volumeId": 1, "repositoryId": "repo", "enabled": True}
        latest = {"short_id": "abcd0002", "paths": ["/docker-local"], "tags": ["schedule"], "time": 30000}
        listing = {"snapshot": latest, "files": [{"path": "/docker-local/zerobyte-sources/fly/critical.tar",
                                                 "type": "file", "size": 10240}]}
        task = {"kind": "restore", "target": {"repositoryShortId": "repo", "snapshotId": "abcd0002"},
                "finishedAt": 45000, "outcome": "error"}
        api = Mock()
        api.request.side_effect = [
            [volume], [job], [repository], [latest, {**latest, "short_id": "abcd0001", "time": 20000}],
            listing, {"items": [{**task, "outcome": "success", "target": {**task["target"], "repositoryShortId": "other"}}, task]},
        ]
        result = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, self.fail, apply=False, inspect_backups=True)
        self.assertEqual(result["snapshot_archive"], {"status": "listed", "id": "abcd0002", "created_at": 30})
        self.assertEqual(result["snapshot_restore"], {"status": "error", "finished_at": 45})
        self.assertIn("restore", result["warnings"][0])
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))
        self.assertIn("/abcd0002/files?path=%2Fdocker-local%2Fzerobyte-sources%2Ffly%2Fcritical.tar", api.request.call_args_list[4].args[1])

    def test_unrelated_or_inaccessible_snapshots_do_not_count_as_recovery_evidence(self, _address):
        repository = {**REPO, "shortId": "repo"}
        job = {"shortId": "schedule", "name": "critical-fly", "volumeId": 1, "repositoryId": "repo", "enabled": True}
        path = VOLUME["config"]["path"]
        row = {"short_id": "abcd0002", "paths": [path], "tags": ["schedule"], "time": 30000}
        for expected, responses in (
            ("no-snapshots", [[]]),
            ("unverified", [[{**row, "tags": ["other"]}]]),
            ("unverified", [[{**row, "time": True}]]),
            ("unverified", [[row], {"snapshot": {**row, "short_id": "abcd0003"}, "files": []}]),
            ("unverified", [[row], ValueError("unavailable")]),
            ("missing", [[row], {"snapshot": row, "files": [{"path": "/other/critical.tar", "type": "file", "size": 100}]}]),
        ):
            with self.subTest(expected=expected):
                api = Mock()
                api.request.side_effect = [[VOLUME], [job], [repository], *responses]
                result = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, lambda: FRESH, apply=True, inspect_backups=True)
                self.assertEqual(result["status"], "scheduled")
                self.assertEqual(result["snapshot_archive"]["status"], expected)
                self.assertEqual(result["snapshot_restore"]["status"], "unverified")
                self.assertTrue(result["warnings"])

    def test_create_only_after_archive_and_reuse_on_retry(self, _address):
        prepare = Mock(return_value=FRESH)
        api = self.api()

        def create(method, resource, data=None):
            if method == "GET":
                return [REPO] if resource == "repositories" else []
            prepare.assert_called_once()
            return VOLUME if resource == "volumes" else data

        api.request.side_effect = create
        result = zerobyte.reconcile(DEVICE, api, SETTINGS, EXPORTED, prepare, apply=True)
        self.assertEqual(result["status"], "scheduled")
        self.assertEqual(api.request.call_args.args[:2], ("POST", "backups"))
        self.assertEqual(api.request.call_args.args[2]["volumeId"], 1)

        api = self.api([VOLUME], [{"name": "critical-fly", "volumeId": 1, "repositoryId": "repo", "enabled": True}])
        zerobyte.reconcile(DEVICE, api, SETTINGS, EXPORTED, prepare, apply=True)
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_reuse_only_when_archive_is_included(self, _address):
        volume = {"sourceKind": "managed", "id": 2, "config": {"backend": "directory", "path": "/docker-local"}}
        job = {"name": "docker-fly", "volumeId": 2, "repositoryId": "repo", "enabled": True, "excludePatterns": ["trash"]}
        prepare = Mock(return_value=FRESH)
        result = zerobyte.reconcile(DEVICE, self.api([volume], [job]), SETTINGS, EXPORTED, prepare, apply=True)
        self.assertEqual(result["schedule"], "docker-fly")
        job["excludePatterns"] = ["zerobyte-sources"]
        result = zerobyte.reconcile(DEVICE, self.api([volume], [job]), SETTINGS, EXPORTED, prepare, apply=False)
        self.assertEqual(result["schedule"], "critical-fly")

    def test_existing_dedicated_job_cannot_be_reactivated_or_reported_if_archive_is_filtered(self, _address):
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "shortId": "backup"}
        for enabled in (False, True):
            for filters in ({"excludePatterns": ["critical.tar"]}, {"includePaths": ["other"]},
                            {"excludePatterns": "critical.tar"}):
                with self.subTest(enabled=enabled, filters=filters):
                    api = self.api([VOLUME], [{**job, **filters, "enabled": enabled}])
                    result = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, self.fail, apply=True)
                    self.assertEqual(result["status"], "source-required")
                    self.assertIn("critical.tar", result["reason"])
                    self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_retry_after_volume_creation_requires_confirmation_of_the_requested_job(self, _address):
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        for changed in ({"enabled": False}, {"name": "other"}, {"volumeId": 9}, {"repositoryId": "other"},
                        {"excludePatterns": ["critical.tar"]}, {}):
            api = Mock()
            api.request.side_effect = [[VOLUME], [], [REPO], {**job, **changed}]
            with self.subTest(changed=changed):
                if changed:
                    with self.assertRaisesRegex(ValueError, "confirm"):
                        zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, lambda: FRESH, apply=True)
                else:
                    report = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, lambda: FRESH, apply=True)
                    self.assertEqual(report["status"], "scheduled")
                self.assertEqual([op.args[1] for op in api.request.call_args_list if op.args[0] == "POST"], ["backups"])

    def test_short_creation_receipt_requires_matching_readback_without_a_second_post(self, _address):
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True, "shortId": "job"}
        for expected, history in (("scheduled", [job]), ("conflict", [{**job, "shortId": "other"}]), ("missing", [])):
            api = Mock()
            api.request.side_effect = [[VOLUME], [], [REPO], {"shortId": "job"}, history]
            with self.subTest(expected=expected):
                if expected == "scheduled":
                    report = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, lambda: FRESH, apply=True)
                    self.assertEqual(report["status"], expected)
                else:
                    with self.assertRaisesRegex(ValueError, "schedule"):
                        zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, lambda: FRESH, apply=True)
                self.assertEqual([op.args[:2] for op in api.request.call_args_list[3:]],
                                 [("POST", "backups"), ("GET", "backups")])

    def test_sftp_job_requires_a_known_peer_even_when_openbao_has_no_address(self, address):
        address.return_value = None
        config = {"backend": "sftp", "path": "/home", "skipHostKeyCheck": False}
        job = {"name": "shared", "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        for changes in ({"config": config}, {"config": {**config, "host": "other.local"}},
                        {"config": {**config, "host": DEVICE["host"], "path": "/"}},
                        {"config": {**config, "host": DEVICE["host"]}, "sourceKind": "external"}):
            with self.subTest(changes=changes):
                result = zerobyte.reconcile(DEVICE, self.api([{**VOLUME, **changes}], [job]), {},
                                            EXPORTED, self.fail, apply=True)
                self.assertEqual(result["status"], "source-required")

    def test_restore_evidence_uses_latest_completion_for_the_snapshot_even_in_unordered_history(self, _address):
        job = {"shortId": "dedicated"}
        path = VOLUME["config"]["path"]
        row = {"short_id": "abcd0002", "paths": [path], "tags": ["dedicated", "other"], "time": 30000}
        listing = {"snapshot": row, "files": [{"path": path + "/critical.tar", "type": "file", "size": 20}]}
        old = {"kind": "restore", "target": {"repositoryShortId": "repo", "snapshotId": row["short_id"]},
               "finishedAt": 35000, "outcome": "success"}
        latest = {**old, "finishedAt": 45000, "outcome": "error"}
        for history, expected in (([old, latest], "error"), ([latest, old], "error"), ([old], "success"),
                                  ([{**old, "finishedAt": 20000}], "not-in-recent-history"), (None, "unverified")):
            with self.subTest(history=history):
                result, api = {}, Mock()
                api.request.side_effect = [[row], listing, {"items": history}]
                zerobyte.inspect_snapshot(api, {"shortId": "repo"}, job, VOLUME, path, result)
                self.assertEqual(result["snapshot_archive"]["status"], "listed")
                self.assertEqual(result["snapshot_restore"]["status"], expected)
                self.assertEqual(bool(result.get("warnings")), expected in {"error", "unverified"})
                self.assertTrue(all(op.args[0] == "GET" for op in api.request.call_args_list))

    def test_missing_source_or_unhealthy_repository_never_stages_files(self, _address):
        prepare = Mock()
        api = self.api(repository={**REPO, "status": "error"})
        for settings, status in (({}, "source-required"), (SETTINGS, "repository-unavailable")):
            result = zerobyte.reconcile(DEVICE, api, settings, EXPORTED, prepare, apply=True)
            self.assertEqual(result["status"], status)
        prepare.assert_not_called()

    def test_existing_schedule_cannot_hide_or_reactivate_a_failed_repository(self, _address):
        prepare = Mock()
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "lastBackupStatus": "failed"}
        for enabled in (True, False):
            api = self.api([VOLUME], [{**job, "enabled": enabled}], {**REPO, "status": "error"})
            for apply in (False, True):
                result = zerobyte.reconcile(DEVICE, api, SETTINGS, EXPORTED, prepare, apply=apply)
                self.assertEqual(result["status"], "repository-unavailable")
                self.assertEqual(result["schedule_last_backup_status"], "failed")
                self.assertTrue(result["warnings"])
            self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))
        prepare.assert_not_called()

    def test_shared_schedule_reports_failure_separately_and_clears_it_after_recovery(self, _address):
        job = {"name": "docker-fly", "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        prepare = Mock(return_value=FRESH)
        for status in ("failed", "success"):
            api = self.api([VOLUME], [{**job, "lastBackupStatus": status}])
            result = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, prepare, apply=True)
            self.assertEqual(result["status"], "scheduled")
            self.assertEqual(result["schedule_last_backup_status"], status)
            self.assertEqual(bool(result.get("warnings")), status == "failed")
        prepare.reset_mock()
        api = self.api([{**VOLUME, "status": "error"}], [job])
        result = zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, prepare, apply=True)
        self.assertEqual(result["status"], "source-required")
        prepare.assert_not_called()

    def test_registration_reports_role_inputs_separately_from_schedule_health(self, _address):
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True,
               "lastBackupStatus": "failed"}
        fresh = {**FRESH, "sources": ["periphery-data", ".onboardrr/platform/compose.openbao-raft.yml"],
                 "recovery_coverage": {"openbao-raft": {"local_inputs_present": {"openbao-raft": False}}},
                 "warnings": ["Verify the Raft recovery inputs."]}
        result = zerobyte.reconcile(DEVICE, self.api([VOLUME], [job]), SETTINGS, FRESH,
                                    Mock(return_value=fresh), apply=True)
        self.assertEqual(result["status"], "scheduled")
        self.assertEqual(result["sources"], fresh["sources"])
        self.assertEqual(result["recovery_coverage"], fresh["recovery_coverage"])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertIn(fresh["warnings"][0], result["warnings"])

    def test_partial_refresh_requires_a_matching_active_schedule_and_preserves_role_warnings(self, _address):
        plan = {**EXPORTED, "coverage_scope": "standard-only", "source_archive_status": "unverified",
                "recovery_coverage": {"openbao-raft": {"missing": ["compose.openbao-raft.yml"],
                                                      "selected_for_export": False}},
                "warnings": ["Review openbao-raft."]}
        prepare = Mock(return_value={**plan, **FRESH, "refreshed": True})
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"],
               "enabled": True, "excludePatterns": [".critical.tar.*"]}
        for jobs in ([], [{**job, "enabled": False}], [{**job, "excludePatterns": ["critical.tar"]}]):
            api = self.api([VOLUME], jobs)
            result = zerobyte.reconcile(DEVICE, api, SETTINGS, plan, prepare, apply=True)
            self.assertEqual(result["status"], "source-required")
            self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))
        api = self.api([VOLUME], [job])
        preview = zerobyte.reconcile(DEVICE, api, SETTINGS, plan, prepare, apply=False)
        self.assertEqual(preview["status"], "source-required")
        prepare.assert_not_called()
        result = zerobyte.reconcile(DEVICE, api, SETTINGS, plan, prepare, apply=True)
        self.assertEqual((result["status"], result["standard_export"]), ("source-required", "refreshed"))
        self.assertEqual(result["coverage_scope"], "standard-only")
        self.assertEqual(result["recovery_coverage"], plan["recovery_coverage"])
        self.assertEqual(result["source_archive_status"], "fresh")
        self.assertIn(plan["warnings"][0], result["warnings"])
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_stale_source_needs_successful_refresh_before_scheduling(self, _address):
        previous = {**FRESH, "source_archive_status": "stale"}
        api = self.api()
        prepare = Mock(return_value=previous)
        preview = zerobyte.reconcile(DEVICE, api, SETTINGS, previous, prepare, apply=False)
        self.assertEqual(preview["source_archive_status"], "stale")
        self.assertTrue(preview["warnings"])
        prepare.assert_not_called()
        with self.assertRaisesRegex(ValueError, "fresh Zerobyte export"):
            zerobyte.reconcile(DEVICE, api, SETTINGS, previous, prepare, apply=True)
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))
        prepare.return_value = FRESH
        result = zerobyte.reconcile(DEVICE, api, SETTINGS, previous, prepare, apply=True)
        self.assertEqual(result["source_archive_status"], "fresh")
        self.assertEqual(result["status"], "scheduled")

    def test_collect_remote_archive_for_existing_local_schedule(self, _address):
        volume = {"sourceKind": "managed", "id": 2, "config": {"backend": "directory", "path": "/docker-local"}}
        job = {"name": "docker-hub", "volumeId": 2, "repositoryId": "repo", "enabled": True}
        export, collect = Mock(), Mock(return_value={**FRESH, "collected_at": 1700000030})
        api = self.api([volume], [job])
        result = zerobyte.reconcile(DEVICE, api, {**SETTINGS, "local_host": "hub"}, EXPORTED, export,
                                    apply=True, pull=collect)
        collect.assert_called_once_with(export)
        self.assertEqual(result["transport"], "restricted-ssh-pull")
        self.assertEqual(result["schedule"], "docker-hub")
        self.assertGreater(result["collected_at"], result["source_exported_at"])
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_remote_source_requires_host_key_and_uses_read_only(self, _address):
        remote = {"sftp_hosts": {"fly": {"username": "backup", "privateKey": "key"}}}
        with self.assertRaisesRegex(ValueError, "verified host key"):
            zerobyte.device_source(DEVICE, remote, EXPORTED)
        remote["sftp_hosts"]["fly"]["knownHosts"] = "verified-host-key"
        source = zerobyte.device_source(DEVICE, remote, EXPORTED)
        self.assertTrue(source["readOnly"])
        self.assertFalse(source["skipHostKeyCheck"])
        self.assertEqual(source["host"], "192.168.1.42")

    def test_invalid_sftp_settings_stop_before_api_or_export(self, _address):
        api = Mock()
        remote = {"username": "backup", "privateKey": "fixture", "knownHosts": "pinned"}
        for mapping in ([], {"fly": "invalid"}, {"fly": {**remote, "port": False}}, {"fly": {**remote, "port": 65536}}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                zerobyte.reconcile(DEVICE, api, {"sftp_hosts": mapping}, FRESH, self.fail, apply=True)
        api.request.assert_not_called()

    def test_conflicting_schedule_and_ambiguous_repository_never_stage_files(self, _address):
        job = {"name": VOLUME["name"], "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        for volumes, jobs, repos, reason in (
            ([VOLUME], [job, job], [REPO], "multiple resources"),
            ([VOLUME], [{**job, "volumeId": 2}], [REPO], "source"),
            ([VOLUME], [{**job, "enabled": "false"}], [REPO], "schedule state"),
            ([VOLUME], [job], [{**REPO, "type": "local"}], "S3 repository"),
            ([], [], [REPO, {**REPO, "id": "other"}], "single"),
            ([], [], [{**REPO, "id": None}], "no ID"),
        ):
            api = Mock()
            api.request.side_effect = [volumes, jobs, repos]
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                zerobyte.reconcile(DEVICE, api, SETTINGS, FRESH, self.fail, apply=True)
            self.assertTrue(all(op.args[0] == "GET" for op in api.request.call_args_list))

    def test_unreadable_new_volume_never_creates_a_schedule(self, _address):
        api = Mock()
        api.request.side_effect = [[], [], [REPO], {**VOLUME, "status": "error"}]
        with self.assertRaisesRegex(ValueError, "cannot read"):
            zerobyte.reconcile(DEVICE, api, SETTINGS, EXPORTED, lambda: FRESH, apply=True)
        self.assertEqual([op.args[1] for op in api.request.call_args_list if op.args[0] == "POST"], ["volumes"])

    def test_sftp_cannot_use_the_root_or_escape_the_dedicated_archive(self, _address):
        remote = {"username": "backup", "privateKey": "fixture", "knownHosts": "pinned"}
        api = Mock()
        for path in ("/", "/./", "//", "///", "/backups/../", "relative/path"):
            settings = {"sftp_hosts": {"fly": {**remote, "path": path}}}
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "dedicated"):
                zerobyte.reconcile(DEVICE, api, settings, EXPORTED, self.fail, apply=True)
        api.request.assert_not_called()

    def test_conflicting_volume_refused_before_archive(self, _address):
        volume = {**VOLUME, "config": {"backend": "directory", "path": "/different"}}
        prepare = Mock()
        with self.assertRaisesRegex(ValueError, "Review the existing Zerobyte volume"):
            zerobyte.reconcile(DEVICE, self.api([volume]), SETTINGS, EXPORTED, prepare, apply=True)
        prepare.assert_not_called()


class ExportTests(unittest.TestCase):
    def test_refreshed_source_bypasses_the_hub_transfer_cache(self):
        request = {"device": "fly", "action": "pull", "host": "192.168.1.42", "port": 22,
                   "user": "operator", "host_key": "ssh-ed25519 YWJj"}
        with tempfile.TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            home = Path(path).resolve()
            keys = home / ".config/onboardrr/zerobyte-pull/fly"
            keys.mkdir(mode=0o700, parents=True)
            keys.parent.chmod(0o700)
            (keys / "id").touch(mode=0o600)
            saved = home / ".config/docker/zerobyte-sources/fly/critical.tar"
            collector = {}
            transfers = []

            def output(*args, **_kwargs):
                if args[1:3] == ("inspect", "--format"):
                    return "image"
                if args[1] == "ps":
                    return "collector" if collector else ""
                if args[1] == "inspect":
                    return json.dumps([collector])
                self.assertEqual(args[1], "run")
                if "--rm" in args:
                    transfers.append("collected")
                    saved.write_bytes(b"fixture")
                    saved.chmod(0o600)
                else:
                    key, value = args[args.index("--label") + 1].split("=", 1)
                    collector.update(Config={"Labels": {key: value}}, State={"Running": True})

            with patch.object(zerobyte_pull, "output", side_effect=output):
                self.assertTrue(zerobyte_pull.main(request)["ready"])
                self.assertEqual(zerobyte_pull.main(request)["collected_at"], int(saved.stat().st_mtime))
                self.assertEqual(len(transfers), 1)
                zerobyte_pull.main({**request, "refresh": True})
                self.assertEqual(len(transfers), 2)

    def test_only_fresh_exports_replace_the_last_collected_copy(self):
        # Exercise the actual shell scripts in local scratch directories, using a file in place of SSH.
        with tempfile.TemporaryDirectory() as path:
            root = Path(path).resolve()
            for directory in ("sources/.onboardrr", "sources/data", "export", "archive"):
                (root / directory).mkdir(parents=True)
            source = root / "export/critical.tar"
            saved = root / "archive/critical.tar"
            export = zerobyte_sources.SCRIPT.replace("/sources", "./sources").replace("/export/", "./export/")
            pull = "timeout() { cat export/critical.tar; }\n" + zerobyte_pull.RUN.replace("/archive/", "./archive/")
            settings = {"cwd": root, "env": {"PATH": os.defpath, "ONCE": "1"}, "capture_output": True}
            now = int(time.time())
            for offset, expected in ((-30, "fresh"), (-8100, "stale"), (3600, "future"), (0, "fresh")):
                fixture = f"chown() {{ :; }}\ndate() {{ echo {now + offset}; }}\n"
                subprocess.run(["sh", "-ec", fixture + export, "export", "data"], check=True, **settings)
                source.touch()
                self.assertEqual(zerobyte_sources.archive_health(source)["source_archive_status"], expected)
                previous = saved.read_bytes() if saved.exists() else None
                result = subprocess.run(["sh", "-ec", pull, "pull", "22", "user", "localhost"], check=False, **settings)
                self.assertEqual(result.returncode == 0, expected == "fresh")
                self.assertEqual(saved.read_bytes(), source.read_bytes() if expected == "fresh" else previous)
                self.assertEqual(list(saved.parent.iterdir()), [saved])

    @patch.object(zerobyte_sources, "source_mounts", return_value=("image", {"periphery-keys": ("bind", "/keys")}))
    @patch.object(zerobyte_sources, "container")
    @patch.object(zerobyte_sources, "docker")
    def test_export_failure_preserves_previous_archive_and_restarts_the_collector(self, docker, container, _mounts):
        with tempfile.TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            archive = Path(path).resolve() / ".config/docker/zerobyte-sources/fly/critical.tar"
            zerobyte_sources.prepare_directory(archive.parent)
            with tarfile.open(archive, "w") as tar:
                root = tarfile.TarInfo("periphery-keys")
                root.type = tarfile.DIRTYPE
                tar.addfile(root)
            previous = archive.read_bytes()
            archive.chmod(0o600)
            container.return_value = {"Id": "b" * 64, "Config": {"Labels": {zerobyte_sources.LABEL: "a" * 64}},
                                      "State": {"Running": True}}
            docker.side_effect = ["", ValueError("fixture failure"), ""]
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                zerobyte_sources.export("fly", True)
            self.assertEqual([call.args[0] for call in docker.call_args_list], ["stop", "run", "start"])
            self.assertEqual(docker.call_args.args, ("start", "b" * 64))
            self.assertEqual(archive.read_bytes(), previous)

    @patch.object(zerobyte_sources, "container")
    @patch.object(zerobyte_sources, "docker")
    def test_discover_local_volume_only(self, docker, container):
        container.side_effect = [{"Image": "sha256:installed", "Config": {"Env": ["PERIPHERY_ROOT_DIRECTORY=/data"]},
                                  "Mounts": [{"Destination": "/data", "Type": "volume", "Name": "fly_periphery_data"},
                                             {"Destination": "/etc", "Type": "bind", "Source": "/etc"}]}, None, None]
        docker.return_value = '[{"Driver":"local","Options":null}]'
        self.assertEqual(zerobyte_sources.source_mounts("fly"),
                         ("sha256:installed", {"periphery-data": ("volume", "fly_periphery_data")}))
        docker.assert_called_once_with("volume", "inspect", "fly_periphery_data")

    @patch.object(zerobyte_sources, "source_mounts", return_value=("sha256:installed", {"key": ("bind", "/keys")}))
    @patch.object(zerobyte_sources, "prepare_directory")
    def test_export_preview_never_stages_files(self, prepare, _mounts):
        result = zerobyte_sources.export("fly", False)
        prepare.assert_not_called()
        self.assertEqual(Path(result["path"]).parts[-2:], ("zerobyte-sources", "fly"))


class RestrictedKeyTests(unittest.TestCase):
    def test_archive_key_is_idempotent_without_granting_a_shell(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            key = "ssh-ed25519 YWJj"
            request = {"public_key": key, "device": "fly"}
            self.assertEqual(install_key.manage_backup_key(request, home), "created")
            self.assertEqual(install_key.manage_backup_key(request, home), "reused")
            keys = (home / ".ssh/authorized_keys").read_text().splitlines()
            self.assertEqual(len(keys), 1)
            self.assertIn('restrict,command="exec cat -- ', keys[0])
            self.assertIn("/zerobyte-sources/fly/critical.tar", keys[0])

    def test_existing_unrestricted_key_is_not_reused(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            key = "ssh-ed25519 YWJj"
            install_key.install(key, home)
            with self.assertRaisesRegex(ValueError, "different restrictions"):
                install_key.manage_backup_key({"public_key": key, "device": "fly"}, home)


class ManagedPullTests(unittest.TestCase):
    """Run the controller and file operations against two disposable host homes."""

    pull_key = "ssh-ed25519 YWJj"

    def setUp(self):
        self.hub_settings = {**SETTINGS, "local_host": "hub"}
        self.volume = {**VOLUME, "shortId": "volume"}
        self.job = {"name": VOLUME["name"], "shortId": "job", "volumeId": 1, "repositoryId": REPO["id"], "enabled": True}
        self.snapshot = {"short_id": "0123abcd", "paths": [VOLUME["config"]["path"]], "tags": ["job"]}
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.database = root / "inventory.sqlite3"
        inventory = Inventory(self.database)
        self.device = inventory.add("fly", "fly.local", "operator", 2222, PROFILE)
        inventory.add("hub", "hub.local", "operator", 22, NAS_PROFILE)
        self.source, self.hub = root / "fly", root / "hub"
        self.archives = [home / ".config/docker/zerobyte-sources/fly/critical.tar" for home in (self.source, self.hub)]
        for archive in self.archives:
            archive.parent.mkdir(parents=True, mode=0o700)
            archive.touch(mode=0o600)
            archive.write_text("fixture archive")
        self.key = self.hub / ".config/onboardrr/zerobyte-pull/fly/id"
        self.key.parent.mkdir(parents=True, mode=0o700)
        self.key.touch(mode=0o600)
        self.authorized = self.source / ".ssh/authorized_keys"
        self.api = Mock()
        self.enterContext(patch.object(zerobyte_retirement, "configuration", return_value=self.hub_settings))
        self.enterContext(patch.object(zerobyte_retirement, "Zerobyte", return_value=self.api))
        self.enterContext(patch.object(zerobyte, "Zerobyte", return_value=self.api))
        self.enterContext(patch("onboardrr.secrets.stored_host_ipv4", return_value="192.0.2.9"))
        self.enterContext(patch.object(zerobyte, "stored_host_ipv4", return_value="192.0.2.9"))
        self.enterContext(patch.object(zerobyte.ssh, "load_public_key"))
        self.enterContext(patch.object(zerobyte.ssh, "agent_identity", side_effect=lambda _: nullcontext("identity")))
        self.enterContext(patch.object(zerobyte.ssh, "connect", side_effect=lambda device, *_args, **_kw:
                                      nullcontext(root / device["name"])))
        self.enterContext(patch.object(zerobyte_retire, "collector", return_value=""))
        self.script = self.enterContext(patch.object(zerobyte.ssh, "script", side_effect=self.remote))

    def remote(self, home, script, payload, **kwargs):
        request = json.loads(payload)
        self.assertEqual(request["device"], "fly")
        self.assertEqual(kwargs["entware"], home == self.hub)
        if script == "install_key.py":
            self.assertEqual(home, self.source)
            return install_key.manage_backup_key(request, home)
        if script == "zerobyte_retire.py":
            self.assertEqual(request["role"], "hub" if home == self.hub else "source")
            with patch.object(subprocess, "check_output", return_value=self.pull_key):
                return json.dumps(zerobyte_retire.retire(request, home))
        self.fail(f"Unexpected remote script {script}")

    def retire(self, *, apply=True, purge=True):
        return zerobyte_retirement.retire(self.database, self.device, "operator.pub", "known_hosts",
                                           apply=apply, purge=purge)

    def test_maintenance_skips_missing_configuration_and_releases_lock_after_failed_export(self):
        with patch.object(zerobyte, "configured_openbao", return_value=None):
            result = zerobyte.sync(self.database, self.device, None, "known", apply=True)
        self.assertEqual(result["status"], "skipped")
        self.script.assert_not_called()
        with (patch.object(zerobyte, "configuration", return_value=SETTINGS),
              patch.object(zerobyte, "recovery_catalog", return_value={})):
            self.script.side_effect = [json.dumps(row) for row in (
                {"error": "collector unavailable"}, {"recovery_coverage": {"unknown": {}}},
                {"sources": []}, FRESH, {"blocked": True}, FRESH,
            )]
            for reason in ("collector unavailable", "Unexpected topology"):
                with self.assertRaisesRegex(ValueError, reason):
                    zerobyte.sync(self.database, self.device, "test.pub", "known", apply=True)
            result = zerobyte.sync(self.database, self.device, "test.pub", "known", apply=True)
            self.assertEqual(result["status"], "skipped")
            self.api.request.assert_not_called()
            plan = [[self.volume], [self.job], [{**REPO, "shortId": "repo"}], []]
            self.api.request.side_effect = plan * 2
            with self.assertRaisesRegex(ValueError, "files changed"):
                zerobyte.sync(self.database, self.device, "test.pub", "known", apply=True)
            preview = zerobyte.sync(self.database, self.device, "test.pub", "known", apply=False)
            self.assertEqual(preview["snapshot_archive"]["status"], "no-snapshots")
            self.assertTrue(all(op.args[0] == "GET" for op in self.api.request.call_args_list))

    def test_ipv6_without_lan_address_cannot_provision_the_pull_key(self):
        source = Mock()
        source.get_transport.return_value.getpeername.return_value = ("2001:db8::1", 2222)
        with patch.object(zerobyte, "stored_host_ipv4", return_value=None), self.assertRaisesRegex(ValueError, "IPv4"):
            zerobyte.pull_archive(self.database, self.device, source, self.fail, self.hub_settings, "key", "known")
        self.script.assert_not_called()

    def test_schedule_reactivation_requires_safe_identifier_and_explicit_confirmation(self):
        for identifier, reason in (("other/path", "identifier"), ("job", "did not enable")):
            job = {**self.job, "shortId": identifier, "enabled": False}
            self.api.request.side_effect = [[self.volume], [job], [REPO], {"enabled": False}]
            with self.subTest(identifier=identifier), self.assertRaisesRegex(ValueError, reason):
                zerobyte.reconcile(self.device, self.api, SETTINGS, FRESH, lambda: FRESH, apply=True)
        updates = [op.args[1] for op in self.api.request.call_args_list if op.args[0] != "GET"]
        self.assertEqual(updates, ["backups/job"])

    def test_unverified_hub_copy_blocks_partial_upgrade_before_touching_the_source(self):
        source, prepare = Mock(), Mock()
        transport = source.get_transport.return_value
        transport.getpeername.return_value = ("192.0.2.10", 2222)
        key = transport.get_remote_server_key.return_value
        key.get_name.return_value, key.get_base64.return_value = "ssh-ed25519", "ZGVm"
        self.script.side_effect = [json.dumps({"standard_only": False})]
        with self.assertRaisesRegex(ValueError, "hub copy"):
            zerobyte.pull_archive(self.database, self.device, source, prepare, self.hub_settings, "key", "known",
                                  check_copy=["periphery-data"])
        prepare.assert_not_called()
        self.assertEqual(self.script.call_args.args[0], self.hub)
        self.assertEqual(json.loads(self.script.call_args.args[2])["check_copy"], ["periphery-data"])

    @patch.object(zerobyte, "recovery_catalog", return_value={})
    def test_partial_refresh_checks_hub_before_reusing_the_pinned_exporter(self, _catalog):
        source = Mock()
        transport = source.get_transport.return_value
        transport.getpeername.return_value = ("192.0.2.10", 2222)
        key = transport.get_remote_server_key.return_value
        key.get_name.return_value, key.get_base64.return_value = "ssh-ed25519", "ZGVm"
        report = {**FRESH, "coverage_scope": "standard-only", "exporter_id": "collector", "recovery_coverage": {}}
        self.script.side_effect = [
            json.dumps(report), '{"standard_only": true}', json.dumps(report),
            json.dumps({"public_key": self.pull_key}), "", '{"collected_at": 1700000030}',
        ]
        self.api.request.side_effect = [[self.volume], [self.job], [REPO]]
        result = zerobyte.sync_connected(self.device, source, settings=self.hub_settings, apply=True, database=self.database)
        calls = self.script.call_args_list
        self.assertEqual(calls[1].args[0], self.hub)
        self.assertEqual(json.loads(calls[1].args[2])["check_copy"], FRESH["sources"])
        self.assertEqual(json.loads(calls[2].args[2])["standard_only"], "collector")
        self.assertEqual((result["status"], result["standard_export"]), ("source-required", "current"))
        self.assertTrue(all(op.args[0] == "GET" for op in self.api.request.call_args_list))

    @patch.object(zerobyte, "recovery_catalog", return_value={})
    def test_pull_pins_the_ssh_peer_and_only_reenables_the_schedule_after_a_successful_copy(self, _catalog):
        source = Mock()
        transport = source.get_transport.return_value
        key = transport.get_remote_server_key.return_value
        key.get_name.return_value, key.get_base64.return_value = "ssh-ed25519", "ZGVm"
        events = []

        def sync_remote(client, script, payload, **kwargs):
            request = json.loads(payload)
            if client is source:
                if script == "zerobyte_sources.py":
                    events.append("export" if request["apply"] else "preview")
                    return json.dumps({**FRESH, "refreshed": request["apply"]})
                return self.remote(self.source, script, payload, **kwargs)
            self.assertEqual((client, script, kwargs["entware"]), (self.hub, "zerobyte_pull.py", True))
            self.assertEqual(request["host_key"], "ssh-ed25519 ZGVm")
            self.assertEqual((request["host"], request["port"], request["user"]), (address, 2222, "operator"))
            events.append(request["action"])
            if request["action"] == "key":
                return json.dumps({"public_key": self.pull_key})
            self.assertIn(self.pull_key, self.authorized.read_text())
            self.assertTrue(request["refresh"])
            return json.dumps({"error": "transfer failed"} if fail else {"collected_at": 1700000030})

        self.script.side_effect = sync_remote
        for peer, address, fail in (("2001:db8::1", "192.0.2.9", True), ("192.0.2.10", "192.0.2.10", False)):
            transport.getpeername.return_value = (peer, 2222)
            self.api.request.side_effect = [[self.volume], [{**self.job, "enabled": False}], [REPO], {"enabled": True}]
            if fail:
                with self.assertRaisesRegex(ValueError, "transfer failed"):
                    zerobyte.sync_connected(self.device, source, settings=self.hub_settings, apply=True, database=self.database)
                self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))
                continue
            result = zerobyte.sync_connected(self.device, source, settings=self.hub_settings, apply=True, database=self.database)
            self.assertEqual((result["status"], result["collected_at"]), ("scheduled", 1700000030))
            self.api.request.assert_called_with("PATCH", "backups/job", {"enabled": True})
            self.assertNotIn(self.pull_key, str(result))
        self.assertEqual(events, ["preview", "export", "key", "pull"] * 2)
        self.assertEqual(self.authorized.read_text().count(self.pull_key), 1)

    def test_preview_and_pending_purge_keep_both_copies_and_revoke_only_after_confirmation(self):
        install_key.manage_backup_key({"device": "fly", "public_key": self.pull_key}, self.source)
        repository = {**REPO, "shortId": "repo"}
        plan = [[self.volume], [self.job], [repository], [self.snapshot]]
        self.api.request.side_effect = plan
        preview = self.retire(apply=False)
        self.assertEqual((preview["archive_copies"], preview["snapshots"]), (2, 1))
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))

        self.api.request.side_effect = [*plan, {"enabled": False}, {"status": "started"}, [self.snapshot]]
        with patch.object(zerobyte_retirement, "monotonic", side_effect=[0, 26]):
            pending = self.retire()
        self.assertEqual((pending["status"], pending["snapshots"]), ("incomplete", "purge-pending"))
        self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))
        self.assertIn(self.pull_key, self.authorized.read_text())

        self.api.request.side_effect = [[self.volume], [{**self.job, "enabled": False}], [repository], [], {}, {}]
        self.assertEqual(self.retire()["status"], "retired")
        self.assertFalse(any(path.exists() for path in [*self.archives, self.key]))
        self.assertNotIn(self.pull_key, self.authorized.read_text())
        self.assertEqual([call.args[1] for call in self.api.request.call_args_list if call.args[0] == "DELETE"],
                         ["repositories/repo/snapshots", "backups/job", "volumes/volume"])

    def test_ambiguous_snapshot_ownership_blocks_the_entire_purge_before_disabling_the_schedule(self):
        shared = {**self.snapshot, "short_id": "abcd1234", "tags": ["job", "another-schedule"]}
        self.api.request.side_effect = [[self.volume], [self.job], [{**REPO, "shortId": "repo"}], [self.snapshot, shared]]
        with self.assertRaisesRegex(ValueError, "outside the dedicated archive"):
            self.retire()
        self.assertTrue(all(op.args[0] == "GET" for op in self.api.request.call_args_list))
        self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))

    def test_retirement_waits_for_shared_backup_then_preserves_both_copies_by_default(self):
        shared = {"id": 2, "sourceKind": "managed", "config": {"backend": "directory", "path": "/docker-local"}}
        job = {"volumeId": 2, "name": "hub", "enabled": True}
        self.api.request.side_effect = [[shared], [{**job, "lastBackupStatus": "in_progress"}]]
        with self.assertRaisesRegex(ValueError, "shared Zerobyte backup"):
            self.retire()
        self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))

        self.api.request.side_effect = [[shared], [job]]
        result = self.retire(purge=False)
        self.assertEqual(result["shared_schedules"], ["hub"])
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))
        for home in (self.source, self.hub):
            saved = home / ".config/onboardrr/zerobyte-retired/fly/critical.tar"
            self.assertEqual(saved.read_text(), "fixture archive")

    def test_incompatible_or_ambiguous_schedule_ownership_stops_before_file_changes(self):
        for jobs in ([{**self.job, "volumeId": 9}], [self.job, {**self.job, "name": "other"}]):
            self.api.request.side_effect = [[self.volume], jobs]
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                self.retire()
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))
        self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))

    def test_local_retirement_disables_only_the_dedicated_job_and_leaves_the_hub_alone(self):
        with patch.object(zerobyte_retirement, "configuration", return_value=SETTINGS):
            self.api.request.side_effect = [[self.volume], [self.job]]
            self.assertEqual(self.retire(apply=False, purge=False)["snapshots"], "retained")
            self.assertTrue(self.archives[0].exists())
            self.api.request.side_effect = [[self.volume], [self.job], {"enabled": False}]
            result = self.retire(purge=False)
        self.assertEqual((result["status"], result["snapshots"]), ("retired", "retained"))
        changes = [entry.args for entry in self.api.request.call_args_list if entry.args[0] != "GET"]
        self.assertEqual(changes, [("PATCH", "backups/job", {"enabled": False})])
        self.assertFalse(self.archives[0].exists())
        self.assertTrue(self.archives[1].exists())
        self.assertTrue(self.key.exists())

    def test_probe_failure_on_either_host_prevents_deletion_and_retains_identity(self):
        for responses in ([{"error": "unsafe source"}],
                          [{"archives": 1, "path": EXPORTED["path"]}, {"error": "unsafe hub"}]):
            self.script.side_effect = [json.dumps(report) for report in responses]
            with self.assertRaisesRegex(ValueError, "unsafe"):
                self.retire()
        self.api.request.assert_not_called()
        self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))

    def test_schedule_disable_race_cannot_delete_newly_active_backups(self):
        repository = {**REPO, "shortId": "repo"}
        plan = [[self.volume], [self.job], [repository], [self.snapshot]]
        for responses, reason in (
            ([[self.volume], [{**self.job, "lastBackupStatus": "in_progress"}]], "finish"),
            ([[self.volume], [self.job], []], "repository"),
            ([*plan, {"enabled": True}], "disable"),
            ([*plan, {"enabled": False, "lastBackupStatus": "in_progress"}], "finish"),
        ):
            self.api.request.side_effect = responses
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.retire()
            self.assertTrue(all(path.is_file() for path in [*self.archives, self.key]))
        self.assertFalse(any(call.args[0] == "DELETE" for call in self.api.request.call_args_list))


class RetirementTests(unittest.TestCase):
    @patch.object(zerobyte_retirement, "configuration", return_value={})
    def test_unconfigured_service_skips_opt_out_but_does_not_claim_to_purge(self, _configuration):
        with patch.object(zerobyte.ssh, "load_public_key") as key:
            result = zerobyte_retirement.retire(None, DEVICE, None, None, apply=True, purge=False)
            self.assertEqual(result["status"], "skipped")
            with self.assertRaisesRegex(ValueError, "Configure Zerobyte"):
                zerobyte_retirement.retire(None, DEVICE, None, None, apply=True, purge=True)
            key.assert_not_called()

    def test_sftp_shared_history_is_limited_to_matching_hosts_and_ancestor_paths(self):
        address = "192.0.2.24"
        configs = [
            {"backend": "sftp", "path": "/home", "host": address},
            {"backend": "sftp", "path": "/", "host": DEVICE["host"]},
            {"backend": "sftp", "path": "/home", "host": "other.local"},
            {"backend": "sftp", "path": "/home/other", "host": address},
            {"backend": "directory"},
        ]
        volumes = [{"sourceKind": "managed", "id": index, "config": config} for index, config in enumerate(configs)]
        jobs = [{"name": f"job-{volume['id']}", "volumeId": volume["id"]} for volume in volumes]
        api = Mock()
        api.request.side_effect = [volumes, jobs]
        result = zerobyte_retirement.retirement_plan(api, DEVICE, {}, {**EXPORTED, "ipv4": address})
        self.assertEqual(result, (None, None, jobs[:2]))

    @patch.object(zerobyte_retirement, "sleep")
    def test_delayed_snapshot_removal_is_polled_without_submitting_duplicate_deletes(self, wait):
        job = {"shortId": "schedule", "enabled": False, "repositoryId": REPO["id"]}
        row = {"short_id": "abc00123", "paths": [VOLUME["config"]["path"]], "tags": ["schedule"]}
        api = Mock()
        api.request.side_effect = [[{**REPO, "shortId": "repo"}], [row], {"status": "started"}, [row], []]
        result = zerobyte_retirement.stop_schedule(api, job, VOLUME, apply=True, purge=True)
        self.assertEqual(result["snapshots"], "removed")
        wait.assert_called_once()
        self.assertEqual([entry.args[0] for entry in api.request.call_args_list], ["GET", "GET", "DELETE", "GET", "GET"])

    def test_purge_only_submits_snapshots_with_the_exact_job_and_source(self):
        from onboardrr.zerobyte_retirement import stop_schedule

        path = VOLUME["config"]["path"]
        job = {"name": "critical-fly", "shortId": "fly-job", "repositoryId": "repo", "enabled": True}
        snapshot = {"short_id": "0123abcd", "paths": [path], "tags": ["fly-job"]}
        api = Mock()
        api.request.side_effect = [[{**REPO, "shortId": "repo"}], [snapshot], {"enabled": False},
                                   {"status": "started"}, []]
        self.assertEqual(stop_schedule(api, job, VOLUME, apply=True, purge=True), {"snapshots": "removed"})
        self.assertEqual(api.request.call_args_list[3].args,
                         ("DELETE", "repositories/repo/snapshots", {"snapshotIds": ["0123abcd"]}))

        api.reset_mock()
        api.request.side_effect = [[{**REPO, "shortId": "repo"}], [{**snapshot, "paths": ["/docker-local"]}]]
        with self.assertRaisesRegex(ValueError, "outside the dedicated archive"):
            stop_schedule(api, job, VOLUME, apply=True, purge=True)
        self.assertTrue(all(call.args[0] == "GET" for call in api.request.call_args_list))

    def test_shared_schedule_is_reported_and_never_selected_for_deletion(self):
        from onboardrr.zerobyte_retirement import retirement_plan

        shared = {"name": "docker-zero", "volumeId": 2, "enabled": True}
        volume = {"name": "docker-zero", "id": 2, "sourceKind": "managed",
                  "config": {"backend": "directory", "path": "/docker-local"}}
        api = Mock()
        api.request.side_effect = [[volume], [shared]]
        self.assertEqual(retirement_plan(api, DEVICE, SETTINGS, EXPORTED), (None, None, [shared]))

    @patch("onboardrr.remote.zerobyte_retire.collector", return_value="")
    def test_default_moves_archive_and_opt_in_deletes_only_target_files(self, _collector):
        from onboardrr.remote.zerobyte_retire import retire

        with tempfile.TemporaryDirectory() as path:
            home = Path(path).resolve()
            parent = home / ".config/docker/zerobyte-sources"
            source = parent / "fly"
            other = parent / "tsuna"
            for directory in (source, other):
                directory.mkdir(parents=True, mode=0o700)
                archive = directory / "critical.tar"
                archive.write_bytes(b"archive")
                archive.chmod(0o600)
            request = {"device": "fly", "role": "source", "apply": True, "purge": False}
            retire(request, home)
            retired = home / ".config/onboardrr/zerobyte-retired/fly/critical.tar"
            self.assertTrue(retired.is_file())
            self.assertFalse((source / "critical.tar").exists())
            retire({**request, "purge": True}, home)
            self.assertFalse(retired.exists())
            self.assertTrue((other / "critical.tar").exists())

    def test_removing_the_archive_key_preserves_the_operator_key(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path).resolve()
            operator = "ssh-ed25519 YWJj"
            backup = "ssh-ed25519 ZGVm"
            install_key.install(operator, home)
            request = {"device": "fly", "public_key": backup}
            install_key.manage_backup_key(request, home)
            self.assertEqual(install_key.manage_backup_key({**request, "remove": True}, home), "removed")
            self.assertEqual((home / ".ssh/authorized_keys").read_text().strip(), operator)
