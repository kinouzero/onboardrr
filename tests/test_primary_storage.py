import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from onboardrr.__main__ import main
from onboardrr.http_json import HttpStatusError
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.primary_storage import (
    select_primary_storage,
    ssh_destination,
    storage_endpoint,
)
from onboardrr.secrets import deployment_kv_path, storage_smb_record
from onboardrr.tui import command_args


class PrimaryStorageTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.inventory = Inventory(Path(directory) / "inventory.sqlite3")
        self.inventory.add("goku", "192.168.1.20", "operator", 22, NAS_PROFILE)
        self.inventory.add("luffy", "luffy.local", "storage-admin", 2222, NAS_PROFILE)
        self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        self.bao = self.enterContext(patch("onboardrr.primary_storage.configured_openbao", return_value=Mock())).return_value

    def select(self, name, ip=None, *, apply=True):
        return select_primary_storage(self.inventory, name, ip, apply=apply)

    def test_explicit_alternate_storage_never_inherits_the_primary_login_or_mount_ip(self):
        defaults = {"ONBOARDRR_GOKU_HOST": "old.local", "ONBOARDRR_GOKU_MOUNT_HOST": "192.168.1.12"}
        with patch.dict("os.environ", defaults):
            fallback = storage_endpoint(self.inventory.database)
            self.assertEqual((fallback.host, fallback.mount_host), ("old.local", "192.168.1.12"))
            self.bao.fields_with_version.return_value = ({"value": "192.168.1.20"}, 1)
            self.select("goku")
            other = storage_endpoint(self.inventory.database, override="alternate.local")
        self.assertEqual(other.ssh_args(), ["alternate.local"])
        self.assertEqual(other.mount_sources("lab"), ("//alternate.local/compose", "alternate.local:/onboardrr-lab"))

    def test_switch_routes_to_inventory_ssh_and_publishes_the_shared_ip(self):
        self.bao.fields_with_version.side_effect = [({"value": "192.168.1.20"}, 2), ({"value": "192.168.1.20"}, 2)]
        self.bao.read.return_value = ("192.168.1.21",)
        self.assertEqual(self.select("goku")["status"], "applied")
        self.assertEqual(self.select("luffy", "192.168.1.21", apply=False)["previous"], "goku")
        self.bao.patch.assert_not_called()
        self.assertEqual(self.select("luffy", "192.168.1.21")["status"], "applied")
        self.bao.patch.assert_called_once_with("storage/IP", {"value": "192.168.1.21"}, version=2)
        target = storage_endpoint(self.inventory.database)
        self.assertEqual(ssh_destination(target), ["-p", "2222", "-l", "storage-admin", "luffy.local"])
        self.assertEqual(target.mount_sources("lab"), ("//192.168.1.21/compose", "192.168.1.21:/onboardrr-lab"))
        custom = ("//luffy/compose", "luffy.local:/custom")
        self.assertEqual(target.mount_sources("lab", *custom), custom)
        self.assertEqual(storage_endpoint(self.inventory.database, override="192.168.1.21"), target)
        with self.assertRaisesRegex(ValueError, "selected primary"):
            target.mount_sources("lab", cifs="//goku.local/compose")
        for source in ("goku.local:/onboardrr-lab", "luffy.local:relative"):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "NFS source"):
                target.mount_sources("lab", nfs=source)
        with self.assertRaisesRegex(ValueError, "another primary"):
            self.inventory.set_profile("luffy", PROFILE)

    def test_denied_write_preserves_the_previous_nas(self):
        self.bao.fields_with_version.return_value = ({"value": "192.168.1.20"}, 2)
        self.select("goku")
        self.bao.patch.side_effect = HttpStatusError("OpenBao", "patch", 403)
        with self.assertRaisesRegex(ValueError, "services/data/storage/IP"):
            self.select("luffy", "192.168.1.21")
        self.assertEqual(storage_endpoint(self.inventory.database).name, "goku")
        self.bao.read.assert_not_called()

    def test_initial_selection_requires_confirmation_and_blocks_conflicting_retries(self):
        self.bao.fields_with_version.side_effect = [
            HttpStatusError("OpenBao", "read", 404), ({"value": "192.168.1.21"}, 1),
        ]
        self.bao.read.return_value = ("192.168.1.99",)
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.select("luffy", "192.168.1.21")
        self.assertIsNone(self.inventory.primary_storage())
        self.assertEqual(self.inventory.primary_storage(pending=True)["name"], "luffy")
        for name, address in (("luffy", "192.168.1.22"), ("goku", "192.168.1.20")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "pending storage switch"):
                self.select(name, address)
        self.assertEqual(self.select("luffy")["ipv4"], "192.168.1.21")
        self.assertIsNone(self.inventory.primary_storage(pending=True))
        self.bao.create.assert_called_once_with("storage/IP", {"value": "192.168.1.21"})
        self.bao.patch.assert_not_called()

    def test_unknown_write_outcome_locks_storage_until_the_same_switch_is_confirmed(self):
        self.bao.fields_with_version.return_value = ({"value": "192.168.1.20"}, 2)
        self.select("goku")
        self.bao.patch.side_effect = [HttpStatusError("OpenBao", "patch", code) for code in (503, 403)]
        for error, reason in ((HttpStatusError, "HTTP 503"), (ValueError, "services/data/storage/IP")):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(error, reason):
                    self.select("luffy", "192.168.1.21")
                self.assertEqual(storage_endpoint(self.inventory.database, allow_pending=True).name, "goku")
                with self.assertRaisesRegex(ValueError, "pending storage switch"):
                    storage_endpoint(self.inventory.database)
        self.bao.fields_with_version.return_value = ({"value": "192.168.1.21"}, 3)
        self.select("luffy")
        self.assertEqual(storage_endpoint(self.inventory.database).name, "luffy")

    def test_preview_needs_no_vault_and_read_denial_cannot_be_treated_as_a_missing_record(self):
        with patch("onboardrr.primary_storage.configured_openbao", return_value=None):
            self.assertEqual(self.select("goku", apply=False)["status"], "preview")
            with self.assertRaisesRegex(ValueError, "Configure OpenBao"):
                self.select("goku")
        self.bao.fields_with_version.side_effect = HttpStatusError("OpenBao", "read", 403)
        with self.assertRaisesRegex(ValueError, "services/data/storage/IP"):
            self.select("goku")
        self.assertFalse(self.inventory.storage_roles())
        self.bao.create.assert_not_called()
        self.bao.patch.assert_not_called()

    def test_changed_ssh_endpoint_while_reading_the_vault_invalidates_the_selection(self):
        def change_host(*args):
            self.inventory.set_host("luffy", "other.local")
            return {"value": "192.168.1.20"}, 2

        self.bao.fields_with_version.side_effect = change_host
        with self.assertRaisesRegex(ValueError, "NAS changed"):
            self.select("luffy", "192.168.1.21")
        self.assertFalse(self.inventory.storage_roles())
        self.bao.patch.assert_not_called()

    def test_retry_finishes_an_interrupted_switch_without_writing_the_ip_again(self):
        self.bao.fields_with_version.side_effect = [
            ({"value": "192.168.1.20"}, 2), ({"value": "192.168.1.21"}, 3),
        ]
        self.bao.read.side_effect = OSError("connection lost after the patch")
        with self.assertRaisesRegex(OSError, "connection lost"):
            self.select("luffy", "192.168.1.21")
        self.assertIsNone(self.inventory.primary_storage())
        with self.assertRaisesRegex(ValueError, "pending storage switch"):
            storage_endpoint(self.inventory.database)
        self.assertEqual(self.select("luffy")["status"], "applied")
        self.bao.patch.assert_called_once()
        self.assertEqual(storage_endpoint(self.inventory.database).name, "luffy")

    def test_split_smb_credentials_and_cli_action_are_specific_to_the_nas(self):
        with patch.dict("os.environ", {"ONBOARDRR_BAO_LAYOUT": "split"}):
            path = storage_smb_record("luffy")
            self.assertEqual(deployment_kv_path("onboardrr", path, layout="split"), "hosts/data/luffy/smb")
        options = {"argument": "", "public_key": "", "known_hosts": "", "run_id": ""}
        self.assertEqual(command_args("storage-nas", self.inventory.get("luffy"), "--ipv4 192.168.1.21", apply=True,
                                      **options),
                         ["set-storage-nas", "luffy", "--apply", "--ipv4", "192.168.1.21"])
        with self.assertRaisesRegex(ValueError, "NAS profile"):
            self.select("lab", "192.168.1.30")

    def test_periphery_cli_routes_staging_to_the_selected_storage(self):
        self.bao.fields_with_version.return_value = ({"value": "192.168.1.21"}, 1)
        self.select("luffy", "192.168.1.21")
        with (redirect_stdout(io.StringIO()),
              patch("onboardrr.cli_deploy.stage_goku_files", return_value={}) as stage):
            status = main(["--database", str(self.inventory.database), "periphery", "lab", "--ipv4", "192.168.1.40"])
        self.assertEqual(status, 0)
        device, address, target, _ = stage.call_args.args
        self.assertEqual((device["name"], address, target.name, target.host), ("lab", "192.168.1.40", "luffy", "luffy.local"))
        self.assertEqual(stage.call_args.kwargs["nfs_export"], "/onboardrr-lab")
