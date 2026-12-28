import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from onboardrr.__main__ import main
from onboardrr.inventory import Inventory, default_database
from onboardrr.storage import device_lock, provisioning_lock


class InventoryCliTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "state" / "inventory.sqlite3"

    def subprocess_command(self, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "onboardrr", "--database", str(self.database), *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "XDG_CONFIG_HOME": str(self.database.parent)},
        )

    def command(self, *arguments):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                status = main(["--database", str(self.database), *arguments])
            except SystemExit as error:
                status = error.code
        return subprocess.CompletedProcess(arguments, status, stdout.getvalue(), stderr.getvalue())

    def record(self, *arguments):
        result = self.command(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_list_starts_empty(self):
        result = self.subprocess_command("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])

    def test_database_location_ignores_relative_state_directories(self):
        home = self.database.parent
        for state, base in (("", home / ".local/state"), ("relative", home / ".local/state"), (str(home), home)):
            with (self.subTest(state=state), patch.dict(os.environ, {"XDG_STATE_HOME": state}),
                  patch.object(Path, "home", return_value=home)):
                self.assertEqual(default_database(), base / "onboardrr/inventory.sqlite3")

    def test_registration_persists_and_is_idempotent(self):
        original = self.record("add", "Lab", "LAB.local.", "--user", "operator")
        repeated = self.record("add", "lab", "lab.local", "--user", "operator")
        self.assertEqual(original, repeated)
        self.assertEqual(original["host"], "lab.local")
        self.assertEqual(original["ssh_port"], 22)
        self.assertEqual(self.record("list"), [original])
        self.assertEqual(stat.S_IMODE(self.database.stat().st_mode) & 0o077, 0)

    def test_conflicting_device_names_and_endpoints_are_rejected(self):
        original = self.record("add", "lab", "10.0.0.1", "--user", "operator")
        cases = [
            ("lab", "10.0.0.2", "Device name"),
            ("spare", "10.0.0.1", "SSH endpoint"),
        ]
        for name, host, message in cases:
            with self.subTest(name=name, host=host):
                result = self.command("add", name, host, "--user", "operator")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
        self.assertEqual(self.record("list"), [original])

    def test_ipv6_and_nondefault_ssh_port_are_supported(self):
        result = self.record("add", "lab", "2001:0db8::1", "--user", "operator", "--port", "2222")
        self.assertEqual(result["host"], "2001:db8::1")
        self.assertEqual(result["ssh_port"], 2222)

    def test_set_host_rejects_unknown_devices_scoped_ips_and_equivalent_ipv6_endpoints(self):
        first = self.record("add", "lab", "--user", "operator")
        other = self.record("add", "other", "2001:db8::1", "--user", "operator")
        for name, address, reason in (
            ("lab", "2001:0db8::1", "already registered"),
            ("missing", "new.local", "Unknown device"),
            ("lab", "fe80::1%wlan0", "Host must be"),
        ):
            with self.subTest(name=name, address=address):
                result = self.command("set-host", name, address)
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.record("list"), [first, other])

    def test_set_host_refuses_changes_during_device_operations_and_automatic_workflows(self):
        device = self.record("add", "lab", "--user", "operator")
        self.record("add", "other", "--user", "operator")
        for lock in (
            provisioning_lock(self.database, f"auto-{device['id']}"),
            device_lock(self.database, device),
        ):
            with self.subTest(lock=lock), lock:
                result = self.command("set-host", "lab", "192.0.2.3")
                self.assertEqual(result.returncode, 1)
                self.assertIn("already running", result.stderr)
                self.assertEqual(self.record("list")[0], device)
                self.assertEqual(self.record("set-host", "other", "192.0.2.4")["host"], "192.0.2.4")
        self.assertEqual(self.record("set-host", "lab", "192.0.2.3")["host"], "192.0.2.3")

    def test_non_ascii_name_cannot_address_an_existing_ascii_device(self):
        device = self.record("add", "kiosk", "--user", "operator")
        for args in (("set-host", "Kiosk", "192.0.2.1"), ("set-profile", "Kiosk", "nas"),
                     ("run", "open", "Kiosk")):
            with self.subTest(command=args[0]):
                self.assertEqual(self.command(*args).returncode, 1)
        self.assertEqual(self.record("list"), [device])
        self.assertEqual(self.record("run", "list", "kiosk"), [])

    def test_inventory_rejects_invalid_port_types_and_profiles_before_persisting(self):
        inventory = Inventory(self.database)
        for port, profile in ((True, "server"), (22.5, "nas"), (22, "other")):
            with self.subTest(port=port, profile=profile), self.assertRaises(ValueError):
                inventory.add("lab", None, "operator", port, profile)
        self.assertFalse(self.database.exists())

    def test_platform_profiles_persist_and_select_their_own_run_steps(self):
        server = self.record("add", "zero", "zero.local", "--user", "operator", "--profile", "serveur")
        self.assertEqual(server["profile"], "server")
        self.assertEqual(server, self.record("add", "zero", "zero.local", "--user", "operator", "--profile", "server"))
        nas = self.record("add", "goku", "goku.local", "--user", "operator", "--profile", "nas")
        self.assertEqual(nas["profile"], "nas")
        for name, expected in (("zero", "komodo-registration"), ("goku", "nas-prepare")):
            run = self.record("run", "open", name)
            steps = self.record("run", "show", run["id"])["steps"]
            self.assertEqual([step["name"] for step in steps[:2]], ["ssh", expected])
        self.assertIn("Raspberry Pi profile", self.command("wifi", "zero").stderr)
        self.assertIn("--public-key", self.command("prepare", "goku").stderr)
        self.assertIn("require the server profile", self.command("prepare", "goku", "--vnc").stderr)
        self.assertIn("Use mount sources with full preparation", self.command(
            "prepare", "zero", "--system-only", "--downloads-source", "//goku/downloads",
        ).stderr)

    def test_invalid_inputs_do_not_create_a_database(self):
        cases = [
            ("lab", "https://lab.local", "--user", "operator"),
            ("lab", "999.1.1.1", "--user", "operator"),
            ("lab", "lab.local", "--user", "operator", "--port", "65536"),
            ("lab", "lab.local", "--user", "user with spaces"),
            ("lab device", "lab.local", "--user", "operator"),
            ("Kiosk", "lab.local", "--user", "operator"),
            ("lab", "lab.local", "--user", "operator", "--profile", "unknown"),
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                self.assertNotEqual(self.command("add", *arguments).returncode, 0)
        self.assertFalse(self.database.exists())

    def test_set_profile_keeps_identity_and_linux_run_then_switches_nas_workflow(self):
        original = self.record("add", "lab", "lab.local", "--user", "operator", "--port", "2222", "--profile", "server")
        run = self.record("run", "open", "lab")
        self.assertEqual(self.record("set-profile", "LAB", "raspberry-pi"), {**original, "profile": "raspberry-pi"})
        self.assertEqual(self.record("run", "open", "lab"), run)
        self.assertEqual(self.record("set-profile", "lab", "nas"), {**original, "profile": "nas"})
        prior = self.record("run", "show", run["id"])
        self.assertEqual(prior["status"], "superseded")
        active = self.record("run", "open", "lab")
        self.assertNotEqual(active["id"], run["id"])
        self.assertEqual([step["name"] for step in self.record("run", "show", active["id"])["steps"]],
                         ["ssh", "nas-prepare", "komodo-registration", "goku-files", "linux",
                          "periphery", "komodo-stacks", "pangolin", "verify"])
        self.assertEqual(self.record("set-profile", "lab", "nas")["profile"], "nas")
        self.assertEqual(len(self.record("run", "list", "lab")), 2)

    def test_concurrent_registration_keeps_one_identity(self):
        arguments = ("add", "lab", "lab.local", "--user", "operator")
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.subprocess_command(*arguments), range(4)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        records = [json.loads(result.stdout) for result in results]
        self.assertEqual(self.record("list"), [records[0]])
        self.assertTrue(all(record == records[0] for record in records))
