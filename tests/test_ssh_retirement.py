import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr import ssh
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.remote.install_key import install, remove
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore
from onboardrr.ssh_retirement import retire_key


class AuthorizedKeyRemovalTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.key = "ssh-ed25519 fixture-managed-key"
        self.other = b'restrict ssh-ed25519 fixture-fallback-key administrator\n'
        self.path = self.home / ".ssh" / "authorized_keys"
        install(self.key, self.home)

    def test_removes_only_plain_owned_key_and_is_idempotent(self):
        with self.path.open("ab") as file:
            file.write(self.other)
        self.assertEqual(remove(self.key, self.home), "removed")
        self.assertEqual(self.path.read_bytes(), self.other)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(remove(self.key, self.home), "absent")

    def test_preserves_modified_or_duplicated_authorization(self):
        for content in (
            f"restrict {self.key}\n".encode(),
            f"{self.key}\n{self.key} changed\n".encode(),
        ):
            self.path.write_bytes(content)
            with self.assertRaises(ValueError):
                remove(self.key, self.home)
            self.assertEqual(self.path.read_bytes(), content)

    @patch("onboardrr.ssh.script", return_value=b"created\n")
    @patch("onboardrr.ssh.verify_key", side_effect=ValueError("fallback failed"))
    @patch("onboardrr.ssh.command", side_effect=[(0, b""), (0, b"removed\n")])
    @patch("onboardrr.ssh.connect", return_value=nullcontext("fallback-channel"))
    @patch("onboardrr.ssh.agent_identity", return_value=nullcontext("fallback-agent"))
    @patch("onboardrr.ssh.fingerprint", return_value="SHA256:owned")
    @patch("onboardrr.ssh.load_public_key")
    def test_restores_key_if_independent_fallback_recheck_fails(
        self, load, fingerprint, agent, connect, command, verify, restore,
    ):
        enrolled = Mock()
        enrolled.asbytes.return_value = b"enrolled"
        enrolled.get_name.return_value = "ssh-ed25519"
        enrolled.get_base64.return_value = "fixture-managed-key"
        fallback = Mock()
        fallback.asbytes.return_value = b"fallback"
        load.side_effect = [enrolled, fallback]
        database = self.home / "inventory.sqlite3"
        device = Inventory(database).add("lab", "lab.example", "operator", 22, PROFILE)
        runs = RunStore(database)
        run = runs.open("lab")
        runs.record_resource(run["id"], "ssh", Resource(ResourceKind.SSH_KEY, "SHA256:owned", Ownership.CREATED))
        with self.assertRaisesRegex(ValueError, "was restored"):
            retire_key(database, device, "known", "enrolled", "fallback", apply=True)
        connect.assert_called_once_with(device, "known", key="fallback-agent")
        self.assertEqual(command.call_args_list[0].args, ("fallback-channel", "true"))
        verify.assert_called_once_with(device, "known", "fallback-agent")
        restore.assert_called_once_with("fallback-channel", "install_key.py",
                                        self.key.encode(), entware=False)


class FallbackIdentityTest(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "inventory.sqlite3"
        self.device = Inventory(self.database).add("lab", "lab.example", "operator", 22, NAS_PROFILE)
        enrolled = Mock()
        enrolled.asbytes.return_value = b"enrolled"
        enrolled.get_name.return_value = "ssh-ed25519"
        enrolled.get_base64.return_value = "fixture-managed-key"
        self.fallback = Mock()
        self.fallback.asbytes.return_value = b"fallback"
        self.enterContext(patch.object(ssh, "load_public_key", side_effect={"enrolled": enrolled, "fallback": self.fallback}.get))
        self.enterContext(patch.object(ssh, "agent_identity", return_value=nullcontext("fallback-agent")))
        self.connect = self.enterContext(patch.object(ssh, "connect", return_value=nullcontext("channel")))
        self.command = self.enterContext(patch.object(ssh, "command"))
        self.verify = self.enterContext(patch.object(ssh, "verify_key"))
        self.restore = self.enterContext(patch.object(ssh, "script"))
        self.runs = RunStore(self.database)
        self.run_id = self.runs.open("lab")["id"]
        self.resource = Resource(ResourceKind.SSH_KEY, ssh.fingerprint(enrolled), Ownership.CREATED)

    def retire(self, *, apply=True):
        return retire_key(self.database, self.device, "known", "enrolled", "fallback", apply=apply)

    def test_requires_an_owned_key_and_a_distinct_fallback_before_login(self):
        with self.assertRaisesRegex(ValueError, "not recorded"):
            self.retire()
        self.runs.record_resource(self.run_id, "ssh", self.resource)
        self.fallback.asbytes.return_value = b"enrolled"
        with self.assertRaisesRegex(ValueError, "must differ"):
            self.retire()
        self.connect.assert_not_called()

    def test_preview_and_failed_fallback_never_remove_the_key(self):
        self.runs.record_resource(self.run_id, "ssh", self.resource)
        self.command.side_effect = [(0, b""), (1, b"")]
        self.assertTrue(self.retire(apply=False)["fallback_verified"])
        with self.assertRaisesRegex(ValueError, "verification command"):
            self.retire()
        self.assertEqual([call.args for call in self.command.call_args_list], [("channel", "true")] * 2)
        self.restore.assert_not_called()

    def test_nas_removal_and_retry_recheck_access_and_reject_unexpected_responses(self):
        self.runs.record_resource(self.run_id, "ssh", self.resource)
        for result in ("removed", "absent", "unexpected"):
            with self.subTest(result=result):
                self.command.side_effect = [(0, b""), (0, result.encode())]
                self.verify.reset_mock()
                if result == "unexpected":
                    with self.assertRaisesRegex(ValueError, "safely removed"):
                        self.retire()
                    self.verify.assert_not_called()
                else:
                    self.assertEqual(self.retire()["status"], result)
                    self.verify.assert_called_once_with(self.device, "known", "fallback-agent")
                _, command, payload = self.command.call_args.args
                self.assertIn("/opt/bin", command)
                self.assertEqual(payload, b"ssh-ed25519 fixture-managed-key")
        self.restore.assert_not_called()

    def test_failed_fallback_does_not_restore_an_absent_key_or_claim_unconfirmed_recovery(self):
        self.runs.record_resource(self.run_id, "ssh", self.resource)
        self.verify.side_effect = ValueError("fallback failed")
        self.command.side_effect = [(0, b""), (0, b"absent"), (0, b""), (0, b"removed")]
        with self.assertRaisesRegex(ValueError, "fallback failed"):
            self.retire()
        self.restore.assert_not_called()
        self.restore.return_value = b"unknown"
        with self.assertRaisesRegex(ValueError, "could not be restored"):
            self.retire()
        self.restore.assert_called_once_with("channel", "install_key.py", b"ssh-ed25519 fixture-managed-key", entware=True)
