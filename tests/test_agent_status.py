"""Read-only local Docker checks for managed OpenBao credential retirement."""

import json
import os
import runpy
import subprocess
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from onboardrr.compose_agent import retire_stopped_agents
from onboardrr.inventory import NAS_PROFILE, PROFILE
from onboardrr.remote import agent_status
from onboardrr.remote.agent_status import agents_stopped


class AgentStatusTest(unittest.TestCase):
    def test_remote_probe_returns_only_the_retirement_decision(self):
        for inventory, expected in (
            (b'["old","exited","openbao-agent-compose","baseline"]', "stopped"),
            (b'["db, /openbao-agent-komodo-previous","running","",""]', "active"),
            (b'["db","running","",""]\n["","running","",""]', "unknown"),
            (b'[" / ","running","",""]', "unknown"),
            (b'["db"," ","",""]', "unknown"),
            (b"unreadable inventory", "unknown"),
            (PermissionError("fixture socket failure"), "unknown"),
            (subprocess.TimeoutExpired("docker", 20, output=b"fixture details"), "unknown"),
        ):
            output = StringIO()
            with (
                self.subTest(inventory=inventory),
                patch("subprocess.check_output", side_effect=[inventory]),
                redirect_stdout(output),
            ):
                runpy.run_path(agent_status.__file__, run_name="__main__")
                self.assertEqual(output.getvalue(), expected + "\n")

    @patch("onboardrr.remote.agent_status.subprocess.check_output")
    def test_inventory_recognizes_active_agents_under_old_and_new_names(self, docker):
        for row in (
            ["openbao-agent-compose", "running", "", ""],
            ["openbao-agent", "restarting", "", ""],
            ["openbao-agent-komodo-previous", "paused", "", ""],
            ["renamed", "running", "openbao-agent-komodo", "baseline"],
            ["renamed", "paused", "openbao-agent-compose", "secrets"],
            ["renamed", "running", "agent", "onboardrr-openbao-agent"],
            ["openbao-agent-komodo", "unknown", "", ""],
        ):
            with self.subTest(row=row):
                docker.return_value = json.dumps(row).encode()
                self.assertFalse(agents_stopped())

    @patch("onboardrr.remote.agent_status.subprocess.check_output")
    def test_only_checked_local_inventory_permits_retirement(self, docker):
        docker.return_value = b""
        with patch.dict(os.environ, {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "other"}):
            self.assertTrue(agents_stopped())
        command, = docker.call_args.args
        self.assertEqual(command[:5], ["docker", "--host", "unix:///var/run/docker.sock", "ps", "--all"])
        self.assertNotIn("DOCKER_CONTEXT", docker.call_args.kwargs["env"])
        self.assertNotIn("DOCKER_HOST", docker.call_args.kwargs["env"])
        docker.return_value = (b'["openbao","running","openbao","secrets"]\n'
                               b'["openbao-agent-compose","exited","",""]\n'
                               b'["renamed","created","openbao-agent-komodo","baseline"]')
        self.assertTrue(agents_stopped())
        docker.return_value += b'\n["incomplete","running"]'
        with self.assertRaises(ValueError):
            agents_stopped()

    def test_preview_and_apply_require_positive_ssh_check_under_device_lock(self):
        host = {"name": "lab", "id": "test", "profile": PROFILE}
        database = Path("inventory")
        with (
            patch("onboardrr.storage.device_lock") as lock,
            patch("onboardrr.ssh.load_public_key", return_value="key"),
            patch("onboardrr.ssh.agent_identity", return_value=nullcontext("identity")),
            patch("onboardrr.ssh.connect", return_value=nullcontext("client")) as connect,
            patch("onboardrr.ssh.script") as probe,
            patch("onboardrr.compose_agent.retire_agent_credentials") as retire,
        ):
            for output in (b"active", b"unknown", b"", b"other"):
                probe.return_value = output
                with self.assertRaises(ValueError):
                    retire_stopped_agents(database, host, "op.pub", "trusted", apply=True)
            retire.assert_not_called()
            for apply, profile in ((False, PROFILE), (True, NAS_PROFILE)):
                host["profile"] = profile
                probe.return_value = b"stopped\n"
                retire_stopped_agents(database, host, "op.pub", "trusted", apply=apply)
                lock.assert_called_with(database, host)
                connect.assert_called_with(host, Path("trusted"), key="identity")
                probe.assert_called_with("client", "agent_status.py", b"", timeout=30,
                                         entware=profile == NAS_PROFILE)
                retire.assert_called_with("lab", apply=apply)
