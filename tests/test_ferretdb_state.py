"""Verify the official FerretDB image can persist its state on a new host."""

import io
import json
import os
import secrets
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from onboardrr.compose_templates import load_template
from onboardrr.platform_stacks import platform_compose, stack_template


@unittest.skipUnless(os.environ.get("ONBOARDRR_TEST_FERRETDB") == "1", "Requires preloaded Docker images")
class FerretDBStateTest(unittest.TestCase):
    def test_healthy_after_recreation_with_original_state(self):
        project = "ferret-test-" + uuid4().hex[:12]
        model = stack_template("komodo")
        # Isolate the actual database pair from Core, operator data, and the host network.
        del model["services"]["komodo"]
        del model["volumes"]["komodo_keys"]
        model["networks"] = {"default": {"internal": True}}
        services = model["services"]
        paired = load_template("komodo-standby")["services"]
        services["komodo-postgres"].update(image=paired["postgres"]["image"], volumes=[])
        services["komodo-ferretdb"]["image"] = "ghcr.io/ferretdb/ferretdb:2.7.0"
        services["komodo-ferretdb"]["environment"]["FERRETDB_TELEMETRY"] = "disable"
        env = {**os.environ, "HOSTNAME": project, "POSTGRES_PASSWORD": secrets.token_hex(18), "USER": "operator"}
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = work / "compose.yml"
        path.write_text(platform_compose(model))

        def compose(*args):
            return subprocess.check_output(
                ["docker", "compose", "--project-name", project, "--file", str(path), *args],
                env=env, cwd=work, text=True, timeout=160, stderr=subprocess.PIPE,
            ).strip()

        def read_state(*extra):
            compose("up", "--detach", "--pull", "never", "--wait", "--wait-timeout", "120",
                    *extra, "komodo-ferretdb")
            ref = compose("ps", "--quiet", "komodo-ferretdb")
            health = subprocess.check_output(["docker", "inspect", "-f", "{{.State.Health.Status}}", ref],
                                             timeout=15, text=True).strip()
            self.assertEqual(health, "healthy")
            data = subprocess.check_output(["docker", "cp", f"{ref}:/state/state.json", "-"], timeout=15)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                member, = archive.getmembers()
                self.assertEqual(member.uid, 1000)
                state = json.load(archive.extractfile(member))
                self.assertTrue(state)
            return ref, state

        self.addCleanup(compose, "down", "--volumes", "--timeout", "10")
        original, state = read_state()
        replacement, after = read_state("--no-deps", "--force-recreate")
        self.assertNotEqual(original, replacement)
        self.assertEqual(after, state)
