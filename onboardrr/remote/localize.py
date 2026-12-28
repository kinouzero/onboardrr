"""Copy existing Komodo state into local Docker volumes without deleting its source."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

MIGRATION_LABEL = "io.onboardrr.storage-migration"


def docker(*args, timeout=60):
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "USER", "HOSTNAME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
                   if name in os.environ}
    environment["COMPOSE_REMOVE_ORPHANS"] = "false"
    try:
        return subprocess.check_output(["docker", *args], stderr=subprocess.DEVNULL, text=True, env=environment,
                                       timeout=timeout).strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Docker {args[0]} failed during storage localization.") from None


def compose_options(record, source):
    options = ["compose", "--project-name", record["project"], "--project-directory", record["directory"]]
    for path in record["environment"]:
        options.extend(("--env-file", path))
    return [*options, "--file", str(source)]


def private_manifest(path):
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o022:
        raise ValueError("Use an operator-owned Compose manifest without group or public write access.")
    if details.st_size > 524288:
        raise ValueError("The Compose manifest exceeds 512 KiB.")
    return path.read_text()


def inspect_container(identifier):
    rows = json.loads(docker("inspect", "--type", "container", identifier))
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get("Id") != identifier):
        raise ValueError("The Docker container identity changed during storage migration.")
    return rows[0]


def snapshot(host):
    workspace = Path.home() / ".docker/compose"
    result = {}
    for service, target in (("komodo-agent", f"/share/docker/komodo/data/{host}"), ("komodo", "/config/keys")):
        ids = docker("ps", "--all", "--no-trunc", "--quiet", "--filter", f"name=^/{service}$").splitlines()
        if not ids:
            continue
        if len(ids) != 1:
            raise ValueError(f"Ambiguous container for {service}.")
        container = inspect_container(ids[0])
        labels = container["Config"]["Labels"] or {}
        project = labels.get("com.docker.compose.project")
        source = workspace / f"compose.{project}.yml"
        actual = labels.get("com.docker.compose.project.config_files")
        if (project not in {"komodo", "baseline"} or actual != str(source)
                or labels.get("com.docker.compose.service") != service):
            raise ValueError(f"Review the Compose ownership of {service} before changing storage.")
        root = next((row.split("=", 1)[1] for row in container["Config"]["Env"]
                     if row.startswith("PERIPHERY_ROOT_DIRECTORY=")), target)
        dest = root if service == "komodo-agent" else target
        if not dest.startswith("/") or dest in {"/", "/config", "/etc", "/proc", "/var/run"} or ".." in Path(dest).parts:
            raise ValueError(f"Invalid storage destination for {service}.")
        mounts = [mount for mount in container["Mounts"] if mount["Destination"] == dest]
        if len(mounts) != 1:
            raise ValueError(f"Could not identify the existing storage of {service}.")
        volume = f"{host}_{'periphery_data' if service == 'komodo-agent' else 'komodo_keys'}"
        mount = mounts[0]
        if mount["Type"] == "volume" and mount.get("Name") == volume:
            verify_volume(volume)
            continue
        if mount["Type"] not in {"bind", "volume"}:
            raise ValueError(f"Unsupported storage type for {service}.")
        old_source = mount["Name"] if mount["Type"] == "volume" else mount["Source"]
        if (not old_source or any(char in old_source for char in ',"\r\n\0')
                or (mount["Type"] == "bind" and not Path(old_source).is_absolute())):
            raise ValueError(f"Review the Docker mount source path for {service}.")
        source_project = result.setdefault(str(source), {
            "project": project, "directory": labels.get("com.docker.compose.project.working_dir") or str(workspace),
            "environment": [path for path in (labels.get("com.docker.compose.project.environment_file") or "").split(",") if path],
            "manifest": private_manifest(source), "services": {},
        })
        source_project["services"][service] = {"id": ids[0], "destination": dest, "volume": volume,
                                               "image": container["Image"], "running": container["State"]["Running"],
                                               "old_type": mount["Type"], "old_source": old_source}
    return result


def verify_volume(name, owner=None):
    rows = json.loads(docker("volume", "inspect", name))
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get("Name") != name):
        raise ValueError(f"Could not verify the Docker volume {name}.")
    volume = rows[0]
    if volume.get("Driver") != "local" or volume.get("Options"):
        raise ValueError(f"Docker volume {name} must use local disk storage.")
    labels = volume.get("Labels") or {}
    if owner is not None and (not isinstance(labels, dict) or labels.get(MIGRATION_LABEL) != owner):
        raise ValueError(f"Review the destination volume {name}. It does not belong to this migration.")


def atomic_file(path, content, mode):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            pending.chmod(mode)
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def verify_config(command, record, services, *, existing=False):
    model = json.loads(docker(*command, "config", "--format", "json"))
    for service, desired in services.items():
        definition = model["services"][service]
        mounts = [mount for mount in definition.get("volumes", []) if mount["target"] == desired["destination"]]
        mount = mounts[0] if len(mounts) == 1 else {}
        source = mount.get("source")
        if mount.get("type") == "volume":
            # Compose aliases can point to an existing volume with a different engine name.
            source = (model.get("volumes", {}).get(source) or {}).get("name")
        if existing:
            if mount.get("type") != desired["old_type"] or source != desired["old_source"]:
                raise ValueError(f"The Compose mount for {service} does not match its existing storage.")
        elif mount.get("type") != "volume" or source != desired["volume"]:
            raise ValueError(f"The generated manifest did not bind {service} to its local volume.")
        container = inspect_container(desired["id"])
        actual = dict(row.split("=", 1) for row in container["Config"]["Env"] if "=" in row)
        values = definition.get("environment", {})
        mismatches = sorted(key for key, value in values.items() if value is not None and actual.get(key) != str(value))
        if mismatches:
            raise ValueError(f"The Compose environment for {service} changed: " + ", ".join(mismatches) + ".")


def copy_data(state, *, owner):
    name = state["volume"]
    source_mount = f"type={state['old_type']},src={state['old_source']},dst=/source-copy,readonly"
    verify_volume(name, owner)
    program = (
        'set -eu; test -z "$(ls -A /local-copy)"; '
        'for item in /source-copy/.[!.]* /source-copy/..?* /source-copy/*; do '
        '  test -e "$item" || test -L "$item" || continue; '
        '  name=${item##*/}; '
        '  [ "$name" != "@Recently-Snapshot" ] || continue; '
        '  cp -a -- "$item" /local-copy/; '
        '  diff -qr --no-dereference -- "$item" "/local-copy/$name"; '
        'done; '
        'chown --reference=/source-copy /local-copy; chmod --reference=/source-copy /local-copy'
    )
    docker("run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "/bin/sh",
           "--mount", source_mount, "--mount", f"type=volume,src={name},dst=/local-copy,volume-nocopy",
           state["image"], "-c", program, timeout=600)


def migrate(host, changes, apply):
    before = snapshot(host)
    if set(changes) != set(before):
        raise ValueError("The set of Komodo Compose files changed since the storage preview.")
    validated = []
    for filename, change in changes.items():
        source = Path(filename)
        record = before[filename]
        old = record["manifest"]
        if hashlib.sha256(old.encode()).hexdigest() != change["digest"]:
            raise ValueError("A Compose manifest changed since the storage preview.")
        if not all(item["running"] for item in record["services"].values()):
            raise ValueError("Start the existing Komodo services before localizing their storage.")
        command = compose_options(record, source)
        verify_config(command, record, record["services"], existing=True)
        with NamedTemporaryFile(mode="w", dir=source.parent) as test:
            test.write(change["compose"])
            test.flush()
            verify_config(compose_options(record, test.name), record, record["services"])
        validated.append((source, record, change["compose"], command))
    if not apply:
        return {"status": "preview", "services": sorted(item for _, record, _, _ in validated for item in record["services"])}
    for source, record, manifest, command in validated:
        services = record["services"]
        backup = source.with_name(f".{source.name}.before-local-storage")
        mode = stat.S_IMODE(source.stat().st_mode)
        if backup.exists():
            if private_manifest(backup) != record["manifest"]:
                raise ValueError("Review the existing storage migration backup.")
        else:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(record["manifest"])
        stopped, created = [], []
        owner = os.urandom(16).hex()
        installed = False
        try:
            volumes = set(docker("volume", "ls", "--quiet").splitlines())
            for state in services.values():
                if state["volume"] in volumes:
                    raise ValueError(f"Review the existing destination volume {state['volume']} before migration.")
                # Docker can return an existing volume if another operator created it after listing.
                docker("volume", "create", "--driver", "local", "--label", f"{MIGRATION_LABEL}={owner}", state["volume"])
                verify_volume(state["volume"], owner)
                created.append(state["volume"])
            for state in services.values():
                docker("stop", state["id"], timeout=90)
                stopped.append(state["id"])
            for state in services.values():
                copy_data(state, owner=owner)
            for volume in created:
                verify_volume(volume, owner)
            if private_manifest(source) != record["manifest"]:
                raise ValueError("The Compose manifest changed during the storage copy.")
            atomic_file(source, manifest, mode)
            installed = True
            docker(*command, "up", "--detach", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180",
                   *services, timeout=300)
            for service, state in services.items():
                try:
                    container, = json.loads(docker("inspect", "--type", "container", service))
                    verified = container["State"]["Running"] is True and any(
                        mount["Type"] == "volume" and mount.get("Name") == state["volume"]
                        and mount["Destination"] == state["destination"] for mount in container["Mounts"]
                    )
                except (KeyError, TypeError):
                    verified = False
                if not verified:
                    raise ValueError(f"Could not verify the local storage of {service}.")
                verify_volume(state["volume"], owner)
        except (OSError, ValueError) as original_error:
            try:
                if installed:
                    if private_manifest(source) != manifest:
                        raise ValueError("The Compose manifest changed during service recreation.")
                    atomic_file(source, record["manifest"], mode)
                    docker(*command, "up", "--detach", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180",
                           *services, timeout=300)
                elif stopped:
                    docker("start", *stopped)
                for volume in created:
                    verify_volume(volume, owner)
                    docker("volume", "rm", volume)
            except (OSError, ValueError):
                raise ValueError("Storage migration failed and remote rollback needs review.") from None
            raise ValueError(f"{original_error} The previous deployment was restored.") from None
    return {"status": "localized", "services": sorted(item for _, record, _, _ in validated for item in record["services"])}


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        host = payload["device"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host):
            raise ValueError("Invalid device name.")
        os.environ["HOSTNAME"] = host
        print(json.dumps(snapshot(host) if payload.get("read") else migrate(host, payload["changes"], payload["apply"])))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"error": str(error) if type(error) is ValueError else "Could not localize Komodo storage."}))
