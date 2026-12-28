"""Validate and deploy a platform Compose project using the local agent cache."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from ipaddress import IPv4Address, IPv4Network, ip_address
from itertools import pairwise
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.parse import urlsplit

PANGOLIN_FENCE_RUNTIME = Path("/run/onboardrr-pangolin")
PANGOLIN_BRIDGE_SERVICES = {"pangolin", "pangolin-gerbil", "pangolin-sql",
                           "postgres-logical", "postgres-recovery"}


def private_file(path):
    if not os.path.lexists(path):
        return False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Use a private, operator-owned file for {path.name}.")
    return True


def write_file(path, contents):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            # Do not replace a file concurrently created by the operator.
            os.link(pending, path)
        finally:
            pending.unlink()


def check_watcher(path):
    if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError("The Komodo configuration watcher is unavailable.")


def stage_manifest(path, contents, stack, host, previous_digest=None):
    exists = private_file(path)
    previous = path.read_bytes().decode() if exists else ""
    if previous_digest is not None and hashlib.sha256(previous.encode()).hexdigest() != previous_digest:
        raise ValueError("The OpenBao manifest changed during installation. Retry the operation.")
    if not exists:
        write_file(path, contents)
        return True
    if previous == contents:
        return False
    try:
        model = json.loads(previous)
        reusable = stack == "komodo" and model.get("name") == "komodo" and set(model["services"]) == {"komodo-agent"}
        reusable = reusable and model["services"]["komodo-agent"]["environment"]["PERIPHERY_CONNECT_AS"] == host
    except (KeyError, TypeError, ValueError, AttributeError):
        reusable = False
    if not (reusable or previous_digest is not None):
        raise ValueError(f"{path.name} already contains a different Compose project. Preserve it before replacing it.")
    backup = path.with_name(".compose.komodo.periphery.previous" if reusable else f".{path.name}.before-onboardrr")
    if not private_file(backup):
        write_file(backup, previous)
    elif backup.read_text() != previous and stack not in {"openbao", "baseline"}:
        raise ValueError(f"The backup for {path.name} differs from the current manifest.")
    with NamedTemporaryFile(mode="w", dir=path.parent) as staged:
        staged.write(contents)
        staged.flush()
        os.fsync(staged.fileno())
        pending = Path(staged.name).with_suffix(".replacement")
        os.link(staged.name, pending)
        try:
            if not private_file(path) or path.read_bytes().decode() != previous:
                raise ValueError("The Compose manifest changed during installation.")
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    return False


def compose_cli(home, environment):
    if not Path("/etc/config/uLinux.conf").is_file():
        return ["docker", "compose"]
    station = Path(subprocess.check_output([
        "/sbin/getcfg", "container-station", "Install_Path", "-d", "", "-f", "/etc/config/qpkg.conf",
    ], text=True, timeout=10).strip())
    if not station.is_absolute():
        raise ValueError("Container Station's Docker CLI is unavailable.")
    environment["DOCKER_CONFIG"] = str(home / ".docker")
    environment["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    launcher = home / ".config/onboardrr/bin/docker"
    return [str(launcher if os.access(launcher, os.X_OK) else station / "bin/docker"), "compose"]


def komodo_backend(home, cli, environment):
    active = set(subprocess.check_output(
        [cli[0], "ps", "--filter", "label=com.docker.compose.project=komodo",
         "--format", '{{.Label "com.docker.compose.service"}}'],
        env=environment, text=True, timeout=15,
    ).splitlines())
    if "komodo-mongodb" in active:
        return {"blockers": ["Stop the legacy Komodo MongoDB deployment after migrating its data to FerretDB."]}
    database = home / ".config/docker/komodo/db"
    state = database / "ferretdb"
    backend = {"backend": "ferretdb"}
    try:
        if os.path.lexists(state):
            if not state.is_dir() or state.resolve() != state:
                return {"blockers": ["Review the existing FerretDB state directory before deployment."]}
            if any(state.iterdir()):
                # Never hide a previous installation's state under a fresh volume.
                backend["ferretdb_bind"] = True
    except OSError:
        return {"blockers": ["Could not verify the existing FerretDB state directory."]}
    if active & {"komodo-postgres", "komodo-ferretdb"}:
        return backend

    documentdb, mongo = database / "documentdb", database / "data"
    try:
        if documentdb.is_dir() and any(documentdb.iterdir()):
            return backend
        if mongo.is_dir() and any(mongo.iterdir()):
            return {"blockers": ["Restore the legacy Komodo database into FerretDB before deployment."]}
    except PermissionError:
        return {"blockers": ["Could not verify the existing Komodo database directories."]}
    return backend


def protected_komodo_network(docker, name, environment):
    result = subprocess.run([docker, "network", "inspect", name], env=environment,
                            capture_output=True, text=True, timeout=15, check=False)
    if result.returncode:
        return False
    try:
        network, = json.loads(result.stdout)
        endpoints = {endpoint["Name"] for endpoint in network["Containers"].values()}
        return (network["Driver"] == "bridge"
                and network["Options"]["com.docker.network.bridge.name"] == "komodo-ha"
                and endpoints <= {"komodo", "komodo-postgres", "komodo-ferretdb"})
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def openbao_status(cli, environment):
    deadline = monotonic() + 90
    while monotonic() < deadline:
        try:
            result = subprocess.run(
                [cli[0], "exec", "openbao", "bao", "status", "-address=http://127.0.0.1:8200", "-format=json"],
                env=environment, capture_output=True, text=True, timeout=10, check=False,
            )
            if result.returncode in (0, 2):
                status = json.loads(result.stdout)
                if type(status["initialized"]) is bool and type(status["sealed"]) is bool:
                    return {"initialized": status["initialized"], "sealed": status["sealed"]}
        except (subprocess.TimeoutExpired, KeyError, TypeError, ValueError):
            pass
        sleep(2)
    raise ValueError("The OpenBao server did not answer its local status request. Check its container logs.")


BASELINE_AGENTS = {
    "komodo-agent": ("komodo", "compose.komodo.yml"),
    "openbao-agent-compose": ("secrets", "compose.openbao.yml"),
    "openbao-agent-komodo": ("secrets", "compose.openbao.yml"),
}
BASELINE_SERVICES = {*BASELINE_AGENTS, "beszel-agent", "beszel-proxy", "docker-api", "glances-agent", "newt", "node-exporter"}


def atomic_file(path, contents):
    if contents is None:
        if private_file(path):
            path.unlink()
        return
    private_file(path)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as staged:
        pending = Path(staged.name)
        try:
            staged.write(contents)
            staged.flush()
            os.fsync(staged.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _restore_file(path, previous, staged):
    """Keep operator edits and let the caller retry other resources independently."""
    try:
        current = path.read_text() if private_file(path) else None
        if current == previous:
            return True
        if current != staged:
            return False
        atomic_file(path, previous)
        return True
    except (OSError, ValueError):
        return False


def baseline_state(cli, environment, target):
    fmt = ('{"name":{{json .Name}},"id":{{json .ID}},"running":{{json .State.Running}},'
           '"labels":{{json .Config.Labels}}}')
    ids = subprocess.check_output([cli[0], "ps", "--all", "--quiet"], env=environment, text=True, timeout=20).split()
    rows = (subprocess.check_output([cli[0], "inspect", "--format", fmt, *ids],
                                    env=environment, text=True, timeout=30).splitlines() if ids else [])
    agents, imports, conflicts, local = {}, {}, {}, {}
    for line in rows:
        row = json.loads(line)
        labels = row["labels"] or {}
        service = labels.get("com.docker.compose.service")
        project = labels.get("com.docker.compose.project")
        files = labels.get("com.docker.compose.project.config_files")
        name = row["name"].removeprefix("/")
        if labels.get("com.docker.compose.oneoff", "").casefold() == "true":
            continue
        if service in BASELINE_SERVICES and project == "baseline" and files == str(target):
            if service in local:
                raise ValueError(f"Several containers match the baseline service {service}. Review the project.")
            local[service] = row
        elif name in BASELINE_AGENTS and service == name:
            expected, filename = BASELINE_AGENTS[name]
            source = target.with_name(filename)
            if project == expected and files == str(source) and private_file(source):
                if source.stat().st_size > 262144:
                    raise ValueError("An agent Compose manifest exceeds 256 KiB.")
                agents[expected] = source.read_text()
                imports[name] = row
            else:
                conflicts[name] = True
        elif name in BASELINE_SERVICES or (project in {"docker", "monitoring", "network"} and service in BASELINE_SERVICES):
            conflicts[service if service in BASELINE_SERVICES else name] = True
    return agents, imports, conflicts, local


def retire_periphery(request, home, docker, environment):
    name = request["name"]
    environment = {**environment, "DOCKER_HOST": "unix:///var/run/docker.sock"}
    workspace = home / ".docker/compose"
    paths = {project: workspace / f"compose.{project}.yml" for project in ("baseline", "komodo")}

    def containers():
        # A renamed service or a foreign container using the reserved name must block removal.
        ids = set()
        for condition in ("name=^/komodo-agent$", "label=com.docker.compose.service=komodo-agent"):
            ids.update(subprocess.check_output(
                [docker, "ps", "--all", "--quiet", "--no-trunc", "--filter", condition],
                env=environment, text=True, timeout=20,
            ).split())
        return ids

    ids = containers()
    if len(ids) > 1:
        raise ValueError("Several containers match Periphery. Review their Compose projects.")
    identifier = next(iter(ids), None)
    project = None
    if identifier:
        row, = json.loads(subprocess.check_output(
            [docker, "inspect", "--type", "container", identifier], env=environment, text=True, timeout=20,
        ))
        labels = row["Config"].get("Labels") or {}
        project = labels.get("com.docker.compose.project")
        source = labels.get("com.docker.compose.project.config_files")
        if (row["Id"] != identifier or row["Name"] != "/komodo-agent" or project not in paths
                or labels.get("com.docker.compose.oneoff", "").casefold() == "true"
                or labels.get("com.docker.compose.service") != "komodo-agent"):
            raise ValueError("The installed container is not a managed Periphery service.")
        if project == "komodo" and source in {
            str(workspace / name / "docker-compose.komodo.yml"),
            str(home / ".config/onboardrr/periphery/compose.yaml"),
            str(workspace / name / "periphery/compose.yaml"),
        }:
            return {"device": name, "status": "blocked", "legacy_periphery": True,
                    "blockers": ["Use retire-host to stop the recorded legacy Periphery deployment."]}
        values = dict(item.split("=", 1) for item in row["Config"].get("Env") or [] if "=" in item)
        root = values.get("PERIPHERY_ROOT_DIRECTORY")
        managed_volume = root and any(
            mount.get("Type") == "volume" and mount.get("Name") == f"{name}_periphery_data"
            and mount.get("Destination") == root for mount in row["Mounts"]
        )
        if (source != str(paths[project]) or not managed_volume
                or not row["Config"]["Image"].startswith("ghcr.io/moghtech/komodo-periphery:")
                or values.get("PERIPHERY_CONNECT_AS", name) != name):
            raise ValueError("The installed Periphery service does not use this host's local project and volume.")

    manifests = {}
    for key, path in paths.items():
        if private_file(path):
            if path.stat().st_size > 262144:
                raise ValueError("A local Compose manifest exceeds 256 KiB.")
            manifests[key] = path.read_text()
    digests = {key: hashlib.sha256(text.encode()).hexdigest() for key, text in manifests.items()}
    if request.get("read"):
        return {"project": project, "container": identifier, "manifests": manifests, "digests": digests}
    selected = request["project"]
    if (not request["apply"] or request["container"] != identifier or digests != request["digests"]
            or selected not in manifests or (project and selected != project)):
        raise ValueError("Periphery changed during preparation. Retry the removal.")
    target = paths[selected]
    remove_settings = selected == "baseline" and not request["compose"]
    settings = home / ".config/onboardrr/platform/baseline.env"
    previous_settings = settings.read_bytes() if remove_settings and private_file(settings) else None
    if identifier:
        subprocess.run([docker, "rm", "--force", identifier], check=True, env=environment,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if containers():
        raise ValueError("Docker did not confirm removal of the Periphery agent.")
    if not private_file(target) or target.read_text() != manifests[selected]:
        raise ValueError("The Periphery manifest changed during removal. Review the current file.")
    if remove_settings:
        if (settings.read_bytes() if private_file(settings) else None) != previous_settings:
            raise ValueError("The baseline settings changed during removal. Review the current file.")
        atomic_file(settings, None)
    atomic_file(target, request["compose"])
    return {"device": name, "project": selected, "services": ["komodo-agent"], "status": "removed"}


def baseline_settings(settings, values, *, retain_legacy_home=False):
    saved = {}
    if private_file(settings):
        message = "Review the private baseline Compose environment."
        for line in settings.read_text().splitlines():
            key, separator, value = line.partition("=")
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or not separator:
                raise ValueError(message)
            if key != "ONBOARDRR_HOME":
                try:
                    saved[key] = json.loads(value)
                except ValueError:
                    raise ValueError(message) from None
                if not isinstance(saved[key], str):
                    raise ValueError(message)
    if retain_legacy_home:
        values = {**values, "ONBOARDRR_HOME": str(Path.home())}
    return "".join(f"{key}={json.dumps(value.replace('$', '$$'))}\n"
                   for key, value in sorted({**{key: value.replace('$$', '$') for key, value in saved.items()},
                                             **values}.items()))


def docker_socket_group(path=Path("/var/run/docker.sock")):
    message = "The Docker monitoring filter requires a Unix socket at /var/run/docker.sock."
    try:
        info = path.stat()
    except OSError as error:
        raise ValueError(message) from error
    if not stat.S_ISSOCK(info.st_mode):
        raise ValueError(message)
    return str(info.st_gid)


def baseline_transaction(target, settings, contents, metadata, previous_digest, selected, imports, local,
                         command, cli, environment, workspace, source_changes, *, settings_digest=None):
    prior = target.read_text() if private_file(target) else None
    if hashlib.sha256((prior or "").encode()).hexdigest() != previous_digest:
        raise ValueError("The baseline changed during preparation. Retry the operation.")
    old_settings = settings.read_text() if private_file(settings) else None
    if settings_digest is not None and hashlib.sha256((old_settings or "").encode()).digest() != settings_digest:
        raise ValueError("The baseline settings changed during preparation. Retry the operation.")
    previous = []
    sources = {}
    updated_sources = []
    for project, change in source_changes.items():
        filename = {"komodo": "compose.komodo.yml", "secrets": "compose.openbao.yml"}[project]
        source = workspace / filename
        if not private_file(source):
            raise ValueError("An agent manifest changed during preparation.")
        content = source.read_text()
        if hashlib.sha256(content.encode()).hexdigest() != change["digest"]:
            raise ValueError("An agent manifest changed during preparation.")
        backup = source.with_name(f".{filename}.before-baseline")
        if private_file(backup) and backup.read_text() != content:
            raise ValueError(f"Review the previous {filename} baseline migration backup.")
        sources[source] = (backup, content, change["compose"])

    def docker(*args):
        subprocess.run([cli[0], *args], env=environment, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=True)

    deployment = [*command, "--project-directory", str(workspace), "--file", str(target)]
    try:
        atomic_file(settings, metadata)
        atomic_file(target, contents)
        for name, row in imports.items():
            if name in selected:
                archived = name + "-before-baseline"
                docker("rename", row["id"], archived)
                previous.append((name, row))
                if row["running"]:
                    docker("stop", row["id"])
        subprocess.run([*deployment, "up", "--detach", "--wait", "--wait-timeout", "180", *selected],
                       check=True, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=760)
        for source, (backup, old, new) in sources.items():
            if not private_file(source) or source.read_text() != old:
                raise ValueError("An agent manifest changed during baseline startup.")
            if not private_file(backup):
                write_file(backup, old)
            elif backup.read_text() != old:
                raise ValueError("An agent backup changed during baseline startup.")
            atomic_file(source, new)
            updated_sources.append(source)
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            _, _, _, created = baseline_state(cli, environment, target)
            for service in selected:
                if service not in local and service in created:
                    docker("rm", "--force", created[service]["id"])
            manifest_restored = _restore_file(target, prior, contents)
            settings_restored = _restore_file(settings, old_settings, metadata)
            complete = manifest_restored and settings_restored
            for source in reversed(updated_sources):
                _, old, new = sources[source]
                if not _restore_file(source, old, new):
                    complete = False
            restoring = [name for name in selected if name in local and local[name]["running"]]
            if complete and prior and restoring:
                subprocess.run([*deployment, "up", "--detach", "--wait", "--wait-timeout", "180", *restoring],
                               check=True, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=300)
            for name, row in reversed(previous):
                docker("rename", row["id"], name)
                if row["running"]:
                    docker("start", row["id"])
            if not complete:
                raise ValueError("A platform file changed during rollback.")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError("The baseline failed and could not fully restore the previous agents.") from None
        raise ValueError("The baseline could not start. Its previous Compose files and agents were restored.") from None
    for _, row in previous:
        # They are stopped. Remove only containers explicitly migrated by this transaction.
        subprocess.run([cli[0], "rm", row["id"]], env=environment, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)


def topology_environment(home, host, stack, role, project):
    cache = home / ".config/docker/openbao/compose/cache"
    previous = home / ".config/docker/compose-openbao/cache"
    files = []
    # PG18 uses the same service credentials and base paths as the matching logical role.
    for name in dict.fromkeys(("config", host, stack, role.removesuffix("-pg18"), role, project)):
        for directory in (cache, previous):
            if private_file(path := directory / f"{name}.env") and path.stat().st_size:
                files.append(path)
                break
    if role == "openbao-raft":
        bootstrap = home / ".config/docker/openbao/bootstrap/openbao-raft.env"
        if private_file(bootstrap) and bootstrap.stat().st_size:
            files.append(bootstrap)
    return files


def fallback_environment(paths, environment):
    # Later --env-file entries override earlier values, including explicit empty assignments.
    values = {}
    for path in paths:
        for line in Path(path).read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key.strip()] = value.strip().strip("\"'")
    return {**values, **environment}


def topology_config(command, contents, required, environment):
    config = [*command, "--profile", "*", "--file", "-", "config"]
    result = subprocess.run([*config, "--environment"],
                            input=contents, capture_output=True, text=True, env=environment, timeout=30, check=False)
    # A missing required interpolation can prevent Compose from listing the environment.
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode:
        paths = [path for option, path in pairwise(command) if option == "--env-file"]
        values = {**values, **fallback_environment(paths, environment)}
    missing = [key for key in required if not values.get(key)]
    if missing:
        return None, ["The OpenBao Compose environment needs: " + ", ".join(missing) + "."]
    result = subprocess.run([*config, "--format", "json"],
                            input=contents, capture_output=True, text=True, env=environment, timeout=30, check=False)
    if result.returncode:
        return None, ["Docker Compose rejected the topology. Check its environment and network settings."]
    return json.loads(result.stdout), []


def private_directory(directory):
    if not os.path.lexists(directory):
        return False
    info = directory.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def distinct_voters(voters):
    if not isinstance(voters, list) or len(voters) < 3:
        return False
    origins = set()
    for url in voters:
        if not isinstance(url, str) or any(c.isspace() for c in url):
            return False
        try:
            endpoint = urlsplit(url)
            host = (endpoint.hostname or "").rstrip(".")
            if (endpoint.scheme != "https" or not host or endpoint.username is not None
                    or endpoint.port == 0 or endpoint.netloc.endswith(":")):
                return False
            origins.add((ip_address(host) if ":" in host else host.casefold(), endpoint.port or 443))
        except ValueError:
            return False
    return len(origins) == len(voters)


def check_authentik_admission(directory, host):
    files = ("admission_gate.py", "failover_authority.py", "authentik.json",
             "generation.json", "ca.pem", "certificate.pem", "key.pem", "password")
    if not private_directory(directory):
        return False
    for name in files:
        path = directory / name
        if not private_file(path) or not path.stat().st_size:
            return False
    try:
        config = json.loads((directory / "authentik.json").read_text())
        enrollment = json.loads((directory / "generation.json").read_text())
    except (OSError, ValueError):
        return False
    expected = {"authority_key": "/homelab/failover/authentik", "node": host,
                "generation_file": "/admission/generation.json", "listen_port": 8080,
                "listen_address": "0.0.0.0", "cert": "/admission/certificate.pem",
                "key": "/admission/key.pem", "password_file": "/admission/password",
                "ca": "/admission/ca.pem", "username": "authority-reader"}
    if not isinstance(config, dict) or not expected.items() <= config.items():
        return False
    return (distinct_voters(config.get("endpoints"))
            and isinstance(config.get("cluster_id"), str) and config["cluster_id"].isdecimal()
            and isinstance(enrollment, dict) and enrollment.get("node") == host
            and type(enrollment.get("generation")) is int and enrollment["generation"] > 0)


def check_standby_bridge(model, docker, environment):
    settings = model["services"]["standby-oidc"]["environment"]
    network = model["networks"]["default"]
    if not network.get("internal") or not network.get("name"):
        return False
    result = subprocess.run([docker, "network", "inspect", network["name"]],
                            capture_output=True, env=environment, timeout=15, check=False)
    if result.returncode:
        return False
    try:
        bridge, = json.loads(result.stdout)
        subnet, = bridge["IPAM"]["Config"]
        gateway = IPv4Address(settings["BRIDGE_GATEWAY"])
        cidr = IPv4Network(settings["BRIDGE_SUBNET"])
        return (bridge["Internal"] is True and bridge["Driver"] == "bridge"
                and cidr.is_private and gateway in cidr and str(gateway) == subnet["Gateway"]
                and str(cidr) == subnet["Subnet"] and not gateway.is_unspecified)
    except (ValueError, KeyError, TypeError):
        return False


def topology_prerequisites(model, staged_assets, parked, docker, environment):
    missing = set()
    if "standby-oidc" in model["services"] and not check_standby_bridge(model, docker, environment):
        missing.add("matching internal Docker bridge for standby OIDC")
    if "openbao-raft" in model["services"]:
        mounts = {m["target"]: Path(m["source"]) for m in model["services"]["openbao-raft"].get("volumes", [])
                  if m.get("type") == "bind"}
        config = mounts.get("/openbao/config")
        data = mounts.get("/openbao/data")
        if not config or not data or data.parent != config.parent or data.is_symlink() or data.name not in {
            "data", "data-ethernet",
        }:
            missing.add("valid Raft data directory beside the configuration")
        elif data.name == "data" and (config.parent / "data-ethernet/raft").exists():
            missing.add("OPENBAO_RAFT_DATA_DIRECTORY=data-ethernet")
    bridge_marker = PANGOLIN_FENCE_RUNTIME / "direct-endpoints"
    endpoints = None
    if model["services"].keys() & PANGOLIN_BRIDGE_SERVICES and bridge_marker.exists():
        try:
            data = bridge_marker.lstat()
            if stat.S_ISREG(data.st_mode) and not data.st_mode & 0o022 and data.st_uid == 0:
                endpoints = json.loads(bridge_marker.read_text())
        except (OSError, ValueError):
            pass
        if not isinstance(endpoints, dict):
            missing.add(f"valid root-owned {bridge_marker}")
            endpoints = None
    for service_name, service in model["services"].items():
        if service_name in PANGOLIN_BRIDGE_SERVICES:
            mac = ((service.get("networks") or {}).get("default") or {}).get("mac_address")
            if (mac or endpoints is not None) and (
                not mac or endpoints is None or endpoints.get(service_name) != mac
            ):
                missing.add(f"{service_name} Ethernet enrollment in {bridge_marker}")
        if service_name in {"pangolin-gerbil", "pangolin-traefik"}:
            fence = (service.get("environment") or {}).get("PANGOLIN_FENCE_RUNTIME_DIR")
            marker = PANGOLIN_FENCE_RUNTIME / "fence-ready"
            if (fence or endpoints is not None) and (fence != str(marker.parent) or not marker.is_file()):
                missing.add(str(marker))
        mounts = service.get("volumes", [])
        if service_name == "platform-handoff":
            required = {"/controller", "/identity", "/etc/passwd"}
            targets = {mount.get("target") for mount in mounts if mount.get("type") == "bind"}
            if len(mounts) != len(required) or targets != required:
                missing.add("private read-only controller inputs")
                continue
        if service_name in {"authentik-admission", "standby-admission"}:
            enrollment = mounts[0] if len(mounts) == 1 else {}
            target = "/admission" if service_name == "authentik-admission" else enrollment.get("source")
            if enrollment.get("type") != "bind" or enrollment.get("target") != target:
                missing.add(f"private enrollment bind for {service_name}")
                continue
        for mount in mounts:
            if mount.get("type") == "bind":
                source = Path(mount["source"])
                if (parked and mount["target"] == "/recovery/armed") or source in staged_assets:
                    continue
                if not source.exists():
                    missing.add(str(source))
                elif service_name == "openbao-raft" and mount["target"] == "/openbao/config":
                    if not (source / "raft.hcl").is_file():
                        missing.add(str(source / "raft.hcl"))
                elif service_name == "postgres-logical" and mount["target"] == "/home/postgres/pgdata":
                    for filename in ("PG_VERSION", "logical-server.crt", "logical-server.key"):
                        if not (source / "pgdata" / filename).is_file():
                            missing.add(str(source / "pgdata" / filename))
                elif service_name == "failover-etcd" and mount["target"] == "/tls":
                    for filename in ("client-ca.crt", "peer-ca.crt", "server.crt", "server.key",
                                     "peer.crt", "peer.key", "health.crt", "health.key"):
                        path = source / filename
                        if not private_file(path) or not path.stat().st_size:
                            missing.add(str(path))
                elif service_name == "platform-handoff":
                    if mount["target"] == "/etc/passwd":
                        if (not mount.get("read_only") or not private_file(source)
                                or source.read_text() != "controller:x:1000:1000::/tmp:/bin/false\n"):
                            missing.add(str(source))
                        continue
                    names = {
                        "/controller": ("platform_handoff.py", "admission_gate.py", "failover_authority.py"),
                        "/identity": ("controller.json", "known_hosts", "local", "ca.pem", "certificate.pem",
                                      "key.pem", "password"),
                    }
                    if not mount.get("read_only") or not private_directory(source):
                        missing.add("private read-only controller inputs")
                    else:
                        for filename in names[mount["target"]]:
                            path = source / filename
                            if not private_file(path) or not path.stat().st_size:
                                missing.add(str(path))
                elif mount["target"] == "/run/authentik-writer":
                    for filename in ("server.crt", "db-password"):
                        path = source / filename
                        if not private_file(path) or not path.stat().st_size:
                            missing.add(str(path))
                elif service_name == "authentik-admission":
                    if not mount.get("read_only") or not check_authentik_admission(source, environment["HOSTNAME"]):
                        missing.add(f"private Authentik enrollment in {source}")
                elif service_name == "standby-admission":
                    if not mount.get("read_only") or not private_directory(source):
                        missing.add(f"private read-only standby enrollment in {source}")
                        continue
                    for filename in ("admission_gate.py", "failover_authority.py", "standby-gate.json"):
                        path = source / filename
                        if not private_file(path) or not path.stat().st_size:
                            missing.add(str(path))
        if service.get("devices"):
            for device in service["devices"]:
                source = device.get("source") if isinstance(device, dict) else device.split(":")[0]
                if not Path(source).exists():
                    missing.add(source)
    for volume in model.get("volumes", {}).values():
        if volume.get("external") and subprocess.run(
            [docker, "volume", "inspect", volume["name"]],
            capture_output=True, env=environment, timeout=15, check=False,
        ).returncode:
            missing.add(f"Docker volume {volume['name']}")
    return sorted(missing)


def deploy_topology(request, home):
    name, stack, role = request["name"], request["stack"], request["topology"]
    role_pattern = r"[a-z0-9][a-z0-9-]{0,62}"
    if not re.fullmatch(role_pattern, role):
        raise ValueError("Invalid platform topology.")
    workspace = home / ".docker/compose"
    settings_root = home / ".config/onboardrr/platform"
    assets = {settings_root / "assets" / key: value for key, value in request["assets"].items()
              if re.fullmatch(r"[a-z][a-z0-9-]*\.cfg", key)}
    if len(assets) != len(request["assets"]):
        raise ValueError("Invalid platform asset name.")
    for path, contents in assets.items():
        if os.path.lexists(path) and (path.is_symlink() or not path.is_file() or path.read_text() != contents):
            raise ValueError(f"Review the existing platform asset {path.name}.")
    environment = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
                   if key in os.environ}
    metadata = {"HOSTNAME": name, "ONBOARDRR_ASSETS": str(settings_root / "assets"),
                "ONBOARDRR_TOPOLOGY": role, **request["kuma_tcp"]}
    environment.update(metadata, HOME=str(home), USER=home.name, COMPOSE_REMOVE_ORPHANS="false")
    cli = compose_cli(home, environment)
    status = {"device": name, "stack": stack, "topology": role,
              "status": "preview", "projects": [], "blockers": []}
    planned = []
    for project in request["projects"]:
        project_name = project["name"]
        if not re.fullmatch(role_pattern, project_name):
            raise ValueError("Invalid platform Compose project name.")
        target = workspace / f"compose.{project_name}.yml"
        settings = settings_root / f"{project_name}.env"
        previous = target.read_text() if private_file(target) else None
        old_settings = settings.read_text() if private_file(settings) else None
        owns_target = bool(old_settings and f'ONBOARDRR_TOPOLOGY={json.dumps(role)}' in old_settings.splitlines())
        if old_settings and "ONBOARDRR_TOPOLOGY=" in old_settings and not owns_target:
            status["blockers"].append(f"{project_name} is assigned to another platform topology.")
        elif previous is not None and previous != project["compose"] and not owns_target and not request["adopt"]:
            status["blockers"].append(f"Review and explicitly adopt the existing {project_name} Compose manifest.")
        elif previous is not None and previous != project["compose"] and request["adopt"]:
            backup = target.with_name(f".{target.name}.before-topology")
            if private_file(backup) and backup.read_text() != previous:
                status["blockers"].append(f"Review the existing adoption backup for {target.name}.")
        active_sources = subprocess.check_output(
            [cli[0], "ps", "-a", "--filter", f"label=com.docker.compose.project={project_name}",
             "--format", '{{.Label "com.docker.compose.project.config_files"}}'],
            env=environment, text=True, timeout=20,
        ).splitlines()
        if any(source != str(target) for source in active_sources) and not request["adopt"]:
            status["blockers"].append(f"Release {project_name} from its current manager before adopting it.")
        if role.endswith("-pg18") and previous != project["compose"] and (active_sources or previous is not None):
            status["blockers"].append(f"Preserve the enrolled {project_name} definition. Use platform-sync to check it.")
        command = [*cli, "--project-name", project_name, "--project-directory", str(workspace)]
        files = topology_environment(home, name, stack, role, project_name)
        for path in files or [Path(os.devnull)]:
            command.extend(("--env-file", str(path)))
        model, blockers = topology_config(command, project["compose"], project["required"], environment)
        status["blockers"].extend(blockers)
        report = {"name": project_name, "compose": str(target), "services": project["services"]}
        status["projects"].append(report)
        if model is None:
            continue
        if not set(project["services"]) <= model["services"].keys():
            raise ValueError("Compose resolved a different platform service list.")
        missing = topology_prerequisites(model, assets, request["stage_only"], cli[0], environment)
        if missing:
            report["missing_inputs"] = missing
            if not request["stage_only"]:
                status["blockers"].append(f"Restore the local inputs for {project_name}: " + ", ".join(missing) + ".")
        external = model.get("networks", {}).get("default", {})
        if external.get("external") and external["name"] != name and subprocess.run(
            [cli[0], "network", "inspect", external["name"]],
            capture_output=True, env=environment, timeout=15, check=False,
        ).returncode:
            status["blockers"].append(f"Prepare the existing external network {external['name']}.")
        planned.append((project, target, settings, previous, old_settings, files, command,
                        external.get("external") and external["name"] == name))
    if status["blockers"] or not request["apply"]:
        return status
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if assets:
        (settings_root / "assets").mkdir(mode=0o700, exist_ok=True)
    for path, contents in assets.items():
        if not path.exists():
            write_file(path, contents)
            path.chmod(0o644)
    for project, target, settings, previous, old_settings, files, command, host_network in planned:
        if ((target.read_text() if private_file(target) else None) != previous
                or (settings.read_text() if private_file(settings) else None) != old_settings):
            raise ValueError("The platform files changed during preparation. Retry the operation.")
        # Keep the effective environment discoverable by local Compose maintenance.
        # Save references to the rendered files rather than duplicating their secrets.
        values = {**metadata, "ONBOARDRR_COMPOSE_ENV_FILES": json.dumps([str(path) for path in files])}
        data = "".join(f"{key}={json.dumps(value)}\n" for key, value in sorted(values.items()))
        if previous is not None and previous != project["compose"] and request["adopt"]:
            backup = target.with_name(f".{target.name}.before-topology")
            if not private_file(backup):
                write_file(backup, previous)
            elif backup.read_text() != previous:
                raise ValueError("The adoption backup changed during preparation. Retry the operation.")
        try:
            atomic_file(target, project["compose"])
            atomic_file(settings, data)
        except (OSError, ValueError):
            manifest_restored = _restore_file(target, previous, project["compose"])
            settings_restored = _restore_file(settings, old_settings, data)
            if not (manifest_restored and settings_restored):
                raise ValueError("Could not fully restore the previous topology files. Review them before retrying.") from None
            raise
        if request["stage_only"]:
            continue
        if host_network and subprocess.run([cli[0], "network", "inspect", name], capture_output=True,
                                           env=environment, timeout=15, check=False).returncode:
            subprocess.run([cli[0], "network", "create", "--driver", "bridge", name],
                           capture_output=True, env=environment, timeout=30, check=True)
        args = [*command, "--file", str(target), "up", "--detach", "--wait", "--wait-timeout", "180"]
        applied = subprocess.run(args, env=environment, capture_output=True, text=True, timeout=230, check=False)
        if applied.returncode:
            status["blockers"].append(f"Compose staged {target.name} but did not make all its services ready.")
            return {**status, "status": "incomplete"}
    return {**status, "status": "staged" if request["stage_only"] else "running"}


def layout_containers(docker, environment):
    fields = ["{{.ID}}", '{{.Label "com.docker.compose.project"}}', '{{.Label "com.docker.compose.service"}}',
              "{{.State}}", "{{.Image}}", "{{.Status}}"]
    output = subprocess.check_output(
        [docker, "ps", "-a", "--format", "\t".join(fields)], text=True, env=environment, timeout=30,
    )
    containers = {}
    for line in output.splitlines():
        identifier, project, service, state, image, status = line.split("\t", 5)
        if project and service:
            containers.setdefault((project, service), []).append((state, image, "unhealthy" in status or "health: starting" in status, identifier))
    return containers


def layout_manifest(path, definition):
    if path.resolve() != path:
        raise ValueError(f"Check the local Compose path for {path.name}.")
    if private_file(path):
        info = path.stat()
        if info.st_nlink != 1 or info.st_size > 262144:
            raise ValueError(f"Use a regular single-link file for {path.name}.")
        data = path.read_bytes()
        restored = False
    elif definition.get("restore"):
        data = definition["restore"].encode()
        restored = True
    else:
        raise ValueError(f"Restore the reviewed {path.name} first.")
    if hashlib.sha256(data).hexdigest() != definition["digest"]:
        raise ValueError(f"Review the changed {path.name} before proceeding.")
    return data.decode(), restored


def matches_pg18_image(image, approved):
    # Docker can display only the tag. Never discard an available digest.
    approved = approved.removeprefix("docker.io/")
    return image.removeprefix("docker.io/") in (approved, approved.partition("@")[0])


def pg18_command(home, cli, environment, project, definition, database, contents, previous):
    service, image = database
    stack = "authentik" if service.startswith("authentik-") else "pangolin"
    files = topology_environment(home, environment["HOSTNAME"], stack, definition["role"], project)
    settings = home / ".config/onboardrr/platform" / f"{project}.env"
    if private_file(settings):
        if (settings.resolve() != settings or settings.stat().st_nlink != 1
                or f'ONBOARDRR_TOPOLOGY="{definition["role"]}"' not in settings.read_text().splitlines()):
            raise ValueError(f"Verify the local PostgreSQL 18 settings for {project}.")
        files.append(settings)
    command = [*cli, "--project-name", project, "--project-directory", str(home / ".docker/compose")]
    for path in files or [Path(os.devnull)]:
        command.extend(("--env-file", str(path)))
    required = set(re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?\?[^}]*)?\}", contents))
    model, blockers = topology_config(command, contents, required, environment)
    if blockers:
        raise ValueError(blockers[0])
    spec = model["services"][service]
    if (spec.get("image", "").removeprefix("docker.io/") != image.removeprefix("docker.io/")
            or spec.get("build") or spec.get("restart") != "always"
            or "PG_VERSION" not in str(spec.get("entrypoint"))):
        raise ValueError(f"Check the PostgreSQL 18 image, startup guard and restart policy for {project}.")
    target = "/var/lib/postgresql" if stack == "authentik" else "/home/postgres/pgdata"
    mounts = [mount for mount in spec.get("volumes", []) if mount["target"] == target]
    if len(mounts) != 1:
        raise ValueError(f"Restore the enrolled PostgreSQL 18 data mount for {project}.")
    mount, = mounts
    if mount["type"] == "bind":
        root = Path(mount["source"])
        # Some Compose releases omit false from the resolved JSON, including on Fly.
        if (not root.is_absolute() or root.resolve() != root or not root.is_dir()
                or mount.get("bind", {}).get("create_host_path", False) is not False):
            raise ValueError(f"Use an existing, dedicated PostgreSQL 18 directory for {project}.")
    elif mount["type"] != "volume" or not model["volumes"][mount["source"]].get("external"):
        raise ValueError(f"Restore the external PostgreSQL 18 volume for {project}.")
    # Inspect only the enrolled database. Other services in this project stay untouched.
    missing = topology_prerequisites({**model, "services": {service: spec}}, {}, False, cli[0], environment)
    if missing:
        raise ValueError(f"Restore the PostgreSQL 18 inputs for {project}: " + ", ".join(missing) + ".")
    network = model["networks"]["default"]
    if not network.get("external") or not network.get("name"):
        raise ValueError(f"Restore the external network for {project}.")
    target = home / ".docker/compose" / f"compose.{project}.yml"
    if previous:
        # A stopped container might still reference a pre-migration image or volume.
        config_hash = subprocess.check_output(
            [*command, "--file", str(target), "--profile", "*", "config", "--hash", service],
            env=environment, timeout=30, stderr=subprocess.DEVNULL, text=True,
        ).split()
        observed, _, source = subprocess.check_output(
            [cli[0], "inspect", "--type", "container", "--format",
             ('{{index .Config.Labels "com.docker.compose.config-hash"}}\t'
              '{{index .Config.Labels "com.docker.compose.project.config_files"}}'), previous[0][3]],
            env=environment, timeout=20, stderr=subprocess.DEVNULL, text=True,
        ).rstrip("\n").partition("\t")
        if (source != str(target) or not re.fullmatch(r"[a-f0-9]{64}", observed)
                or config_hash != [service, observed]):
            raise ValueError(f"The running or stopped {project} container differs from its reviewed configuration.")
    return [*command, "--file", str(target), "up", "--detach", "--no-build", "--no-deps", "--pull", "never", "--no-recreate",
            "--wait", "--wait-timeout", "180", service]


def stage_layout(request, home, workspace):
    """Populate missing reviewed files offline. Never replace or start a project."""
    root = home / ".config/onboardrr/platform"
    reports, pending, blockers = {}, {}, []
    for project in request["projects"]:
        if project not in request["definitions"]:
            reports[project] = {"state": "separate-restore"}
            continue
        definition = request["definitions"][project]
        path = workspace / f"compose.{project}.yml"
        try:
            contents, missing = layout_manifest(path, definition)
            reports[project] = {"state": "missing" if missing else "preserved"}
            if missing:
                pending[path] = contents
            role = definition["role"]
            settings = root / f"{project}.env"
            if settings.resolve() != settings:
                raise ValueError(f"Check the metadata path for {project}.")
            if private_file(settings):
                markers = [line for line in settings.read_text().splitlines() if line.startswith("ONBOARDRR_TOPOLOGY=")]
                if role == "reviewed-external" or markers != [f'ONBOARDRR_TOPOLOGY="{role}"']:
                    raise ValueError(f"Review the existing ownership metadata for {project}.")
            elif role != "reviewed-external":
                if not missing:
                    raise ValueError(f"Verify the owner of the existing project {project} before restoring settings.")
                # Reconstruct references to the host's own files. Never copy a controller environment.
                refs = topology_environment(home, request["name"], role.split("-")[0], role, project)
                metadata = {"HOSTNAME": request["name"], "ONBOARDRR_TOPOLOGY": role,
                            "ONBOARDRR_ASSETS": str(root / "assets"),
                            "ONBOARDRR_COMPOSE_ENV_FILES": json.dumps([str(path) for path in refs])}
                connection = os.environ.get("SSH_CONNECTION", "").split()
                if len(connection) == 4 and "${HOST_IP}" in contents and ip_address(connection[2]).version == 4:
                    metadata["HOST_IP"] = connection[2]
                pending[settings] = "".join(f"{key}={json.dumps(value)}\n" for key, value in sorted(metadata.items()))
        except ValueError as error:
            blockers.append(str(error))
            reports[project] = {"state": "review"}
    for name, contents in request["assets"].items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*\.cfg", name):
            raise ValueError("Invalid platform asset.")
        path = root / "assets" / name
        if path.resolve() != path or (path.exists() and (
                not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_uid != os.getuid()
                or path.stat().st_mode & 0o022 or path.stat().st_size != len(contents.encode())
                or path.read_bytes() != contents.encode())):
            blockers.append(f"Review the existing platform asset {name}.")
        elif not path.exists():
            pending[path] = contents
    status = "blocked" if blockers else "preview"
    if request["apply"] and not blockers:
        created = {}
        try:
            for path, contents in pending.items():
                path.parent.mkdir(exist_ok=True, mode=0o700, parents=True)
                if path.resolve() != path:
                    raise ValueError("The restore destination changed.")
                write_file(path, contents)
                created[path] = path.stat().st_ino
                if path.suffix == ".cfg":
                    path.chmod(0o644)
        except (ValueError, OSError):
            for path, inode in reversed(created.items()):
                if (path.resolve() == path and path.is_file() and path.stat().st_ino == inode
                        and path.read_bytes() == pending[path].encode()):
                    path.unlink()
            raise ValueError("The restore destination changed. Review the platform files before retrying.") from None
        for report in reports.values():
            if report["state"] == "missing":
                report["state"] = "staged"
        status = "staged"
    return {"device": request["name"], "status": status, "projects": reports,
            "blockers": blockers, "files": [p.name for p in pending]}


def reconcile_layout(request, home):
    host = request["name"]
    env = {key: os.environ[key] for key in ("PATH", "DOCKER_CONFIG", "XDG_RUNTIME_DIR") if key in os.environ}
    env.update(HOME=str(home), USER=home.name, HOSTNAME=host, COMPOSE_REMOVE_ORPHANS="false",
               ONBOARDRR_ASSETS=str(home / ".config/onboardrr/platform/assets"))
    result = {"device": host, "status": "preview", "projects": {}, "blockers": []}
    blockers = result["blockers"]
    pending = []
    workspace = home / ".docker/compose"
    if host == "goku" and workspace.is_symlink() and workspace.resolve() == Path("/share/compose").resolve():
        workspace = workspace.resolve(strict=True)
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) for name in (host, *request["projects"])):
        raise ValueError("Invalid platform project name.")
    if request["stage_only"]:
        return stage_layout(request, home, workspace)
    cli = compose_cli(home, env)
    running = layout_containers(cli[0], env)
    for project, expected in request["projects"].items():
        database = request["databases"].get(project)
        definition = request["definitions"].get(project)
        owner = "komodo" if project in request["komodo"] else "local"
        report = {"owner": owner, "expected": expected, "state": "running" if expected else "parked"}
        result["projects"][project] = report
        path = workspace / f"compose.{project}.yml"
        if definition:
            try:
                contents, _ = layout_manifest(path, definition)
            except ValueError as error:
                blockers.append(str(error))
                report["state"] = "review"
                continue
        if database and definition is None:
            raise ValueError(f"Review the local database owner for {project}.")
        if not expected and any(p == project and any(r[0] not in {"created", "exited"} for r in rows)
                                for (p, _), rows in running.items()):
            blockers.append(f"{project} is no longer parked. Check failover authority.")
            report["state"] = "active-standby"
        for service in expected:
            rows = running.get((project, service), [])
            is_db = database and database[0] == service
            if is_db and any(not matches_pg18_image(row[1], database[1]) for row in rows):
                blockers.append(f"Check the PostgreSQL 18 container image for {project}.")
                report["state"] = "review"
                continue
            if len(rows) == 1 and rows[0][0] == "running":
                if rows[0][2]:
                    blockers.append(f"Wait for {project}/{service} to become healthy.")
                    report["state"] = "unhealthy"
                    continue
                if is_db and request["activate"]:
                    try:
                        pg18_command(home, cli, env, project, definition, database, contents, rows)
                    except ValueError as error:
                        blockers.append(str(error))
                        report["state"] = "review"
                continue
            if (not is_db or not definition or len(rows) > 1
                    or any(row[0] not in {"created", "exited"} for row in rows)):
                blockers.append(f"Verify {owner} service {project}/{service} before continuing.")
                report["state"] = "incomplete"
                continue
            report["state"] = "activation-required"
            if not request["activate"]:
                blockers.append(f"Verify restored data and authority before activating {project} with --activate-pg18 {host}.")
                continue
            try:
                command = pg18_command(home, cli, env, project, definition, database, contents, rows)
            except ValueError as error:
                blockers.append(str(error))
                continue
            report["state"] = "start"
            pending.append((project, command, contents, path))
    owners = {db[0]: project for project, db in request["databases"].items()}
    for (project, service), rows in running.items():
        if (service in owners and project != owners[service]
                and any(row[0] not in {"exited", "created"} for row in rows)):
            blockers.append(f"Another {service} project is active. Verify isolation before proceeding.")
    if blockers or not request["apply"]:
        return {**result, "status": "blocked" if blockers else "preview"}
    for project, command, contents, path in pending:
        if running != layout_containers(cli[0], env):
            raise ValueError("The container inventory changed. Repeat the preflight.")
        if layout_manifest(path, request["definitions"][project]) != (contents, False):
            raise ValueError("The approved PostgreSQL 18 definition changed.")
        process = subprocess.run(command, capture_output=True, timeout=230, env=env, text=True, check=False)
        if process.returncode:
            blockers.append(f"Compose could not start the approved PostgreSQL 18 service in {project}.")
            return {**result, "status": "blocked"}
        key = (project, request["databases"][project][0])
        updated = layout_containers(cli[0], env)
        rows = updated.get(key, [])
        if (len(rows) != 1 or rows[0][0] != "running" or rows[0][2]
                or not matches_pg18_image(rows[0][1], request["databases"][project][1])
                or any(updated.get(k) != running.get(k) for k in updated.keys() | running.keys() if k != key)):
            blockers.append(f"Check the running services after starting {project}.")
            return {**result, "status": "blocked"}
        result["projects"][project]["state"] = "started"
        running = updated
    return {**result, "status": "ready"}


def deploy(request):
    if request.get("operation") == "platform-sync":
        return reconcile_layout(request, Path.home().resolve())
    name, stack = request["name"], request["stack"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) or stack not in {"openbao", "authentik", "komodo", "pangolin", "baseline"}:
        raise ValueError("Invalid platform stack or host name.")
    home = Path.home()
    if request.get("topology"):
        return deploy_topology(request, home)
    if stack == "komodo" and request.get("probe"):
        environment = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
                       if key in os.environ}
        cli = compose_cli(home, environment)
        status = komodo_backend(home, cli, environment)
        return status
    workspace = home / ".docker/compose"
    target = workspace / f"compose.{stack}.yml"
    if stack == "authentik" and target.is_file() and "authentik-writer" in target.read_text():
        return {"device": name, "stack": stack, "blockers": [
            "Use authentik-logical-primary to preserve the enrolled writer and snapshot worker."
        ]}
    openbao = home / ".config/docker/openbao"
    server = stack == "openbao"
    baseline = stack == "baseline"
    if baseline:
        environment = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
                       if key in os.environ}
        cli = compose_cli(home, environment)
        if request.get("periphery"):
            return retire_periphery(request, home, cli[0], environment)
        agents, imports, conflicts, local = baseline_state(cli, environment, target)
        if request.get("read"):
            contents = ""
            if private_file(target):
                if target.stat().st_size > 262144:
                    raise ValueError("The baseline Compose manifest exceeds 256 KiB.")
                contents = target.read_text()
            return {"agents": agents, "compose": contents, "conflicts": sorted(conflicts)}
        if "remove" in request:
            requested = set(request["remove"])
            services = sorted(requested & local.keys())
            if request["apply"]:
                previous = target.read_text() if private_file(target) else ""
                if hashlib.sha256(previous.encode()).hexdigest() != request["previous_digest"]:
                    raise ValueError("The baseline changed during preparation. Retry the operation.")
                settings = home / ".config/onboardrr/platform/baseline.env"
                old_settings = settings.read_text() if private_file(settings) else None
                for service in services:
                    subprocess.run([cli[0], "rm", "--force", local[service]["id"]], env=environment,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
                if ((target.read_text() if private_file(target) else "") != previous
                        or (settings.read_text() if private_file(settings) else None) != old_settings):
                    raise ValueError("The baseline files changed during removal. Retry the operation.")
                if previous:
                    atomic_file(target, request["compose"])
                if old_settings is not None:
                    # A missing manifest cannot prove a partial retirement removed the last service.
                    if not request["compose"] and (previous or BASELINE_SERVICES <= requested):
                        atomic_file(settings, None)
                    else:
                        unused = ({"NEWT_ID", "NEWT_SECRET", "PANGOLIN_ENDPOINT"} if "newt" in requested else set())
                        if "beszel-agent" in requested:
                            unused |= {"BESZEL_AGENT_KEY", "BESZEL_AGENT_PORT"}
                        if "glances-agent" in requested:
                            unused.add("GLANCES_PORT")
                        if "node-exporter" in requested:
                            unused.add("NODE_EXPORTER_PORT")
                        retained = "".join(line for line in old_settings.splitlines(keepends=True)
                                           if line.partition("=")[0] not in unused)
                        if retained != old_settings:
                            atomic_file(settings, retained)
            return {"device": name, "services": services, "status": "removed" if request["apply"] else "preview"}
        sync_ip = request.get("sync_ip")
        if sync_ip:
            if not private_file(target) or not local:
                return {}
            if not IPv4Address(sync_ip).is_private:
                raise ValueError("The baseline requires a private IPv4 address.")
            request["compose"] = target.read_text()
            request["previous_digest"] = hashlib.sha256(request["compose"].encode()).hexdigest()
            request["baseline_selected"] = sorted(name for name, row in local.items() if row["running"])
            if not request["baseline_selected"]:
                return {}
            request["baseline_values"] = {"HOST_IP": sync_ip}
            request["required"] = []
            request["apply"] = True
        selected = request["baseline_selected"]
        if not selected or not set(selected) <= BASELINE_SERVICES:
            raise ValueError("Select valid baseline services.")
        if collisions := sorted(set(selected) & conflicts.keys()):
            return {"device": name, "status": "blocked", "blockers": [
                "Retire the previous deployment of these services before applying baseline: " + ", ".join(collisions) + ".",
            ]}
    if server and request.get("read"):
        if not private_file(target):
            return {"compose": ""}
        if target.stat().st_size > 262144:
            raise ValueError("The current OpenBao manifest exceeds 256 KiB.")
        return {"compose": target.read_bytes().decode()}
    status = {"device": name, "stack": stack, "compose": str(target), "mode": "check"}
    if "kuma_tcp" in request:
        status["kuma_docker_mode"] = "tcp"
    if server:
        bootstrap = openbao / "bootstrap"
        sources = [bootstrap / f"{service}.env" for service in ("openbao", "openbao-postgres")]
        missing = [str(path.relative_to(home)) for path in sources
                   if not private_file(path) or not path.stat().st_size]
        config = openbao / "config"
        if not any(path.is_file() and not path.is_symlink() for path in config.glob("*.hcl")):
            missing.append(str(config.relative_to(home)) + "/*.hcl")
        if missing:
            return {**status, "blockers": ["Restore the local OpenBao bootstrap files: " + ", ".join(missing) + "."]}
    cache = openbao / "compose/cache"
    previous_cache = home / ".config/docker/compose-openbao/cache"
    environments = []
    for project in (() if server else dict.fromkeys(("config", name, *(("komodo",) if baseline else ()), stack))):
        for directory in (cache, previous_cache):
            if private_file(path := directory / f"{project}.env"):
                environments.append(path)
                break
    environment = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
                   if key in os.environ}
    environment.update(HOME=str(home), USER=home.name, HOSTNAME=name, COMPOSE_REMOVE_ORPHANS="false")
    if "${ONBOARDRR_HOME}" in request["compose"]:
        environment["ONBOARDRR_HOME"] = str(home)
    kuma_tcp = request.get("kuma_tcp", {})
    environment.update(kuma_tcp)
    if baseline:
        settings = home / ".config/onboardrr/platform/baseline.env"
        settings_digest = hashlib.sha256((settings.read_text() if private_file(settings) else "").encode()).digest()
        if {"beszel-proxy", "docker-api"}.intersection(selected) and "${DOCKER_SOCKET_GID" in request["compose"]:
            request["baseline_values"]["DOCKER_SOCKET_GID"] = docker_socket_group()
        metadata = baseline_settings(settings, {"HOSTNAME": name, "DOCKER_HOSTNAME": name, **request["baseline_values"]},
                                     retain_legacy_home="ONBOARDRR_HOME" in environment)
        # Pass private values only to the target Docker process for preview and validation.
        environment.update({key: json.loads(value).replace("$$", "$")
                            for key, value in (row.split("=", 1) for row in metadata.splitlines())})
    agent_env = openbao / "compose.env"
    if server:
        if private_file(agent_env):
            environments.append(agent_env)
        else:
            environment.update(DOCKER_HOSTNAME=name, URL_BAO="http://openbao:8200")
    if stack == "komodo":
        candidates = (openbao / "komodo/rendered", home / ".docker/komodo-openbao/rendered")
        for rendered in candidates:
            if private_file(rendered / "core.config.toml"):
                environment["KOMODO_RENDERED_DIR"] = str(rendered)
                break

    cli = compose_cli(home, environment)
    if stack == "komodo" and request.get("backend"):
        current_backend = komodo_backend(home, cli, environment)
        if current_backend.get("blockers"):
            return {**status, **current_backend}
        if (current_backend["backend"] != request["backend"] or
                current_backend.get("ferretdb_bind", False) != request.get("ferretdb_bind", False)):
            raise ValueError("The Komodo database changed during preparation. Retry the operation.")
        status["database"] = current_backend["backend"]
    project = "secrets" if server else stack
    command = [*cli, "--project-name", project, "--project-directory", str(workspace if workspace.is_dir() else home)]
    for path in environments or [Path(os.devnull)]:
        command.extend(["--env-file", str(path)])
    # Config can render secrets. Keep its stdout and stderr on the target.
    check_command = [*command, "--file", "-", "config", "--environment"]
    rendered = subprocess.run(check_command, input=request["compose"], env=environment, text=True,
                              capture_output=True, timeout=25, check=False)
    if rendered.returncode:
        # Older Compose versions still support validation with --quiet.
        effective = fallback_environment(environments, environment)
    else:
        effective = dict(line.split("=", 1) for line in rendered.stdout.splitlines() if "=" in line)
    missing = [key for key in request["required"] if not effective.get(key)]
    if missing:
        status["blockers"] = ["The OpenBao Compose environment needs: " + ", ".join(missing) + "."]
    if stack == "komodo" and (core_network := effective.get("KOMODO_CORE_NETWORK")):
        if not protected_komodo_network(cli[0], core_network, environment):
            status.setdefault("blockers", []).append(
                "Prepare the dedicated komodo-ha bridge before selecting a protected Komodo network."
            )
        fence = Path("/run/onboardrr-komodo")
        if effective.get("KOMODO_FENCE_RUNTIME_DIR") != str(fence) or not (fence / "fence-ready").is_file():
            status.setdefault("blockers", []).append(
                "Start the host fence and set KOMODO_FENCE_RUNTIME_DIR to /run/onboardrr-komodo."
            )
    if stack == "pangolin" and not (home / ".config/docker/pangolin/config/config.yml").is_file():
        status.setdefault("blockers", []).append("Restore the Pangolin configuration at ~/.config/docker/pangolin/config/config.yml.")
    if status.get("blockers"):
        return status

    validated = subprocess.run([*command, "--file", "-", "config", "--quiet"], input=request["compose"],
                               text=True, env=environment, capture_output=True, timeout=30, check=False)
    if validated.returncode:
        raise ValueError(f"Docker Compose could not validate {stack}. Check its environment and external network.")
    if not request["apply"]:
        return status
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    if baseline:
        settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        baseline_command = [*cli, "--project-name", "baseline"]
        for path in (*environments, settings):
            baseline_command.extend(("--env-file", str(path)))
        minimal = {key: value for key, value in environment.items()
                   if key not in {"HOSTNAME", "DOCKER_HOSTNAME", *request["baseline_values"]}}
        network = subprocess.check_output([cli[0], "network", "ls", "--format", "{{.Name}}"], env=minimal,
                                          text=True, timeout=20)
        if name not in network.splitlines():
            subprocess.run([cli[0], "network", "create", "--driver", "bridge", name], env=minimal,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30)
        baseline_transaction(target, settings, request["compose"], metadata, request["previous_digest"], selected,
                             imports, local, baseline_command, cli, minimal, workspace, request.get("source_changes", {}),
                             settings_digest=settings_digest)
        if sync_ip:
            return {"baseline_ip_sync": {"address": sync_ip, "services": selected}}
        return {**status, "mode": "apply", "status": "running", "services": selected}
    command[command.index("--project-directory") + 1] = str(workspace)
    receipt = home / ".config/onboardrr/platform" / f"{stack}.owner"
    if not os.path.lexists(target) and os.path.lexists(receipt):
        raise ValueError(f"Review the orphaned {stack} ownership record before installation.")
    if server:
        created = stage_manifest(target, request["compose"], stack, name, request["previous_digest"])
        if not environments:
            metadata = {"DOCKER_HOSTNAME": name, "HOSTNAME": name, "URL_BAO": "http://openbao:8200", **kuma_tcp}
            write_file(agent_env, "".join(f"{key}={value}\n" for key, value in sorted(metadata.items())))
            command.extend(["--env-file", str(agent_env)])
    else:
        # A refused Core upgrade must leave the standalone agent manifest intact.
        if stack == "komodo":
            watcher = openbao / "komodo/watch-core.sh"
            if os.path.lexists(watcher):
                check_watcher(watcher)
        settings = home / ".config/onboardrr/platform" / f"{stack}.env"
        values = {key: environment[key] for key in ("HOSTNAME", "KOMODO_RENDERED_DIR", "USER")
                  if key in environment}
        values.update(kuma_tcp)
        text = "".join(f"{key}={json.dumps(value)}\n" for key, value in sorted(values.items()))
        previous = None
        if private_file(settings):
            previous = settings.read_text()
            generated_keys = {"HOST_IP", "DOCKER_API_PORT", "KOMODO_RENDERED_DIR"}
            previous_settings = sorted(line for line in previous.splitlines()
                                       if line.partition("=")[0] not in generated_keys
                                       and not line.startswith("ONBOARDRR_"))
            expected_settings = [line for line in text.splitlines() if line.partition("=")[0] not in generated_keys]
            if previous_settings != expected_settings:
                raise ValueError(f"Review the existing {stack} local Compose environment before deployment.")
        created = stage_manifest(target, request["compose"], stack, name)
        settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if previous is None:
            write_file(settings, text)
        elif previous != text:
            atomic_file(settings, text)
        command.extend(["--env-file", str(settings)])
    if created and (server or previous is None):
        # A matching hand-written file or a shared preexisting project is not proof of ownership.
        receipt.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        digest = hashlib.sha256(request["compose"].encode()).hexdigest()
        write_file(receipt, json.dumps({"host": name, "stack": stack, "sha256": digest}))
    if stack == "komodo":
        watcher.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not os.path.lexists(watcher):
            write_file(watcher, request["watcher"])
        check_watcher(watcher)
    network = subprocess.run([cli[0], "network", "ls", "--format", "{{.Name}}"], env=environment,
                             capture_output=True, text=True, check=True, timeout=20)
    if name not in network.stdout.splitlines():
        subprocess.run([cli[0], "network", "create", "--driver", "bridge", name], env=environment,
                       capture_output=True, check=True, timeout=30)
    options = (["--pull", "missing", "openbao-postgres", "openbao"] if server
               else ["--wait", "--wait-timeout", "180"])
    applied = subprocess.run([*command, "--file", str(target), "up", "--detach", *options],
                             env=environment, capture_output=True, text=True, timeout=760, check=False)
    if applied.returncode:
        raise ValueError(f"Docker Compose saved {target.name} but could not start all {stack} services.")
    if server:
        state = openbao_status(cli, environment)
        if not state["initialized"]:
            state["next_action"] = "Initialize OpenBao and configure agent access before deploying its consumers."
        elif state["sealed"]:
            state["next_action"] = "Unseal OpenBao before deploying its consumers."
        return {**status, **state, "mode": "apply", "status": "running"}
    return {**status, "mode": "apply", "status": "running"}


if __name__ == "__main__":
    try:
        print(json.dumps(deploy(json.load(sys.stdin))))
    except ValueError as error:
        print(json.dumps({"error": str(error) if type(error) is ValueError else "Invalid platform Compose configuration."}))
    except (OSError, subprocess.SubprocessError, KeyError, TypeError):
        print(json.dumps({"error": "The platform Compose operation failed on the host."}))
