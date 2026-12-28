import io
import json
import os
import runpy
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, call, mock_open, patch

from onboardrr import ssh
from onboardrr.inventory import PROFILE, SERVER_PROFILE
from onboardrr.remote import usb_storage
from onboardrr.storage import device_lock
from onboardrr.tui import command_args
from onboardrr.usb_storage import configure

ALIAS = "/dev/disk/by-id/usb-fixture-part2"
NODE = {"name": "/dev/sda2", "type": "part", "size": "100G", "fstype": "exfat",
        "uuid": "ABCD-1234", "ro": False, "mountpoints": [None], "parttype": "data"}


class USBControllerTest(unittest.TestCase):
    def setUp(self):
        self.device = {"id": "test", "profile": PROFILE, "name": "lab", "ssh_user": "operator"}
        self.database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db"
        self.key = self.enterContext(patch.object(ssh, "load_public_key"))
        self.enterContext(patch.object(ssh, "agent_identity"))
        self.enterContext(patch.object(ssh, "connect"))
        self.command = self.enterContext(patch.object(ssh, "command"))
        self.password = Mock(return_value=None)

    def configure(self, **options):
        return configure(self.database, self.device, "known_hosts", "key.pub",
                         password_provider=self.password, **options)

    def test_preview_discovers_remote_volumes_without_sudo_or_mutating_the_host(self):
        def preview(client, command, payload, timeout):
            self.assertTrue(command.startswith("python3 -c "))
            request = json.loads(payload)
            self.assertFalse(request["apply"])
            return 0, json.dumps(usb_storage.handle(request))

        self.command.side_effect = preview
        with (
            patch.object(usb_storage.pwd, "getpwnam", return_value=Mock(pw_dir=str(self.database.parent))),
            patch.object(usb_storage, "tree", return_value=[]),
            patch.object(usb_storage, "candidates", return_value=[(ALIAS, dict(NODE, label="SSD"))]),
        ):
            result = self.configure()
        self.assertEqual(result["device"], "lab")
        self.assertEqual(Path(result["mountpoint"]), self.database.parent.resolve() / "ssd")
        self.assertEqual(result["usb_devices"][0]["path"], ALIAS)
        self.command.assert_called_once()
        self.password.assert_not_called()

    def test_invalid_or_unconfirmed_actions_stop_before_ssh(self):
        for options in [
            {}, {"format_volume": True, "usb_device": ALIAS, "confirm_device": "/dev/sda1"},
            {"unmount": True, "usb_device": ALIAS, "mountpoint": "/mnt/disk"},
            {"unmount": True, "usb_device": ALIAS, "format_volume": True, "confirm_device": ALIAS},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.configure(apply=True, **options)
        self.device["profile"] = SERVER_PROFILE
        with self.assertRaisesRegex(ValueError, "Raspberry Pi"):
            self.configure()
        self.key.assert_not_called()

    def test_format_carries_identity_and_confirmation_without_putting_password_in_command(self):
        self.password.return_value = "fixture password"
        self.command.side_effect = [(0, "1001\n202\n"), (0, '{"status":"mounted"}')]
        result = self.configure(usb_device=ALIAS, format_volume=True, confirm_device=ALIAS, apply=True)
        self.assertEqual(result["status"], "mounted")
        _, command, payload = self.command.call_args.args
        self.assertNotIn(self.password.return_value, command)
        password, request = payload.split(b"\n", 1)
        self.assertEqual(password.decode(), self.password.return_value)
        self.assertEqual(json.loads(request), {
            "operator": "operator", "uid": 1001, "gid": 202, "confirm_device": ALIAS, "usb_device": ALIAS,
            "format": True, "unmount": False, "mountpoint": None, "apply": True,
        })

    def test_busy_device_and_invalid_operator_prevent_remote_changes(self):
        with device_lock(self.database, self.device), self.assertRaisesRegex(ValueError, "already running"):
            self.configure(usb_device=ALIAS, apply=True)
        self.command.assert_not_called()
        self.command.return_value = 0, "1000 unknown"
        with self.assertRaisesRegex(ValueError, "operator"):
            self.configure(usb_device=ALIAS, apply=True)
        self.command.assert_called_once()
        self.password.assert_not_called()

    def test_remote_failure_releases_lock_for_a_retry_with_noninteractive_sudo(self):
        self.command.side_effect = [(0, "0\n0"), (0, '{"error":"Volume busy"}'),
                                    (0, "1000\n1000"), (1, "untrusted ssh diagnostics")]
        with self.assertRaisesRegex(ValueError, "Volume busy"):
            self.configure(usb_device=ALIAS, apply=True, unmount=True)
        self.password.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Verify sudo") as failure:
            self.configure(usb_device=ALIAS, apply=True, unmount=True)
        self.assertNotIn("untrusted", str(failure.exception))
        _, command, payload = self.command.call_args.args
        self.assertTrue(command.startswith("sudo -n -- "))
        self.assertTrue(json.loads(payload)["unmount"])


class USBStorageTest(unittest.TestCase):
    def test_device_alias_must_still_resolve_to_the_same_block_device(self):
        node = {**NODE, "maj:min": "8:2"}
        info = Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 2))
        with patch.object(Path, "stat", return_value=info) as lookup:
            usb_storage.assert_current(ALIAS, node)
            info.st_mode = stat.S_IFREG
            with self.assertRaisesRegex(ValueError, "changed"):
                usb_storage.assert_current(ALIAS, node)
            info.st_mode = stat.S_IFBLK
            info.st_rdev = os.makedev(8, 3)
            with self.assertRaisesRegex(ValueError, "changed"):
                usb_storage.assert_current(ALIAS, node)
            lookup.side_effect = FileNotFoundError
            with self.assertRaisesRegex(ValueError, "disconnected"):
                usb_storage.assert_current(ALIAS, node)

    def test_detects_stacked_mounts_at_exact_escaped_path_and_protects_system_subtrees(self):
        info = (
            "1 0 0:1 / /media/USB\\040Disk rw - autofs systemd-1 rw\n"
            "2 1 8:2 / /media/USB\\040Disk rw - exfat /dev/sda2 rw\n"
            "3 0 8:3 / /media/USB\\040Disk2 rw - ext4 /dev/sda3 rw\n"
        )
        with patch.object(Path, "read_text", return_value=info):
            self.assertEqual(usb_storage.mount_types("/media/USB Disk"), ["autofs", "exfat"])
        disk = {"children": [NODE, {"mountpoints": ["/var/lib/docker"]}]}
        self.assertTrue(usb_storage.system_disk(disk, Path("/home/operator")))
        removable = {"mountpoints": ["/media/operator/data", "/mnt/backups"]}
        self.assertFalse(usb_storage.system_disk(removable, Path("/home/operator")))
        removable["mountpoints"].append("/boot/firmware")
        self.assertTrue(usb_storage.system_disk(removable, Path("/home/operator")))

    def test_candidates_exclude_efi_and_usb_system_disks(self):
        class Alias:
            def __init__(self, name, device):
                self.name, self.device = name, device

            def __str__(self):
                return "/dev/disk/by-id/" + self.name

            def __lt__(self, other):
                return self.name < other.name

            def is_symlink(self):
                return True

            def resolve(self):
                return self.device

        aliases = [Alias("usb-fixture-part1", "/dev/sda1"), Alias("usb-fixture-part2", "/dev/sda2"),
                   Alias("usb-system-part1", "/dev/sdb1")]
        efi = {**NODE, "name": "/dev/sda1", "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"}
        system = {**NODE, "name": "/dev/sdb1", "mountpoints": ["/"]}
        disks = [{"type": "disk", "tran": "usb", "children": children} for children in ([efi, NODE], [system])]
        with patch.object(usb_storage, "BY_ID") as by_id:
            by_id.glob.return_value = aliases
            self.assertEqual(list(usb_storage.candidates(disks)), [(ALIAS, NODE)])

    def test_format_requires_exact_confirmation_and_stops_when_unmount_fails(self):
        request = {"apply": True, "confirm_device": "wrong", "mountpoint": "/home/operator/ssd",
                   "uid": 1000, "gid": 1000}
        node = {**NODE, "mountpoints": ["/media/operator/disk"]}
        preview = usb_storage.format_volume({**request, "apply": False}, ALIAS, node, [node])
        self.assertEqual(preview["previous_mountpoints"], ["/media/operator/disk"])
        with patch.object(usb_storage, "run") as run, patch.object(usb_storage, "assert_current"):
            with self.assertRaisesRegex(ValueError, "exact"):
                usb_storage.format_volume(request, ALIAS, node, [node])
            request["confirm_device"] = ALIAS
            run.assert_not_called()
            with (tempfile.TemporaryDirectory() as directory,
                  patch.object(usb_storage, "FSTAB", Path(directory) / "fstab"),
                  patch.object(usb_storage, "mount_configuration") as configure,
                  patch.object(usb_storage, "unmount_volume") as unmount,
                  patch.object(usb_storage, "activate_mount") as activate):
                usb_storage.FSTAB.write_text("")
                configure.side_effect = ValueError("Mount point is occupied")
                with self.assertRaisesRegex(ValueError, "occupied"):
                    usb_storage.format_volume(request, ALIAS, node, [node])
                unmount.assert_not_called()
                run.assert_not_called()
                configure.side_effect = None
                unmount.side_effect = ValueError("Volume is busy")
                with self.assertRaisesRegex(ValueError, "busy"):
                    usb_storage.format_volume(request, ALIAS, node, [node])
                run.assert_not_called()
                unmount.side_effect = None
                report = usb_storage.format_volume(request, ALIAS, node, [node])
                activate.assert_called_once_with({**NODE, "fstype": "ext4", "uuid": report["uuid"], "mountpoints": []},
                                                 request["mountpoint"], configure.return_value)
                activate.side_effect = ValueError("Mount failed")
                incomplete = usb_storage.format_volume(request, ALIAS, node, [node])
                self.assertFalse(incomplete["mounted"])
                self.assertIn("Use Mount USB storage to retry", incomplete["blockers"][0])
            run.assert_any_call("/usr/sbin/mkfs.ext4", "-F", "-U", report["uuid"], "-E",
                                "nodiscard,root_owner=1000:1000", ALIAS, timeout=240, env=ANY)
            formats = [operation for operation in run.call_args_list if operation.args[0] == "/usr/sbin/mkfs.ext4"]
            self.assertTrue(all(operation.kwargs["env"]["UNIX_IO_NOZEROOUT"] == "1" for operation in formats))
            self.assertEqual(report["status"], "formatted")
            self.assertTrue(report["mounted"])

    def test_format_unmounts_then_replaces_the_managed_uuid_and_remounts(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            target = str(base / "ssd")
            fstab = base / "fstab"
            unrelated = "# existing config\nUUID=0123-4567 /mnt/other exfat defaults 0 0\n"
            original = unrelated + f"UUID={NODE['uuid']} {target} exfat defaults,x-systemd.automount 0 0 # onboardrr-usb\n"
            fstab.write_text(original)
            request = {"apply": True, "confirm_device": ALIAS, "mountpoint": target, "uid": 1000, "gid": 1000}
            node = {**NODE, "mountpoints": [target]}
            operations = []

            def unmount(*args):
                operations.append("unmount")

            def run(*args, **kwargs):
                if args[0] == "/usr/sbin/mkfs.ext4":
                    operations.append("format")
                if args[0] == "systemd-escape":
                    return "mount-target.mount"
                if args[:2] == ("systemctl", "start"):
                    operations.append("remount")
                return ""

            with (patch.object(usb_storage, "FSTAB", fstab),
                  patch.object(usb_storage, "mount_types", return_value=[]),
                  patch.object(usb_storage, "assert_current"),
                  patch.object(usb_storage, "unmount_volume", side_effect=unmount),
                  patch.object(usb_storage, "run", side_effect=run)):
                report = usb_storage.format_volume(request, ALIAS, node, [node])
            self.assertTrue(report["mounted"])
            self.assertEqual(operations, ["unmount", "format", "remount"])
            new_contents = fstab.read_text()
            self.assertTrue(new_contents.startswith(unrelated))
            self.assertNotIn(f"UUID={NODE['uuid']}", new_contents)
            self.assertIn(f"UUID={report['uuid']}\t{target}\text4\t", new_contents)

    def test_format_write_failure_preserves_fstab_and_reports_a_disconnected_device(self):
        request = {"apply": True, "confirm_device": ALIAS, "mountpoint": "/home/operator/ssd",
                   "uid": 1000, "gid": 1000}
        for disconnect, expected in ((False, "Check the host's disk logs"), (True, "disconnected")):
            with (self.subTest(disconnect=disconnect),
                  patch.object(usb_storage, "mount_configuration"),
                  patch.object(usb_storage, "unmount_volume"),
                  patch.object(usb_storage, "assert_current") as identity,
                  patch.object(usb_storage, "run", side_effect=ValueError("mkfs: Input/output error")) as run,
                  patch.object(usb_storage, "write_fstab") as write,
                  patch.object(usb_storage, "activate_mount") as mount):
                identity.side_effect = [None, ValueError("The selected USB device was disconnected.") if disconnect else None]
                report = usb_storage.format_volume(request, ALIAS, NODE, [NODE])
                self.assertEqual(report["status"], "format-incomplete")
                self.assertFalse(report["mounted"])
                self.assertIn(expected, report["blockers"][0])
                self.assertIn("may be incomplete", report["blockers"][0])
                self.assertIn("Input/output error", report["format_error"])
                self.assertEqual(run.call_count, 1)
                write.assert_not_called()
                mount.assert_not_called()

    def test_default_mountpoint_is_shared_by_mount_and_format(self):
        home = Path("/srv/users/pi-operator")
        request = {"apply": False, "operator": "pi-operator", "usb_device": ALIAS}
        with (patch.object(usb_storage.pwd, "getpwnam") as account,
              patch.object(usb_storage, "tree", return_value=[NODE]),
              patch.object(usb_storage, "candidates", return_value=[(ALIAS, NODE)]),
              patch.object(usb_storage, "run", return_value="ID_USB_VENDOR_ID=abcd\nID_USB_MODEL_ID=1234\n")):
            account.return_value.pw_dir = str(home)
            for format_volume in (False, True):
                report = usb_storage.handle({**request, "format": format_volume})
                self.assertEqual(report["mountpoint"], str(home / "ssd"))
        self.assertEqual(usb_storage.resolve_mountpoint(home, "~/backup"), str(home / "backup"))
        self.assertEqual(usb_storage.resolve_mountpoint(home, "/mnt/ssd"), "/mnt/ssd")
        self.assertFalse(usb_storage.system_disk({"mountpoints": [str(home / "ssd")]}, home))
        self.assertTrue(usb_storage.system_disk({"mountpoints": [str(home)]}, home))

    def test_boot_quirk_preserves_other_parameters_and_existing_flags(self):
        original = "quiet usb-storage.quirks=abcd:1234:m,152D:1561:t  rootwait\r\n"
        updated = usb_storage.disable_uas_in_cmdline(original)
        self.assertEqual(updated, original.replace("152D:1561:t", "152D:1561:tu"))
        self.assertEqual(usb_storage.disable_uas_in_cmdline(updated), updated)
        self.assertEqual(usb_storage.disable_uas_in_cmdline("quiet usb-storage.quirks=abcd:1234:m\n"),
                         "quiet usb-storage.quirks=abcd:1234:m,152d:1561:u\n")
        for invalid in ("quiet\nrootwait\n", "quiet usb-storage.quirks=malformed\n",
                        "quiet usb-storage.quirks=abcd:1234:m usb-storage.quirks=152d:1561:u\n",
                        "quiet usb-storage.quirks=152d:1561:u,152d:1561:t\n"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                usb_storage.disable_uas_in_cmdline(invalid)

    def test_known_usb_bridge_stages_once_and_blocks_mount_and_format_until_reboot(self):
        base_request = {"operator": "pi-operator", "usb_device": ALIAS, "confirm_device": ALIAS,
                        "apply": False, "format": False}
        original = b"quiet rootwait\n"
        usb_properties = "ID_USB_VENDOR_ID=152d\nID_USB_MODEL_ID=1561\nID_USB_DRIVER="
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            boot = base / "cmdline.txt"
            active = base / "active"
            boot.write_bytes(original)
            boot.chmod(0o640)
            active.write_bytes(original)
            with (patch.object(usb_storage, "BOOT_CMDLINES", (boot,)),
                  patch.object(usb_storage, "ACTIVE_CMDLINE", active),
                  patch.object(usb_storage.Path, "is_mount", return_value=True),
                  patch.object(usb_storage.pwd, "getpwnam") as account,
                  patch.object(usb_storage, "tree", return_value=[NODE]),
                  patch.object(usb_storage, "candidates", return_value=[(ALIAS, NODE)]),
                  patch.object(usb_storage, "run", return_value=usb_properties + "uas\n") as run,
                  patch.object(usb_storage, "assert_current"),
                  patch.object(usb_storage, "mount_volume") as mount,
                  patch.object(usb_storage, "format_volume") as format_volume):
                account.return_value.pw_dir = "/srv/users/pi"
                preview = usb_storage.handle(base_request)
                self.assertTrue(preview["reboot_required"])
                self.assertEqual(boot.read_bytes(), original)
                request = {**base_request, "apply": True}
                applied = usb_storage.handle(request)
                self.assertEqual(applied["status"], "reboot-required")
                self.assertTrue(applied["blockers"])
                self.assertEqual(Path(applied["boot_backup"]).read_bytes(), original)
                self.assertEqual(boot.read_bytes(), b"quiet rootwait usb-storage.quirks=152d:1561:u\n")
                self.assertEqual(boot.stat().st_mode & 0o777, 0o640)
                retry = usb_storage.handle({**request, "format": True})
                self.assertEqual(retry["status"], "reboot-required")
                self.assertNotIn("boot_backup", retry)
                mount.assert_not_called()
                format_volume.assert_not_called()
                active.write_bytes(boot.read_bytes())
                with self.assertRaisesRegex(ValueError, "not using usb-storage"):
                    usb_storage.handle(request)
                run.return_value = usb_properties + "usb-storage\n"
                self.assertIs(usb_storage.handle(request), mount.return_value)
                self.assertIs(usb_storage.handle({**request, "format": True}), format_volume.return_value)
                self.assertEqual(len(list(base.glob("cmdline.txt.onboardrr-before-uas-*"))), 1)

    def test_mount_writes_persistent_entry_once_and_rolls_back_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            target = str(base / "ssd")
            fstab = base / "fstab"
            original = "# keep existing contents\n"
            fstab.write_text(original)
            fstab.chmod(0o640)
            request = {"apply": True, "mountpoint": target, "uid": 1000, "gid": 1000}

            def run(*args, **kwargs):
                if args[0] == "systemd-escape":
                    return "mnt-ssd.mount"
                if args[1] == "start" and fail:
                    raise ValueError("Mount failed")
                return ""

            with (patch.object(usb_storage, "FSTAB", fstab),
                  patch.object(usb_storage, "run", side_effect=run),
                  patch.object(usb_storage, "mount_types", return_value=[]),
                  patch.object(usb_storage, "assert_current")):
                fail = True
                with self.assertRaisesRegex(ValueError, "Mount failed"):
                    usb_storage.mount_volume(request, ALIAS, NODE, [NODE])
                self.assertEqual(fstab.read_text(), original)
                fail = False
                for _ in range(2):
                    report = usb_storage.mount_volume(request, ALIAS, NODE, [NODE])
                    self.assertEqual(report["status"], "mounted")
                contents = fstab.read_text()
                self.assertEqual(contents.count("UUID=ABCD-1234"), 1)
                self.assertIn("nofail,x-systemd.automount", contents)
                self.assertIn("uid=1000,gid=1000", contents)
                self.assertEqual(fstab.stat().st_mode & 0o777, 0o640)
                with self.assertRaisesRegex(ValueError, "another connected device"):
                    usb_storage.mount_volume(request, ALIAS, NODE, [NODE, {**NODE, "name": "/dev/sdb2"}])

    def test_unmount_detaches_desktop_volume_without_forcing(self):
        target = "/media/operator/USB Data"
        node = {**NODE, "mountpoints": [target]}
        with (patch.object(usb_storage, "FSTAB") as fstab,
              patch.object(usb_storage, "mount_types", return_value=["exfat"]),
              patch.object(usb_storage, "current_mounts", side_effect=[{target}, set()]),
              patch.object(usb_storage, "assert_current"), patch.object(usb_storage, "run") as run):
            fstab.read_text.return_value = ""
            preview = usb_storage.unmount_volume({"apply": False}, ALIAS, node)
            self.assertEqual(preview["current_mountpoints"], [target])
            run.assert_not_called()
            report = usb_storage.unmount_volume({"apply": True}, ALIAS, node)
            self.assertEqual(report["status"], "unmounted")
            run.assert_called_once_with("umount", "--all-targets", "--", ALIAS, timeout=30)

    def test_unmount_stops_managed_automount_without_editing_fstab(self):
        target = "/home/operator/ssd"
        with (patch.object(usb_storage, "FSTAB") as fstab,
              patch.object(usb_storage, "mount_types", side_effect=[["autofs"], [], []]),
              patch.object(usb_storage, "current_mounts", return_value=set()),
              patch.object(usb_storage, "assert_current"), patch.object(usb_storage, "run") as run):
            fstab.read_text.return_value = (
                f"UUID=ABCD-1234 {target} exfat defaults,nofail,x-systemd.automount 0 0 # onboardrr-usb\n"
            )
            run.return_value = "home-operator-ssd\n"
            self.assertEqual(usb_storage.unmount_volume({"apply": True}, ALIAS, NODE)["status"], "unmounted")
            self.assertEqual(usb_storage.unmount_volume({"apply": True}, ALIAS, NODE)["status"], "already-unmounted")
            self.assertEqual(run.call_args_list, [
                call("systemd-escape", "--path", target),
                call("systemctl", "stop", "home-operator-ssd.mount", "home-operator-ssd.automount", timeout=30),
            ])
            self.assertTrue(all(operation == call.read_text() for operation in fstab.mock_calls))

    def test_tui_mount_unmount_and_format_use_separate_actions(self):
        device = {"name": "fly", "profile": "raspberry-pi"}
        options = f"--usb-device {ALIAS}"
        mounted = command_args("usb-storage", device, options, apply=True, public_key="zero.pub")
        unmounted = command_args("unmount-usb", device, options, apply=True, public_key="zero.pub")
        formatted = command_args("format-usb", device, options, apply=True, public_key="zero.pub")
        self.assertNotIn("--format", mounted)
        self.assertNotIn("--unmount", mounted)
        self.assertIn("--unmount", unmounted)
        self.assertNotIn("--format", unmounted)
        self.assertIn("--format", formatted)
        with self.assertRaisesRegex(ValueError, "dedicated USB format or unmount action"):
            command_args("usb-storage", device, options + " --format", apply=True, public_key="zero.pub")


class USBRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.home / "ssd"
        self.fstab = self.home / "fstab"
        self.original = "# operator settings\n"
        self.fstab.write_text(self.original)
        self.node = {**NODE, "maj:min": "8:2"}
        self.request = {"apply": True, "mountpoint": str(self.target), "uid": 1001, "gid": 101,
                        "operator": "operator", "usb_device": ALIAS, "confirm_device": ALIAS, "format": False}
        self.enterContext(patch.object(usb_storage, "FSTAB", self.fstab))
        self.current = self.enterContext(patch.object(usb_storage, "assert_current"))
        self.mounts = self.enterContext(patch.object(usb_storage, "mount_types", return_value=[]))
        self.command = self.enterContext(patch.object(subprocess, "run", side_effect=self.execute))

    def execute(self, args, **kwargs):
        output = "ssd.mount\n" if args[0] == "systemd-escape" else ""
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    def mount(self):
        return usb_storage.mount_volume(self.request, ALIAS, self.node, [self.node])

    def test_mount_protects_manual_fstab_entry_for_another_disk_at_the_same_target(self):
        prior = f"UUID=ABCD-BEEF {self.target} ext4 defaults 0 2\n"
        self.fstab.write_text(prior)
        with self.assertRaisesRegex(ValueError, "fstab"):
            self.mount()
        self.assertEqual(self.fstab.read_text(), prior)
        self.command.assert_not_called()

    def test_existing_manual_alias_protects_even_an_unformatted_volume_without_a_uuid(self):
        device = self.home / "device"
        device.touch()
        self.node.update(name=str(device), uuid=None, fstype=None)
        for name in ("alias", "USB Disk", "disk=backup"):
            alias = self.home / name
            alias.symlink_to(device)
            source = str(alias).replace(" ", r"\040")
            original = f"{source} /mnt/manual auto defaults 0 0\n"
            self.fstab.write_text(original)
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "fstab"):
                    usb_storage.format_volume(self.request, ALIAS, self.node, [self.node])
                self.assertEqual(self.fstab.read_text(), original)
                self.command.assert_not_called()

    def test_failed_fstab_owner_preservation_keeps_original_and_cleans_up_temporary_file(self):
        self.fstab.chmod(0o600)
        metadata = self.fstab.stat()
        temporary = Mock(st_uid=metadata.st_uid + 1, st_gid=metadata.st_gid, st_mode=stat.S_IFREG | 0o600)
        with (patch.object(usb_storage.os, "fstat", return_value=temporary),
              patch.object(usb_storage.os, "fchown", side_effect=PermissionError) as chown,
              self.assertRaises(PermissionError)):
            self.mount()
        chown.assert_called_once_with(ANY, metadata.st_uid, metadata.st_gid)
        self.assertEqual(self.fstab.read_text(), self.original)
        self.assertEqual(list(self.home.glob(".onboardrr-fstab-*")), [])
        self.command.assert_not_called()
        self.assertEqual(self.mount()["status"], "mounted")
        self.assertEqual(stat.S_IMODE(self.fstab.stat().st_mode), 0o600)

    def test_mount_preserves_fstab_edits_made_before_the_first_write(self):
        edited = self.original + "# added by operator\n"
        self.current.side_effect = lambda *_: self.fstab.write_text(edited)
        with self.assertRaisesRegex(ValueError, "fstab"):
            self.mount()
        self.assertEqual(self.fstab.read_text(), edited)
        self.command.assert_not_called()

    def test_failed_mount_does_not_undo_a_concurrent_fstab_edit(self):
        edited = self.original + "# updated while starting the unit\n"

        def fail_start(args, **kwargs):
            if args[:2] == ("systemctl", "start"):
                self.fstab.write_text(edited)
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="mount failed")
            return self.execute(args)

        self.command.side_effect = fail_start
        with self.assertRaises(ValueError):
            self.mount()
        self.assertEqual(self.fstab.read_text(), edited)

    def test_mount_retry_after_systemd_timeout_reuses_new_uuid_without_formatting_twice(self):
        old = f"UUID={NODE['uuid']} {self.target} exfat defaults,x-systemd.automount 0 0 # onboardrr-usb\n"
        self.fstab.write_text(self.original + old)

        def timeout(args, **kwargs):
            if args[:2] == ("systemctl", "start"):
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return self.execute(args)

        self.command.side_effect = timeout
        report = usb_storage.format_volume(self.request, ALIAS, self.node, [self.node])
        self.assertEqual(report["status"], "formatted")
        self.assertFalse(report["mounted"])
        self.assertIn("systemctl", report["blockers"][0])
        self.assertEqual(self.fstab.read_text(), self.original)
        self.node.update(uuid=report["uuid"], fstype="ext4")
        self.command.side_effect = self.execute
        self.assertEqual(self.mount()["status"], "mounted")
        self.assertIn(f"UUID={report['uuid']}", self.fstab.read_text())
        self.node["mountpoints"] = [str(self.target)]
        calls = self.command.call_count
        self.assertEqual(self.mount()["status"], "mounted")
        self.assertEqual(self.command.call_count, calls)
        self.assertEqual(sum(op.args[0][0] == "/usr/sbin/mkfs.ext4" for op in self.command.call_args_list), 1)

    def test_format_rejects_protected_volumes_and_generated_uuid_collision_before_unmount(self):
        for changes, reason in (({"ro": True}, "read-only"), ({"fstype": "LVM2_member"}, "storage signature")):
            node = {**self.node, **changes}
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                usb_storage.format_volume(self.request, ALIAS, node, [node])
        with patch.object(usb_storage, "uuid4", return_value=self.node["uuid"]), self.assertRaisesRegex(
            ValueError, "UUID"
        ):
            usb_storage.format_volume(self.request, ALIAS, self.node, [self.node])
        self.command.assert_not_called()

    def test_format_protects_manual_mount_referenced_by_escaped_label(self):
        entry = r"LABEL=USB\040Data /mnt/data exfat defaults 0 0"
        with patch.object(Path, "resolve", autospec=True, return_value=Path(self.node["name"])) as resolve:
            with self.assertRaisesRegex(ValueError, "fstab"):
                usb_storage.remove_formatted_entries(entry, self.node)
            resolve.assert_called_once_with(Path("/dev/disk/by-label/USB Data"))
            for source in ("LABEL=../name", "PARTUUID=..", "OTHER=foo"):
                self.assertFalse(usb_storage.same_source(source, self.node))
            self.assertEqual(resolve.call_count, 1)

    def test_mount_protects_other_filesystems_and_local_data(self):
        self.target.mkdir()
        (self.target / "keep").touch()
        with self.assertRaisesRegex(ValueError, "hiding local data"):
            self.mount()
        self.mounts.return_value = ["autofs"]
        with self.assertRaisesRegex(ValueError, "already mounted"):
            self.mount()
        self.mounts.return_value = []
        self.target.rename(self.home / "data")
        self.target.symlink_to(self.home / "data")
        with self.assertRaisesRegex(ValueError, "real directories"):
            self.mount()
        self.target.unlink()
        self.fstab.rename(self.home / "real")
        self.fstab.symlink_to(self.home / "real")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.mount()
        self.command.assert_not_called()
        self.assertEqual(self.fstab.read_text(), self.original)

    def test_mount_refuses_unsafe_uuid_and_requires_unmount_before_switching_paths(self):
        self.node["uuid"] = "ABCD extra"
        with self.assertRaisesRegex(ValueError, "supported filesystem"):
            self.mount()
        self.node.update(uuid=NODE["uuid"], mountpoints=["/media/external"])
        self.request["apply"] = False
        preview = self.mount()
        self.assertIn("/media/external", preview["blockers"][0])
        self.request["apply"] = True
        with self.assertRaisesRegex(ValueError, "/media/external"):
            self.mount()
        self.command.assert_not_called()

    def test_format_refuses_stacked_mounts_and_stops_if_unmount_does_not_detach_volume(self):
        self.node["mountpoints"] = ["/media/external"]
        for kinds in (["autofs", "exfat"], ["ext4", "exfat"]):
            self.mounts.return_value = kinds
            with self.subTest(kinds=kinds), self.assertRaisesRegex(ValueError, "unrelated"):
                usb_storage.unmount_volume(self.request, ALIAS, self.node)
        self.command.assert_not_called()
        self.mounts.side_effect = lambda path: ["exfat"] if path == "/media/external" else []
        output = json.dumps({"blockdevices": [{"maj:min": "8:0", "children": [self.node]}]})
        self.command.side_effect = None
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout=output, stderr="")
        with self.assertRaisesRegex(ValueError, "still has an active mount"):
            usb_storage.format_volume(self.request, ALIAS, self.node, [self.node])
        self.assertEqual([op.args[0][0] for op in self.command.call_args_list], ["lsblk", "umount", "lsblk"])
        self.assertEqual(self.fstab.read_text(), self.original)

    def test_selection_missing_from_current_uuid_inventory_cannot_be_formatted(self):
        changed = {**self.node, "uuid": "1111-2222"}
        with self.assertRaisesRegex(ValueError, "UUID changed"):
            usb_storage.format_volume(self.request, ALIAS, self.node, [changed])
        self.command.assert_not_called()
        self.assertEqual(self.fstab.read_text(), self.original)

    def test_duplicate_uuid_cannot_stop_or_delete_an_unrelated_automount(self):
        other = {**self.node, "name": "/dev/sdb2", "maj:min": "8:18"}
        prior = f"UUID={NODE['uuid']} /mnt/other exfat defaults,x-systemd.automount 0 0 # onboardrr-usb\n"
        self.fstab.write_text(prior)
        self.mounts.side_effect = lambda path: ["autofs"] if path == "/mnt/other" else []
        with (
            patch.object(usb_storage.pwd, "getpwnam", return_value=Mock(pw_dir=str(self.home))),
            patch.object(usb_storage, "tree", return_value=[self.node, other]) as tree,
            patch.object(usb_storage, "candidates", return_value=[(ALIAS, self.node)]),
        ):
            with self.assertRaisesRegex(ValueError, "UUID"):
                usb_storage.handle({**self.request, "unmount": True})
            with self.assertRaisesRegex(ValueError, "UUID"):
                usb_storage.format_volume(self.request, ALIAS, self.node, [other, self.node])
            self.command.assert_not_called()
            tree.return_value = [self.node]
            self.mounts.return_value = []
            self.mounts.side_effect = None
            result = usb_storage.handle({**self.request, "unmount": True})
        self.assertEqual(result["status"], "already-unmounted")
        self.command.assert_not_called()
        self.assertEqual(self.fstab.read_text(), prior)

    def test_handler_revalidates_eligibility_and_confirmation_before_probing_the_bridge(self):
        account = self.enterContext(patch.object(usb_storage.pwd, "getpwnam", side_effect=KeyError))
        with self.assertRaisesRegex(ValueError, "operator"):
            usb_storage.handle(self.request)
        account.side_effect = None
        account.return_value.pw_dir = str(self.home)
        self.enterContext(patch.object(usb_storage, "tree", return_value=[self.node]))
        self.enterContext(patch.object(usb_storage, "candidates", return_value=[(ALIAS, self.node)]))
        for changes, reason in (
            ({"usb_device": None}, "Select a USB"),
            ({"usb_device": ALIAS + "-removed"}, "eligible"),
            ({"format": True, "confirm_device": ALIAS + "-other"}, "Confirm formatting"),
            ({"mountpoint": "~/../other"}, "directly under"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                usb_storage.handle({**self.request, **changes})
        self.command.assert_not_called()

    def test_mount_does_not_hide_local_data_created_during_device_revalidation(self):
        self.target.mkdir()
        local = self.target / "keep"
        self.current.side_effect = lambda *_: local.write_text("operator file")
        with self.assertRaisesRegex(ValueError, "hiding local data"):
            self.mount()
        self.command.assert_not_called()
        self.assertEqual(self.fstab.read_text(), self.original)
        self.assertEqual(local.read_text(), "operator file")

    def test_running_usb_fallback_only_repairs_the_persisted_boot_settings_on_apply(self):
        boot = self.home / "cmdline.txt"
        active = self.home / "active"
        active.write_text("quiet usb-storage.quirks=152d:1561:u\n")
        properties = "ID_USB_VENDOR_ID=152d\nID_USB_MODEL_ID=1561\nID_USB_DRIVER=usb-storage\n"
        self.command.side_effect = None
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout=properties, stderr="")
        self.enterContext(patch.object(usb_storage, "BOOT_CMDLINES", (boot,)))
        self.enterContext(patch.object(usb_storage, "ACTIVE_CMDLINE", active))
        self.enterContext(patch.object(Path, "is_mount", return_value=True))

        def prepare(apply=True):
            return usb_storage.prepare_usb_transport({**self.request, "apply": apply}, ALIAS, self.node)

        with self.assertRaisesRegex(ValueError, "boot partition"):
            prepare()
        boot.symlink_to(active)
        with self.assertRaisesRegex(ValueError, "regular file"):
            prepare()
        boot.unlink()
        boot.write_text("quiet\n")
        self.assertIsNone(prepare(apply=False))
        self.assertEqual(boot.read_text(), "quiet\n")
        self.assertIsNone(prepare())
        self.assertEqual(boot.read_text(), active.read_text())
        self.assertEqual(next(self.home.glob("cmdline.txt.onboardrr-before-uas-*")).read_text(), "quiet\n")

    def test_remote_preview_skips_lock_and_apply_stops_before_discovery_on_udev_failure(self):
        lock = mock_open()
        flock = self.enterContext(patch("fcntl.flock"))
        self.enterContext(patch.object(usb_storage.pwd, "getpwnam", return_value=Mock(pw_dir=str(self.home))))
        self.enterContext(patch.object(Path, "glob", return_value=[]))

        def invoke(apply):
            payload = json.dumps({**self.request, "apply": apply, "usb_device": None})
            output = io.StringIO()
            with (patch("sys.argv", ["usb_storage.py"]), patch("sys.stdin", io.StringIO(payload)),
                  patch("sys.stdout", output)):
                runpy.run_path(usb_storage.__file__, init_globals={"open": lock}, run_name="__main__")
            return json.loads(output.getvalue())

        self.command.side_effect = [
            subprocess.CompletedProcess([], 0, stdout='{"blockdevices":[]}', stderr=""),
            subprocess.CompletedProcess([], 1, stdout="", stderr="Device still pending"),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout='{"blockdevices":[]}', stderr=""),
        ]
        self.assertEqual(invoke(False)["usb_devices"], [])
        lock.assert_not_called()
        flock.assert_not_called()
        self.assertIn("Device still pending", invoke(True)["error"])
        flock.assert_called_once_with(ANY, usb_storage.fcntl.LOCK_EX)
        self.assertEqual([op.args[0][0] for op in self.command.call_args_list], ["lsblk", "udevadm"])
        self.assertIn("Select a USB", invoke(True)["error"])
        self.assertEqual(flock.call_count, 2)

    def test_foreign_mount_arriving_before_systemd_start_preserves_existing_automount(self):
        self.mount()
        prior = self.fstab.read_text()
        self.command.reset_mock()

        def occupied(args, **kwargs):
            if args[0] == "systemd-escape":
                self.mounts.return_value = ["ext4"]
            return self.execute(args)

        self.mounts.return_value = ["autofs"]
        self.command.side_effect = occupied
        with self.assertRaisesRegex(ValueError, "already mounted"):
            self.mount()
        self.assertEqual(self.fstab.read_text(), prior)
        self.assertFalse(any(op.args[0][0] == "systemctl" for op in self.command.call_args_list))
