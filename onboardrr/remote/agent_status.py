"""Confirm local OpenBao agents are stopped without reading their credentials."""

import json
import os
import subprocess

AGENTS = {"openbao-agent", "openbao-agent-compose", "openbao-agent-komodo"}
LEGACY_PROJECTS = {"onboardrr-openbao-agent", "onboardrr-openbao-agent-komodo"}
FORMAT = ('[{{json .Names}},{{json .State}},{{json (.Label "com.docker.compose.service")}},'
          '{{json (.Label "com.docker.compose.project")}}]')


def agents_stopped():
    environment = {key: value for key, value in os.environ.items() if not key.startswith("DOCKER_")}
    inventory = subprocess.check_output(
        ["docker", "--host", "unix:///var/run/docker.sock", "ps", "--all", "--format", FORMAT],
        env=environment, stderr=subprocess.DEVNULL, timeout=20,
    )
    for line in inventory.splitlines():
        row = json.loads(line)
        if not isinstance(row, list) or len(row) != 4 or not all(isinstance(value, str) for value in row):
            raise ValueError("Invalid Docker inventory.")
        names, state, service, project = row
        names = {name.strip().lstrip("/").removesuffix("-previous") for name in names.split(",")}
        if "" in names or not state.strip():
            raise ValueError("Incomplete Docker inventory.")
        if (names & AGENTS or service in AGENTS or project in LEGACY_PROJECTS) and state not in {"exited", "created"}:
            return False
    return True


if __name__ == "__main__":
    try:
        print("stopped" if agents_stopped() else "active")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("unknown")
