import json
import os
import sys
import unittest
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from onboardrr import goku_retirement as retirement
from onboardrr.inventory import PROFILE, Inventory
from onboardrr.periphery import COMPOSE, COMPOSE_ROOT, TEMPLATE
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore


class MountBoundaryTest(unittest.TestCase):
    def test_linux_mount_table_decodes_escaped_names_and_fails_closed_if_incomplete(self):
        root = "1 0 0:1 / / rw - ext4 /dev/example rw"
        nested = r"2 1 0:2 / /parent/lab/data\040volume rw - nfs nas:/share rw"
        with patch.object(sys, "platform", "linux"), patch.object(Path, "read_text") as read:
            read.return_value = f"{root}\n{nested}\n"
            self.assertEqual(retirement.mount_points(), {Path("/"), Path("/parent/lab/data volume")})
            for table in ("", nested, f"{root}\ntruncated"):
                with self.subTest(table=table), self.assertRaisesRegex(ValueError, "Linux mount table"):
                    read.return_value = table
                    retirement.mount_points()

    def test_macos_retries_a_growing_table_and_rejects_incomplete_results(self):
        def growing_table(entries, size, flags):
            if entries is None:
                return 1
            if getfsstat.call_count == 2:
                return len(entries)
            entries[0].mount_path = b"/"
            entries[1].mount_path = b"/Volumes/shared NAS"
            return 2

        with patch("ctypes.CDLL") as library, patch.object(sys, "platform", "darwin"):
            getfsstat = getattr(library.return_value, "getfsstat$INODE64")
            getfsstat.side_effect = growing_table
            self.assertEqual(retirement.mount_points(), {Path("/"), Path("/Volumes/shared NAS")})
            for replies in ([-1], [1, 1], [1, 9] * 3):
                getfsstat.side_effect = replies
                with self.subTest(replies=replies), self.assertRaisesRegex(ValueError, "macOS mount table"):
                    retirement.mount_points()

    def test_unsupported_platform_cannot_assume_a_directory_has_no_nested_mounts(self):
        with patch.object(sys, "platform", "other"), self.assertRaisesRegex(ValueError, "mount boundaries"):
            retirement.mount_points()

    def test_mount_probe_requires_boolean_detachment_for_every_recorded_path(self):
        with (patch("onboardrr.ssh.load_public_key"),
              patch("onboardrr.ssh.agent_identity", return_value=nullcontext()),
              patch("onboardrr.ssh.connect", return_value=nullcontext()),
              patch("onboardrr.ssh.script") as probe):
            for value, expected in ((True, True), (False, False), (1, False), ("true", False)):
                with self.subTest(value=value):
                    probe.return_value = json.dumps({"detached": {"/mnt/lab": value}})
                    self.assertIs(retirement.check_host_mounts({}, Path("trusted"), Path("key.pub"), ["/mnt/lab"]),
                                  expected)
            for report in ([], {"detached": {}}, {"detached": {"/mnt/lab": True}, "compose_mount": None}):
                with self.subTest(report=report):
                    probe.return_value = json.dumps(report)
                    self.assertFalse(retirement.check_host_mounts({}, Path("trusted"), Path("key.pub"),
                                                                  ["/mnt/lab"], include_compose=True))


class GokuRetirementTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.database = root / "inventory.sqlite3"
        self.device = Inventory(self.database).add("lab", "lab.local", "operator", 22, PROFILE)
        self.runs = RunStore(self.database)
        self.run_id = self.runs.open("lab")["id"]
        self.runs.complete_step(self.run_id, "ssh")
        self.runs.complete_step(self.run_id, "komodo-registration")
        self.compose = root / "compose"
        self.folder = self.compose / "lab"
        self.folder.mkdir(parents=True)
        self.komodo, self.pangolin = Mock(), Mock()
        self.komodo._request.return_value = []
        self.pangolin.site.return_value = None
        self.mounts = self.enterContext(patch.object(retirement, "mount_points", return_value={Path("/")}))
        self.detached = self.enterContext(patch.object(retirement, "check_host_mounts", return_value=True))

    def record(self, kind, reference, ownership=Ownership.CREATED, digest=None):
        self.runs.record_resource(self.run_id, "goku-files", Resource(kind, reference, ownership, content_sha256=digest))

    def stage(self, filename):
        path = self.folder / filename
        path.write_text(f"managed {filename}\n")
        self.record(ResourceKind.GOKU_FILE, f"{COMPOSE_ROOT}/lab/{filename}", digest=sha256(path.read_bytes()).hexdigest())
        return path

    def retire(self, *, apply=True):
        result = retirement.retire_goku_files(
            self.database, self.device, self.komodo, compose_root=self.compose,
            known_hosts=Path("trusted"), public_key=Path("fixture.pub"), apply=apply,
        )
        return {Path(item["reference"]).name: item["status"] for item in result["files"]}

    def purge(self, roots):
        return retirement.purge_goku(
            self.database, self.device, self.komodo, self.pangolin, roots=roots,
            known_hosts=Path("trusted"), public_key=Path("fixture.pub"),
        )

    def test_edit_to_second_file_during_detachment_preserves_the_whole_pair(self):
        manifest, template = self.stage(COMPOSE), self.stage(TEMPLATE)

        def edit(*args, **kwargs):
            template.write_text("operator edit")
            return True

        self.detached.side_effect = edit
        with self.assertRaisesRegex(ValueError, "file changed"):
            self.retire()
        self.assertTrue(manifest.is_file())
        self.assertEqual(template.read_text(), "operator edit")

    def test_interrupted_removal_resumes_only_the_remaining_digest_verified_file(self):
        self.stage(COMPOSE)
        template = self.stage(TEMPLATE)
        unrelated = self.folder / "operator-data"
        unrelated.write_text("unchanged")
        unlink = os.unlink

        def interrupt(filename, *, dir_fd):
            if filename == TEMPLATE:
                raise PermissionError("share now read-only")
            unlink(filename, dir_fd=dir_fd)

        with patch.object(os, "unlink", side_effect=interrupt), self.assertRaisesRegex(PermissionError, "read-only"):
            self.retire()
        self.assertTrue(template.exists())
        self.assertEqual(self.retire(apply=False), {COMPOSE: "absent", TEMPLATE: "eligible"})
        self.assertEqual(self.retire(), {COMPOSE: "absent", TEMPLATE: "removed"})
        self.assertEqual(self.retire(), {COMPOSE: "absent", TEMPLATE: "absent"})
        self.assertEqual(self.detached.call_count, 2)
        self.assertEqual(unrelated.read_text(), "unchanged")

    def test_replacement_during_first_unlink_prevents_removal_of_the_replacement(self):
        self.stage(COMPOSE)
        template = self.stage(TEMPLATE)
        unlink = os.unlink

        def replace(filename, *, dir_fd):
            unlink(filename, dir_fd=dir_fd)
            if filename == COMPOSE:
                template.rename(self.folder / "previous")
                template.write_text("operator edit")

        with patch.object(os, "unlink", side_effect=replace), self.assertRaisesRegex(ValueError, "file changed"):
            self.retire()
        self.assertEqual(template.read_text(), "operator edit")
        self.assertEqual(self.retire(), {COMPOSE: "absent", TEMPLATE: "changed"})

    def test_unrelated_records_and_reused_or_unverified_files_never_trigger_remote_checks(self):
        self.record(ResourceKind.GOKU_FILE, f"{COMPOSE_ROOT}/other/{COMPOSE}")
        self.record(ResourceKind.GOKU_FILE, f"{COMPOSE_ROOT}/lab/operator-data")
        with self.assertRaisesRegex(ValueError, "no Periphery files"):
            self.retire()
        self.record(ResourceKind.GOKU_FILE, f"{COMPOSE_ROOT}/lab/{TEMPLATE}", Ownership.REUSED)
        self.record(ResourceKind.GOKU_FILE, f"{COMPOSE_ROOT}/lab/{COMPOSE}")
        self.assertEqual(self.retire(), {COMPOSE: "unverified", TEMPLATE: "preserved"})
        self.mounts.assert_not_called()
        self.detached.assert_not_called()

    def test_read_permission_failure_cannot_be_reported_as_an_absent_file(self):
        manifest = self.stage(COMPOSE)
        with patch.object(retirement, "open", side_effect=PermissionError, create=True), self.assertRaises(PermissionError):
            self.retire()
        self.detached.assert_not_called()
        self.assertTrue(manifest.is_file())

    def test_nonregular_or_shared_file_prevents_removing_the_other_file(self):
        manifest, template = self.stage(COMPOSE), self.stage(TEMPLATE)
        template.unlink()
        template.mkdir()
        self.assertEqual(self.retire(), {COMPOSE: "eligible", TEMPLATE: "changed"})
        template.rmdir()
        template.write_text(f"managed {TEMPLATE}\n")
        (self.folder / "other").hardlink_to(template)
        self.assertEqual(self.retire(), {COMPOSE: "eligible", TEMPLATE: "changed"})
        self.detached.assert_not_called()
        self.assertTrue(manifest.exists())

    def test_aliasing_two_shares_cannot_bypass_preservation_of_reused_data(self):
        self.record(ResourceKind.GOKU_DIRECTORY, f"{COMPOSE_ROOT}/lab")
        self.record(ResourceKind.GOKU_DIRECTORY, f"{retirement.DATA_ROOT}/lab", Ownership.REUSED)
        self.record(ResourceKind.MOUNT, f"{retirement.DATA_ROOT}/lab")
        alias = self.compose.parent / "data"
        alias.symlink_to(self.compose, target_is_directory=True)
        kept = self.folder / "operator-data"
        kept.write_text("unrelated")
        nested = self.folder / "data"
        nested.mkdir()
        for root in (alias, nested):
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "overlap"):
                self.purge({COMPOSE_ROOT: self.compose, retirement.DATA_ROOT: root})
        self.assertEqual(kept.read_text(), "unrelated")

    def test_purge_separates_distinct_shares_and_marks_only_the_removed_children_absent(self):
        data = self.compose.parent / "data"
        (data / "lab").mkdir(parents=True)
        self.record(ResourceKind.GOKU_DIRECTORY, f"{COMPOSE_ROOT}/lab")
        self.record(ResourceKind.GOKU_DIRECTORY, f"{retirement.DATA_ROOT}/lab", Ownership.REUSED)
        self.record(ResourceKind.MOUNT, "/mnt/lab")
        self.stage(COMPOSE)
        report = self.purge({COMPOSE_ROOT: self.compose, retirement.DATA_ROOT: data})
        statuses = {item["reference"]: item["status"] for item in report["actions"]}
        self.assertEqual(statuses[f"{COMPOSE_ROOT}/lab"], "removed")
        self.assertEqual(statuses[f"{COMPOSE_ROOT}/lab/{COMPOSE}"], "absent")
        self.assertEqual(statuses[f"{retirement.DATA_ROOT}/lab"], "preserved")
        self.assertTrue((data / "lab").is_dir())
        self.assertFalse(self.folder.exists())

    def test_purge_requires_known_roots_and_a_recorded_owned_directory(self):
        self.record(ResourceKind.GOKU_DIRECTORY, f"{COMPOSE_ROOT}/lab", Ownership.REUSED)
        for root, message in (("/other", "supported Goku"), (COMPOSE_ROOT, "device-owned")):
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, message):
                self.purge({root: self.compose})
        self.komodo._request.assert_not_called()
        self.detached.assert_not_called()
        self.assertTrue(self.folder.exists())

    def test_unsafe_names_symlink_targets_and_unsupported_removal_are_rejected(self):
        self.device["name"] = "../lab"
        with self.assertRaisesRegex(ValueError, "directory name"):
            self.retire()
        with self.assertRaisesRegex(ValueError, "directory name"):
            retirement.purge_directory(self.compose, "../lab")
        alias = self.compose / "alias"
        alias.symlink_to(self.folder, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "not a directory"):
            retirement.purge_directory(self.compose, "alias")
        with (patch.object(retirement.shutil.rmtree, "avoids_symlink_attacks", False),
              self.assertRaisesRegex(ValueError, "symlink-safe")):
            retirement.purge_directory(self.compose, "lab")
        self.assertTrue(self.folder.is_dir())
