"""Exercise QTS storage recovery against temporary shares and simulated mountinfo."""

import fcntl
import io
import json
import os
import runpy
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from onboardrr.remote import nas_mount


class NasMountTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "operator home"
        self.docker = self.root / "docker"
        self.home.mkdir()
        self.docker.mkdir()
        self.compose = self.home / ".docker/compose"
        self.data = self.docker / "komodo/data/lab"
        self.config = {"device": "lab", "home": str(self.home), "uid": os.getuid(), "gid": os.getgid(),
                       "nfs": "192.0.2.1:/onboardrr-lab"}
        self.smb = {"cifs": "//192.0.2.1/compose", "username": "fixture", "password": "fixture-password"}
        self.enterContext(patch.object(nas_mount, "ROOT", self.root))
        self.mounts = {}
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if path != Path("/proc/self/mountinfo"):
                return original(path, *args, **kwargs)
            lines = []
            for target, (kind, source) in self.mounts.items():
                escaped = str(target).replace(" ", r"\040")
                lines.append(f"40 25 0:44 / {escaped} rw,relatime - {kind} {source} rw")
            return "\n".join(lines)

        self.enterContext(patch.object(Path, "read_text", read_text))
        self.command = self.enterContext(patch.object(subprocess, "run", side_effect=self.run_command))

    def run_command(self, command, **options):
        if command[0] == "mount":
            self.mounts[Path(command[-1])] = ("nfs4", command[-2])
        elif command[0] == "mount.cifs":
            self.mounts[Path(command[2])] = ("smb3", command[1])
        elif command[0] == "umount":
            if self.mounts.pop(Path(command[1]), None) is None:
                raise subprocess.CalledProcessError(32, command)
        else:
            self.fail(f"Unexpected command: {command[0]}")

    def mount(self, **changes):
        nas_mount.mount_shares(self.config | changes, docker=self.docker)

    def test_rollback_leaves_an_unexpected_mount_untouched(self):
        def substitute(command, **options):
            self.run_command(command, **options)
            if command[0] == "mount":
                self.mounts[self.data] = ("nfs4", "192.0.2.2:/unrelated")

        self.command.side_effect = substitute
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.mount(**self.smb)
        self.assertEqual(self.mounts, {self.data: ("nfs4", "192.0.2.2:/unrelated")})

    def test_second_target_is_rechecked_after_the_first_mount(self):
        other = ("nfs4", "192.0.2.2:/unrelated")
        local = self.data / "local-data"
        redirected = self.root / "redirected"
        redirected.mkdir()

        for change in ("file", "mount", "symlink"):
            with self.subTest(change=change):
                def intervene(command, change=change, **options):
                    self.run_command(command, **options)
                    if command[0] == "mount.cifs":
                        if change == "file":
                            local.write_text("unchanged")
                        elif change == "mount":
                            self.mounts[self.data] = other
                        else:
                            self.data.rmdir()
                            self.data.symlink_to(redirected, target_is_directory=True)

                self.command.reset_mock()
                self.command.side_effect = intervene
                with self.assertRaisesRegex(ValueError, "changed"):
                    self.mount(**self.smb)
                self.assertEqual([call.args[0][0] for call in self.command.call_args_list], ["mount.cifs", "umount"])
                self.assertEqual(self.mounts, {self.data: other} if change == "mount" else {})
                self.mounts.clear()
                if change == "file":
                    self.assertEqual(local.read_text(), "unchanged")
                    local.unlink()
                elif change == "symlink":
                    self.assertEqual(self.data.resolve(), redirected)
                    self.data.unlink()

    def test_interrupted_rollback_leaves_verified_mount_for_the_next_attempt(self):
        def fail_second_and_rollback(command, **options):
            if command[0] != "mount.cifs":
                raise subprocess.CalledProcessError(32, command)
            self.run_command(command, **options)

        self.command.side_effect = fail_second_and_rollback
        with self.assertRaisesRegex(ValueError, "QTS mount failed"):
            self.mount(**self.smb)
        self.command.reset_mock()
        self.command.side_effect = self.run_command
        self.mount(**self.smb)
        self.command.assert_called_once()
        self.assertEqual(self.command.call_args.args[0][0], "mount")
        self.assertEqual(set(self.mounts), {self.compose, self.data})

    def test_failed_second_mount_only_reverts_a_first_mount_that_is_still_ours(self):
        original = ("cifs", self.smb["cifs"])
        other = ("cifs", "//192.0.2.2/other")
        for state in ("created", "preexisting", "replaced", "absent"):
            with self.subTest(state=state):
                self.command.reset_mock()
                self.mounts.clear()
                if state == "preexisting":
                    self.mounts[self.compose] = original

                def fail_nfs(command, state=state, **options):
                    if command[0] == "mount":
                        if state == "replaced":
                            self.mounts[self.compose] = other
                        if state == "absent":
                            self.mounts.clear()
                        raise subprocess.CalledProcessError(32, command)
                    self.run_command(command, **options)

                self.command.side_effect = fail_nfs
                with self.assertRaisesRegex(ValueError, "mount failed .*32"):
                    self.mount(**self.smb)
                rollbacks = [call.args[0] for call in self.command.call_args_list if call.args[0][0] == "umount"]
                self.assertEqual(rollbacks, [["umount", str(self.compose)]] if state == "created" else [])
                self.assertEqual(self.mounts.get(self.compose), {"preexisting": original, "replaced": other}.get(state))

    def test_nfs_only_retries_after_mount_failure_and_preserves_local_compose(self):
        self.compose.mkdir(parents=True)
        local = self.compose / "compose.baseline.yml"
        local.write_text("services: {}\n")
        for failure, message in ((subprocess.TimeoutExpired("mount", 25), "timed out"),
                                 (OSError("internal failure"), "could not start")):
            with self.subTest(message=message):
                self.command.side_effect = failure
                with self.assertRaisesRegex(ValueError, message) as raised:
                    self.mount()
                self.assertNotIn("internal failure", str(raised.exception))
        self.command.side_effect = self.run_command
        self.command.reset_mock()
        self.mount()
        self.mount()
        self.command.assert_called_once()
        self.assertEqual(self.command.call_args.args[0][-2:], [self.config["nfs"], str(self.data)])
        self.assertEqual(local.read_text(), "services: {}\n")

    def test_rejects_malformed_sources_owners_and_credentials_before_mount(self):
        for change in (
            {"device": "../lab"}, {"home": "relative"}, {"home": "/"}, {"uid": True}, {"gid": -1},
            {"nfs": "192.0.2.1:/root/../lab"}, {"nfs": "nas:/lab,rw"},
            {**self.smb, "cifs": "//nas/other/share"}, {**self.smb, "username": "name\npassword=fake"},
            {**self.smb, "password": "forbidden\0value"},
        ):
            with self.subTest(change=tuple(change)), self.assertRaisesRegex(ValueError, "Invalid"):
                self.mount(**change)
        self.command.assert_not_called()

    def test_missing_share_redirected_path_or_conflicting_mount_does_not_hide_data(self):
        self.docker.rmdir()
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.mount()
        self.docker.mkdir()
        (self.docker / "komodo").symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real directories"):
            self.mount()
        self.assertFalse((self.home / "data").exists())
        (self.docker / "komodo").unlink()
        for target in (("nfs4", "nas:/other"), ("cifs", self.config["nfs"])):
            self.mounts[self.data] = target
            with self.assertRaisesRegex(ValueError, "different mount"):
                self.mount(**self.smb)
        self.command.assert_not_called()


class NasRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.cron = root / "crontab"
        self.runner = root / "restore-mounts.py"
        self.config = root / "mounts.json"
        self.state = root / "restore-status"
        self.schedule = nas_mount.SCHEDULE.replace(str(nas_mount.RUNNER), str(self.runner))
        self.enterContext(patch.multiple(nas_mount, CONFIG=self.config, RESTORE_STATE=self.state,
                                         CRONTAB=self.cron, RUNNER=self.runner, SCHEDULE=self.schedule))
        self.enterContext(patch.object(nas_mount.shutil, "which", return_value="/usr/bin/fixture"))
        self.mount = self.enterContext(patch.object(nas_mount, "mount_shares"))
        self.command = self.enterContext(patch.object(subprocess, "run"))

    def test_ambiguous_jobs_and_linked_crontabs_block_before_mounting(self):
        for entry in (None, self.schedule + "\n" + self.schedule, self.schedule.replace("--restore", "--manual")):
            if entry is not None:
                self.cron.write_text(entry + "\n")
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "crontab"):
                nas_mount.configure({}, "fixture")
        os.link(self.cron, self.runner)
        with self.assertRaisesRegex(ValueError, "regular file"):
            nas_mount.configure({}, "fixture")
        self.mount.assert_not_called()
        self.command.assert_not_called()
        self.assertFalse(self.config.exists())

    def qts_runner(self):
        root = self.config.parent
        # Model QTS ownership while keeping lock files and every absolute path inside the sandbox.
        config = MagicMock(spec=Path)
        config.__truediv__.side_effect = lambda name: root / name
        config.parent.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o755)
        config.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o700)
        config.is_symlink.return_value = False

        def sandbox(path):
            target = type(root)(path)
            if target.is_relative_to(root):
                return target
            return config if path == "/etc/config/onboardrr" else root / str(path).lstrip("/")

        lstat = type(root).lstat

        def root_owned(path):
            info = lstat(path)
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=0)

        def invoke(uid=0, payload=None):
            output = io.StringIO()
            with (
                patch("pathlib.Path", side_effect=sandbox),
                patch.object(type(root), "lstat", root_owned),
                patch("os.geteuid", return_value=uid),
                patch("sys.argv", ["nas_mount.py"] if payload is not None else ["nas_mount.py", "--restore"]),
                patch("sys.stdin", io.StringIO(json.dumps(payload))),
                redirect_stdout(output),
            ):
                runpy.run_path(nas_mount.__file__, run_name="__main__")
            return output.getvalue().strip()

        return config, invoke

    def test_qts_runner_requires_sudo_a_protected_directory_and_an_exclusive_lock(self):
        root = self.config.parent
        config, invoke = self.qts_runner()
        self.assertIn("requires sudo", invoke(1000))
        config.parent.stat.return_value.st_mode = 0o777
        self.assertIn("must be protected", invoke())
        config.parent.stat.return_value.st_mode = 0o755
        config.is_symlink.return_value = True
        self.assertIn("private and owned by root", invoke())
        config.is_symlink.return_value = False
        with (root / "mounts.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(invoke(), "error=NAS storage configuration failed.")
        self.assertFalse(self.state.exists())
        self.command.assert_not_called()
        # Once the lock is released the missing configuration reaches the recovery logger.
        self.assertEqual(invoke(), "error=NAS storage configuration failed.")
        self.assertIn("could not restore", self.state.read_text())

    def test_qts_runner_configures_then_recovers_existing_storage_without_mounting_again(self):
        _, invoke = self.qts_runner()
        root = self.config.parent
        cron = root / "etc/config/crontab"
        cron.parent.mkdir(parents=True)
        cron.write_text("0 1 * * * operator-task\n")
        home = root / "home"
        (home / ".docker/compose").mkdir(parents=True)
        data = root / "share/docker/komodo/data/lab"
        data.mkdir(parents=True)
        source = "192.0.2.1:/onboardrr-lab"
        table = root / "proc/self/mountinfo"
        table.parent.mkdir(parents=True)
        table.write_text(f"\n40 25 0:44 / {data.resolve()} rw,relatime - nfs4 {source} rw\n")
        config = {"device": "lab", "home": str(home), "uid": 1000, "gid": 1000, "nfs": source}
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout=self.schedule + "\n")
        self.assertEqual(invoke(payload={"config": config, "runner": "fixture"}), "ready=yes")
        self.assertEqual(json.loads(self.config.read_text()), config)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.runner.read_text(), "fixture")
        self.assertEqual(cron.read_text(), "0 1 * * * operator-task\n" + self.schedule + "\n")
        self.command.assert_called_once()
        self.assertEqual(self.command.call_args.args[0], [nas_mount.QTS_CRONTAB, "-l"])
        self.command.reset_mock()
        with patch("shutil.which", return_value=None):
            self.assertEqual(invoke(), "ready=yes")
        self.assertEqual(self.state.read_text().strip(), "Primary NAS mounts verified.")
        self.command.assert_not_called()

    def test_concurrent_qts_edit_is_preserved_and_included_on_retry(self):
        original = "0 1 * * * scheduled-task\n"
        edited = original + "0 2 * * * operator-task\n"
        self.cron.write_text(original)
        self.mount.side_effect = lambda _: self.cron.write_text(edited)
        with self.assertRaisesRegex(ValueError, "changed concurrently"):
            nas_mount.configure({}, "fixture")
        self.command.assert_not_called()
        self.assertEqual(self.cron.read_text(), edited)
        self.mount.side_effect = None
        self.command.return_value = subprocess.CompletedProcess([], 0, stdout=self.schedule + "\n")
        nas_mount.configure({}, "fixture")
        self.assertEqual(self.cron.read_text(), edited + self.schedule + "\n")

    def test_failed_logging_retries_without_persisting_secrets_or_suppressing_recovery(self):
        self.config.write_text(json.dumps({"password": "private-fixture"}))
        self.config.chmod(0o600)
        self.mount.side_effect = OSError("private-fixture")
        self.command.side_effect = [subprocess.TimeoutExpired("logger", 5), None, None]
        with self.assertRaises(OSError):
            nas_mount.restore()
        self.assertFalse(self.state.exists())
        with self.assertRaises(OSError):
            nas_mount.restore()
        self.assertIn("could not restore", self.state.read_text())
        self.mount.side_effect = None
        nas_mount.restore()
        self.assertNotIn("private-fixture", str(self.command.call_args_list))
        self.assertEqual(self.state.read_text().strip(), "Primary NAS mounts verified.")
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
