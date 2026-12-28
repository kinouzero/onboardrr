"""Remove isolated platform containers by ID and archive their managed manifests."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
IDENTIFIER = re.compile(r"[0-9a-f]{64}")
INSPECT = '[{{json .Id}},{{json .State.Status}},{{json .Mounts}},' + ",".join(
    '{{json (index .Config.Labels "com.docker.compose.' + label + '")}}'
    for label in ("project", "service", "project.config_files", "project.working_dir", "oneoff",
                  "project.environment_file")
) + "]"


class Blocked(ValueError):
    """Only these messages are safe to send back to the controller."""


def docker(*args):
    env = {key: os.environ[key] for key in ("HOME", "PATH", "XDG_RUNTIME_DIR") if key in os.environ}
    # Never retire containers from a remote context configured in the operator's Docker CLI.
    env["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    result = subprocess.run(["docker", *args], env=env, text=True, capture_output=True, timeout=45, check=False)
    if result.returncode:
        raise Blocked("Docker could not complete retirement. Review stopped containers and retry.")
    return result.stdout


def containers():
    # Include stopped containers and non-Compose exporters. Never request environment values.
    ids = docker("ps", "--all", "--quiet", "--no-trunc").split()
    if len(ids) > 1024 or len(ids) != len(set(ids)) or not all(IDENTIFIER.fullmatch(i) for i in ids):
        raise Blocked("Cannot verify the Docker container list.")
    for start in range(0, len(ids), 64):
        batch = ids[start:start + 64]
        rows = docker("inspect", "--type", "container", "--format", INSPECT, *batch)
        for expected, line in zip(batch, rows.splitlines(), strict=True):
            row = json.loads(line)
            if row[0] != expected:
                raise Blocked("Docker container identity changed during inspection.")
            yield row


def read_private(path):
    if path.resolve(strict=True) != path:
        raise Blocked(f"Refusing a linked platform file or directory for {path.name}.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= 262144):
            raise Blocked(f"Check private file ownership and permissions for {path.name}.")
        return stream.read(262145)


def owned_files(home, host, name, project):
    manifest = home / ".docker/compose" / f"compose.{name}.yml"
    root = home / ".config/onboardrr/platform"
    settings = root / f"{name}.env"
    owner = root / f"{name}.owner"
    role = project["role"]
    required = [manifest]
    if project["digest"] is None:
        required.append(owner)
    if role != "openbao-server":
        required.append(settings)
    if not any(os.path.lexists(path) for path in required):
        return {}
    if not all(os.path.lexists(path) for path in required):
        raise Blocked(f"Cannot prove ownership of every file for {name}. Preserve the project for review.")
    data = {path: read_private(path) for path in required}
    digest = hashlib.sha256(data[manifest]).hexdigest()
    if owner in data:
        if json.loads(data[owner]) != {"host": host, "stack": name, "sha256": digest}:
            raise Blocked(f"The {name} manifest does not match the installation receipt.")
    elif digest != project["digest"]:
        raise Blocked(f"The {name} manifest differs from the selected topology.")
    if settings in data:
        lines = data[settings].decode().splitlines()
        allowed = {"HOSTNAME", "HOST_IP", "DOCKER_API_PORT"}
        allowed.update(("KOMODO_RENDERED_DIR", "USER") if owner in data else
                       ("ONBOARDRR_ASSETS", "ONBOARDRR_TOPOLOGY", "ONBOARDRR_COMPOSE_ENV_FILES"))
        keys = {line.partition("=")[0] for line in lines}
        if not keys <= allowed or len(keys) != len(lines):
            raise Blocked(f"Preserve customized settings for {name} before retirement.")
        hosts = [line for line in lines if line.startswith("HOSTNAME=")]
        markers = [line for line in lines if line.startswith("ONBOARDRR_TOPOLOGY=")]
        expected = [] if owner in data else [f'ONBOARDRR_TOPOLOGY="{role}"']
        if hosts != [f'HOSTNAME="{host}"'] or markers != expected:
            raise Blocked(f"The {name} settings belong to a different host or role.")
    return data


def check_shared_files(files, mounts, binds, directory, source, environment):
    # A different Compose project name (-p) can still reuse our files.
    for label in (source, environment):
        for entry in (label or "").split(","):
            if entry and (Path(directory or "") / entry).resolve() in files:
                raise Blocked("Another Compose project uses a selected manifest or environment file.")
    if any(item["Type"] == "bind" and Path(item["Source"]) in mounts for item in binds or ()):
        raise Blocked("Disconnect the Zerobyte exporter or other containers that mount these files before retirement.")


def plan(request, home):
    host, projects, consumers = request["host"], request["projects"], request["consumers"]
    if not projects or not all(NAME.fullmatch(value) for value in (host, *projects, *consumers)):
        raise Blocked("Select valid critical projects.")
    workspace = home / ".docker/compose"
    if os.path.lexists(workspace / ".onboardrr-compose-update.json"):
        raise Blocked("Complete the pending Compose update before retiring projects.")
    selected, files = {}, {}
    for name, project in projects.items():
        docker_name = project["project"]
        if docker_name != ("secrets" if name == "openbao" else name):
            raise Blocked("Invalid Compose project identity.")
        selected[docker_name] = name
        files.update(owned_files(home, host, name, project))
    identifiers, observed = [], set()
    protected_mounts = files.keys() | {path.parent for path in files}
    for ref, state, binds, project, service, source, directory, once, environment in containers():
        if project in consumers:
            raise Blocked(f"Retire the dependent {project} project before its provider.")
        if project not in selected:
            if files:
                check_shared_files(files, protected_mounts, binds, directory, source, environment)
            continue
        name = selected[project]
        manifest = workspace / f"compose.{name}.yml"
        if (manifest not in files or service not in projects[name]["services"]
                or (project, service) in observed or source != str(manifest)
                or directory != str(workspace) or str(once).lower() != "false"):
            raise Blocked(f"Cannot verify the local Compose owner for every {name} container.")
        if state != "exited":
            raise Blocked(f"Isolate and stop {name} first. Retirement cannot stop live services or change quorum.")
        observed.add((project, service))
        identifiers.append(ref)
    if files:
        for name in consumers:
            if (os.path.lexists(workspace / f"compose.{name}.yml")
                    or os.path.lexists(home / ".config/onboardrr/platform" / f"{name}.env")):
                raise Blocked(f"Retire the dependent {name} project before its provider.")
    return files, sorted(identifiers)


def archive(files):
    # Private sibling directories keep the files on their own filesystems, outside Compose discovery.
    directories = {}
    moved = {}
    try:
        for path, previous in files.items():
            if read_private(path) != previous:
                raise Blocked("A platform file changed before archival. Review the project.")
            if path.parent not in directories:
                directories[path.parent] = Path(tempfile.mkdtemp(prefix=".retired-platform-", dir=path.parent))
            destination = directories[path.parent] / path.name
            path.rename(destination)
            moved[path] = destination
            if read_private(destination) != previous:
                raise Blocked("A platform file changed during archival.")
    except (OSError, ValueError):
        for path, destination in reversed(moved.items()):
            # Never overwrite concurrent edits during recovery.
            if not os.path.lexists(path):
                os.link(destination, path, follow_symlinks=False)
                destination.unlink()
        raise Blocked("Review the platform files and .retired-platform-* archives before retrying.") from None
    return [str(path) for path in directories.values()]


def retire(request):
    home = Path.home().resolve()
    files, ids = plan(request, home)
    result = {"device": request["host"], "projects": list(request["projects"]), "containers": len(ids),
              "manifests": sorted(path.name for path in files if path.suffix == ".yml")}
    if not files:
        return {**result, "status": "absent"}
    if not request["apply"]:
        return {**result, "status": "preview"}
    if request["apply"] is not True or plan(request, home) != (files, ids):
        raise Blocked("The selected project changed during retirement. Review it and retry.")
    if ids:
        # Docker refuses to remove restarted containers. Never force removal, delete volumes or use down.
        docker("rm", *ids)
        if plan(request, home) != (files, []):
            raise Blocked("Verify that the projects remain isolated before archiving their files.")
    return {**result, "status": "removed", "archives": archive(files)}


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    try:
        report = retire(payload)
    except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as error:
        reason = str(error) if isinstance(error, Blocked) else "Cannot safely verify platform retirement on this host."
        report = {"device": payload["host"], "status": "blocked", "blockers": [reason]}
    print(json.dumps(report))
