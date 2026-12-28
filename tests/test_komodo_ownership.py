import unittest
from unittest.mock import Mock, patch

from onboardrr import platform_topologies as platform
from onboardrr.cli import build_parser
from onboardrr.http_json import HttpStatusError, HttpTransportError
from onboardrr.inventory import PROFILE
from onboardrr.results import surface_warnings


class TopologyOwnershipTest(unittest.TestCase):
    def setUp(self):
        self.device = {"name": "lab-pi", "profile": PROFILE}
        self.client = Mock()
        self.client._request.return_value = []
        self.connect = self.enterContext(patch.object(platform.ssh, "connect"))
        self.enterContext(patch.object(platform.ssh, "load_public_key"))
        self.enterContext(patch.object(platform.ssh, "agent_identity"))
        self.enterContext(patch.object(platform, "device_lock"))
        self.enterContext(patch.object(platform, "kuma_tcp_values", return_value={}))
        self.deploy = self.enterContext(patch.object(platform, "run_topology"))
        self.deploy.side_effect = lambda _, request, provider: {
            "status": "preview" if not request["apply"] else "staged" if request["stage_only"] else "running"
        }
        self.backup = self.enterContext(patch("onboardrr.zerobyte.sync_if_available"))
        self.backup.return_value = {"status": "unavailable", "reason": "Repository unavailable"}

    def install(self, **options):
        arguments = {"apply": True, "adopt": False, "stage_only": False, "komodo_client": lambda: self.client}
        return platform.install_topology("db", self.device, "openbao", "openbao-raft", "key", "trust",
                                         **{**arguments, **options})

    def test_missing_controller_cannot_start_services_or_adopt_even_when_staging(self):
        for options in ({}, {"adopt": True}, {"stage_only": True, "adopt": True}):
            report = self.install(komodo_client=None, **options)
            self.assertEqual((report["status"], report["komodo_ownership"]), ("blocked", "unknown"))
        self.connect.assert_not_called()
        self.backup.assert_not_called()

    def test_outage_reports_unknown_in_preview_and_allows_only_explicit_recovery(self):
        self.client._request.side_effect = HttpTransportError("offline")
        preview = self.install(apply=False)
        self.assertEqual(preview["komodo_ownership"], "unknown")
        self.assertIn("--offline-recovery", preview["blockers"][0])
        self.assertFalse(self.deploy.call_args.args[1]["apply"])
        self.backup.assert_not_called()
        self.assertEqual(self.install()["status"], "blocked")
        self.deploy.assert_called_once()
        report = self.install(offline_recovery=True)
        self.assertEqual(report["status"], "running")
        self.assertIn("unknown", report["warnings"][0])
        self.backup.assert_called_once()

    def test_offline_flag_never_overrides_an_existing_registration_or_denied_access(self):
        for error in (HttpStatusError("Komodo", "ListFullStacks", 403), ValueError("credentials")):
            self.client._request.side_effect = error
            self.assertEqual(self.install(offline_recovery=True)["status"], "blocked")
        self.client._request.side_effect = None
        for invalid in (None, {}, [None], [{"name": "openbao-raft"}], [{"name": "openbao-raft", "config": []}]):
            self.client._request.return_value = invalid
            self.assertEqual(self.install(offline_recovery=True)["status"], "blocked")
        self.client._request.side_effect = [
            [{"name": "raft-custom", "config": {"project_name": "openbao-raft", "server_id": "id"}}],
            [{"name": "Lab-Pi", "id": "id"}],
        ]
        result = self.install(offline_recovery=True)
        self.assertEqual(result["komodo_ownership"], "managed")
        self.assertIn("raft-custom", result["blockers"][0])
        self.connect.assert_not_called()

    def test_staging_in_an_outage_only_writes_manifests_and_reports_backup_warnings(self):
        self.client._request.side_effect = HttpStatusError("Komodo", "ListFullStacks", 503)
        result = surface_warnings(self.install(stage_only=True))
        self.assertEqual(result["status"], "staged")
        self.assertTrue(self.deploy.call_args.args[1]["stage_only"])
        self.assertIn("Zerobyte · Repository unavailable", result["warnings"])
        self.backup.assert_called_once()

    def test_clear_ownership_registers_backup_only_after_success(self):
        self.deploy.side_effect = [{"status": "preview", "blockers": ["missing"]}, {"status": "running"}]
        self.assertEqual(self.install()["blockers"], ["missing"])
        self.backup.assert_not_called()
        result = self.install(adopt=True)
        self.assertEqual(result["komodo_ownership"], "clear")
        self.assertEqual(result["status"], "running")
        self.backup.assert_called_once()
        self.assertIs(self.backup.call_args.args[1], self.connect.return_value.__enter__.return_value)

    def test_recovery_is_a_deliberate_choice_and_cannot_be_combined_with_adoption(self):
        command = ["install-stack", "openbao", "lab-pi", "--public-key", "key", "--topology", "openbao-raft"]
        parser = build_parser()
        self.assertFalse(parser.parse_args(command).offline_recovery)
        self.assertTrue(parser.parse_args([*command, "--offline-recovery"]).offline_recovery)
        with self.assertRaisesRegex(ValueError, "cannot adopt"):
            self.install(offline_recovery=True, adopt=True)
        self.connect.assert_not_called()
