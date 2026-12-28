"""Opt-in test of session revocation with the pinned HAProxy image."""

import os
import subprocess
import time
import unittest
from pathlib import Path
from uuid import uuid4

from onboardrr.compose_templates import load_template
from onboardrr.linux import PROVISIONING


@unittest.skipUnless(os.environ.get("ONBOARDRR_TEST_WRITER") == "1", "Requires preloaded Docker images")
class WriterRelayTest(unittest.TestCase):
    def docker(self, *args, check=True):
        return subprocess.run(["docker", *args], check=check, timeout=30, capture_output=True, text=True)

    def test_loss_of_authority_disconnects_an_existing_postgres_client(self):
        network = "authentik-test-" + uuid4().hex[:12]
        self.docker("network", "create", "--internal", network)
        self.addCleanup(self.docker, "network", "rm", network)
        roles = load_template("authentik-writer")["services"]
        pg = load_template("authentik-logical-replica")["services"]["authentik-replica"]
        config = PROVISIONING / "templates/platform/authentik-writer.cfg"

        def start(alias, image, *arguments, command=()):
            ref = self.docker("run", "-d", "--pull=never", "--network", network, "--network-alias", alias,
                              *arguments, image, *command).stdout.strip()
            self.addCleanup(self.docker, "rm", "-f", ref)
            return ref

        db = start("authentik-postgres", pg["image"], "--tmpfs", "/var/lib/postgresql/data:size=192m",
                   "-e", "POSTGRES_HOST_AUTH_METHOD=trust")
        start("writer", roles["authentik-writer"]["image"], "--user", "1000:1000", "--read-only",
              "-v", f"{Path(config).resolve()}:/usr/local/etc/haproxy/haproxy.cfg:ro")
        gate = start("authentik-admission", roles["authentik-admission"]["image"],
                     command=("sh", "-ec", "cd /tmp && exec python3 -m http.server 8080"))
        client = ["exec", "-e", "PGCONNECT_TIMEOUT=2", db, "psql", "-XqAt", "-h", "writer", "-U", "postgres", "-c"]
        for _ in range(50):
            if self.docker("exec", db, "pg_isready", "-h", "127.0.0.1", check=False).returncode == 0:
                break
            time.sleep(.25)
        else:
            self.fail("PostgreSQL never became ready")
        self.assertNotEqual(self.docker(*client, "SELECT 1", check=False).returncode, 0)
        self.docker("exec", gate, "touch", "/tmp/ready")
        for _ in range(30):
            if self.docker(*client, "SELECT 1", check=False).stdout.strip() == "1":
                break
            time.sleep(.25)
        else:
            self.fail("Authorized session could not open")
        with subprocess.Popen(["docker", *client, "SELECT pg_sleep(20)"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as session:
            for _ in range(20):
                count = self.docker("exec", db, "psql", "-XqAt", "-U", "postgres", "-c",
                                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'")
                if count.stdout.strip() == "1":
                    break
                time.sleep(.2)
            else:
                self.fail("No in-flight client observed")
            self.docker("exec", gate, "rm", "/tmp/ready")
            session.communicate(timeout=6)
            self.assertNotEqual(session.returncode, 0)
        self.assertNotEqual(self.docker(*client, "SELECT 1", check=False).returncode, 0)
