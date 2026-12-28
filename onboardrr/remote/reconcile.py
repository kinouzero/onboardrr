"""Check prerequisite state on a Linux host without changing it."""

import grp
import json
import os
import pwd
import re
import subprocess
import sys
from base64 import b64encode
from copy import deepcopy
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile


def docker_environment():
    environment = os.environ.copy()
    for key in ("DOCKER_CONTEXT", "COMPOSE_PROJECT_NAME", "COMPOSE_FILE"):
        environment.pop(key, None)
    environment["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    environment["COMPOSE_REMOVE_ORPHANS"] = "false"
    return environment


def output(*args):
    env = docker_environment() if args[0] == "docker" else None
    return subprocess.check_output(args, env=env, stderr=subprocess.DEVNULL, timeout=8, text=True).strip()


def mount_matches(path, source, fstype, extra=()):
    result = json.loads(output(
        "findmnt", "--json", "--mountpoint", str(path), "--output", "SOURCE,FSTYPE", *extra,
    ))
    filesystems = result.get("filesystems") if isinstance(result, dict) else None
    return (bool(source) and isinstance(filesystems, list) and len(filesystems) == 1 and isinstance(filesystems[0], dict)
            and (filesystems[0].get("source"), filesystems[0].get("fstype")) == (source, fstype))


def write_once(path, content):
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(content)
        temporary.flush()
        os.link(temporary.name, path)


def operator_directory(path):
    if path.is_symlink():
        return False
    if not path.exists():
        return True
    stat = path.stat()
    if not path.is_dir() or stat.st_uid != os.getuid() or stat.st_mode & 0o002:
        return False
    if not stat.st_mode & 0o020:
        return True
    operator = pwd.getpwuid(stat.st_uid)
    if stat.st_gid != operator.pw_gid:
        return False
    members = set(grp.getgrgid(stat.st_gid).gr_mem)
    members.update(account.pw_name for account in pwd.getpwall() if account.pw_gid == stat.st_gid)
    return members == {operator.pw_name}


def nas_storage(request, *, create=False, share=Path("/share/docker")):
    name = request["device"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise ValueError("Invalid NAS device name.")
    if not share.is_dir():
        raise ValueError("Create the local docker share on this NAS before deploying Periphery.")
    data = share
    for part in ("komodo", "data", name):
        data /= part
        if data.is_symlink() or (data.exists() and not data.is_dir()):
            raise ValueError("The local Periphery data path is not a real directory.")
        if create:
            data.mkdir(mode=0o770, exist_ok=True)
    return data


def check_nas_mounts(request, data):
    compose = Path.home() / ".docker/compose"
    if request["local_storage"]:
        if compose.is_symlink() and compose.resolve() != Path("/share/compose").resolve():
            raise ValueError("The primary NAS Compose workspace points outside its local share.")
        return
    mounted = {}
    for line in Path("/proc/self/mounts").read_text().splitlines():
        source, target, kind, *_ = line.split()
        target = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), target)
        mounted[target] = (source, kind)
    source, kind = mounted.get(str(data.resolve()), (None, None))
    if kind not in {"nfs", "nfs4"} or source != request.get("nfs_source"):
        raise ValueError(f"Mount the primary NAS share at {data} before starting Periphery.")


def resolve_data_target(service, data):
    changed = False
    for mount in service.get("volumes", []):
        if (isinstance(mount, dict) and mount.get("type") == "volume"
                and mount.get("target") == "${KOMODO_PERIPHERY_ROOT_DIRECTORY}"):
            mount["target"] = str(data)
            changed = True
    return changed


def recover_outbound(request):
    action = request["action"]
    if action not in {"inspect", "stage", "start"}:
        raise ValueError("Unsupported outbound recovery action.")
    home = Path.home()
    name = request["device"]
    compose_mount = home / ".docker" / "compose"
    data = Path("/share/docker/komodo/data") / name
    nas = request.get("nas") is True
    data_mount = f"{data}:{data}"
    volumes = {}
    local_mode = request.get("local_mode", False)
    if not local_mode and nas:
        data = nas_storage(request)
        check_nas_mounts(request, data)
        if request["local_storage"]:
            data_mount = {"type": "bind", "source": str(data), "target": str(data), "bind": {"create_host_path": False}}
        else:
            host, _, export = request["nfs_source"].partition(":/")
            data_mount = {"type": "volume", "source": "onboardrr-periphery-data", "target": str(data),
                          "volume": {"nocopy": True}}
            volumes = {"onboardrr-periphery-data": {"driver": "local", "driver_opts": {
                "type": "nfs", "o": f"addr={host},nfsvers=4,rw", "device": f":/{export}",
            }}}
    elif not local_mode and not all(
        mount_matches(data, request["nfs_source"], "nfs4", extra) for extra in ((), ("--fstab",))
    ):
        raise ValueError("The expected Periphery NFS mount must be active and persistent.")
    output("docker", "version", "--format", "{{.Server.Version}}")
    output("docker", "compose", "version", "--short")

    root = home / ".config" / "onboardrr" / "periphery"
    keys = root / "keys"
    project_directory = compose_mount
    compose = project_directory / "compose.komodo.yml"
    archived = project_directory / ".compose.komodo.yml.before-baseline"
    agent_source = compose if compose.exists() else archived
    containers = output("docker", "ps", "-aq", "--filter", "name=^/komodo-agent$").split()
    if len(containers) > 1:
        raise ValueError("Multiple containers match the Periphery service.")
    installed_local = False
    if local_mode and containers:
        attached = json.loads(output("docker", "inspect", "--format", "{{json .Mounts}}", containers[0]))
        data_mounts = [mount for mount in attached if mount.get("Destination") == str(data)]
        if (len(data_mounts) != 1 or data_mounts[0].get("Type") != "volume"
                or data_mounts[0].get("Name") != f"{name}_periphery_data"):
            raise ValueError("The Periphery data volume does not match the expected local deployment.")
        volume, = json.loads(output("docker", "volume", "inspect", f"{name}_periphery_data"))
        if volume.get("Driver") != "local" or volume.get("Options"):
            raise ValueError("The Periphery data volume must use local Docker storage.")
        installed_local = True
        key_mounts = [mount for mount in attached if mount.get("Destination") == "/config/keys"]
        allowed_keys = {str(keys), str(home / ".config/docker/komodo-periphery-keys")}
        if (len(key_mounts) != 1 or key_mounts[0].get("Type") != "bind"
                or key_mounts[0].get("Source") not in allowed_keys):
            raise ValueError("The Periphery key mount does not match the expected local deployment.")
        keys = Path(key_mounts[0]["Source"])
    private_key = keys / "periphery.key"
    key_directories = (home / ".config", root.parent, root, keys) if keys.parent == root else (
        home / ".config", keys.parent, keys
    )
    if not all(operator_directory(path) for path in key_directories):
        raise ValueError("The local Periphery directory is unsafe.")
    linked_primary = (nas and request["local_storage"] and project_directory.is_symlink()
                      and project_directory.resolve() == Path("/share/compose").resolve())
    if project_directory.parent.is_symlink() or not (linked_primary or operator_directory(project_directory)):
        raise ValueError("The local Periphery Compose directory is unsafe.")
    for path in (private_key, compose, archived):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.getuid()
                                                   or path.stat().st_mode & 0o077)):
            raise ValueError("The local Periphery files must be private and owned by the operator.")

    configuration = deepcopy(request["compose"])
    service = configuration["services"]["komodo-agent"]
    image = service["image"]
    agent_environment = service["environment"]
    agent_environment["PERIPHERY_ROOT_DIRECTORY"] = str(data)
    service["volumes"] = [
        data_mount if mount == "${PERIPHERY_DATA_MOUNT}" else
        mount.replace("${PERIPHERY_KEYS_DIR}", str(keys)) if isinstance(mount, str) else mount
        for mount in service["volumes"]
    ]
    resolve_data_target(service, data)
    labels = service["labels"]
    if address := request.get("docker_host_ip"):
        labels["kuma.__docker"] = ", ".join(json.dumps(item) for item in (name, str(IPv4Address(address))))
    else:
        labels.pop("kuma.__docker", None)
    if volumes:
        configuration["volumes"] = volumes
    current_labels = None
    if agent_source.exists() and not installed_local:
        existing = json.loads(agent_source.read_text()) if agent_source.stat().st_size <= 1048576 else {}
        existing_service = existing.get("services", {}).get("komodo-agent", {})
        repair_target = resolve_data_target(existing_service, data)
        expected_labels = configuration["services"]["komodo-agent"]["labels"]
        current_labels = existing_service.get("labels", {})
        if existing_service.get("restart") == "unless-stopped" and service.get("restart") == "always":
            service["restart"] = "unless-stopped"
        existing_service["labels"] = expected_labels
        if "dns" in existing_service:
            dns = existing_service["dns"]
            if not isinstance(dns, list) or not dns or not all(isinstance(address, str) and ip_address(address) for address in dns):
                raise ValueError("The existing Periphery Compose DNS settings are invalid.")
            configuration["services"]["komodo-agent"]["dns"] = dns
        if existing != configuration or not isinstance(current_labels, dict):
            raise ValueError("The existing local Periphery Compose configuration differs from the expected setup.")
        if repair_target and action == "start":
            raise ValueError("Run the Periphery stage again to resolve its storage target before startup.")

    running = False
    if containers:
        labels = json.loads(output("docker", "inspect", "--format", "{{json .Config.Labels}}", *containers))
        recorded_path = labels.get("com.docker.compose.project.config_files")
        project = labels.get("com.docker.compose.project")
        baseline = compose.with_name("compose.baseline.yml")
        managed_source = ((project == "komodo" and recorded_path == str(compose))
                          or (project == "baseline" and recorded_path == str(baseline) and baseline.is_file()))
        if ((not agent_source.is_file() and not installed_local) or not private_key.is_file() or not managed_source
                or labels.get("com.docker.compose.service") != "komodo-agent"
                or output("docker", "inspect", "--format", "{{.Config.Image}}", containers[0]) != image
                or json.loads(output("docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", containers[0]))):
            raise ValueError("An existing container does not match the expected outbound Periphery deployment.")
        actual = json.loads(output("docker", "inspect", "--format", "{{json .Config.Env}}", containers[0]))
        if any(f"{key}={value}" not in actual for key, value in agent_environment.items()):
            raise ValueError("The existing Periphery container uses different outbound settings.")
        running = output("docker", "inspect", "--format", "{{.State.Running}}", containers[0]) == "true"

    networks = output("docker", "network", "ls", "--no-trunc",
                      "--filter", f"name=^{name}$", "--format", "{{.ID}}").split()
    if len(networks) > 1:
        raise ValueError("Several Docker networks have the device name.")
    network_id = networks[0] if networks else None
    if network_id and output("docker", "network", "inspect", "--format", "{{.Driver}} {{.Scope}}",
                             network_id) != "bridge local":
        raise ValueError("The device Docker network is not a local bridge.")
    if action == "stage":
        if nas and request["local_storage"] and not local_mode:
            nas_storage(request, create=True)
        keys.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not private_key.exists():
            generated = subprocess.check_output(["openssl", "genpkey", "-algorithm", "X25519"], timeout=8)
            write_once(private_key, generated)
        if not compose.exists() and not installed_local and not (containers and project == "baseline"):
            project_directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            write_once(compose, json.dumps(configuration, indent=2).encode() + b"\n")
        elif compose.exists() and current_labels is not None and (
            repair_target or current_labels.get("kuma.__docker") != expected_labels.get("kuma.__docker")
        ):
            if "kuma.__docker" in expected_labels:
                current_labels["kuma.__docker"] = expected_labels["kuma.__docker"]
            existing_service["labels"] = current_labels
            with NamedTemporaryFile(dir=project_directory, delete=False) as temporary:
                pending = Path(temporary.name)
                try:
                    temporary.write(json.dumps(existing, indent=2).encode() + b"\n")
                    temporary.flush()
                    pending.replace(compose)
                finally:
                    pending.unlink(missing_ok=True)
        if network_id is None:
            network_id = output("docker", "network", "create", "--driver", "bridge",
                                "--label", f'onboardrr.device-id={request["device_id"]}', name)
    public_key = None
    if private_key.exists():
        der = subprocess.check_output(["openssl", "pkey", "-in", str(private_key), "-pubout", "-outform", "DER"], timeout=8)
        public_key = b64encode(der).decode()
    if action == "start" and not running:
        if nas and not local_mode and not data.is_dir():
            raise ValueError("The local Periphery data directory has not been prepared.")
        if public_key != request["agent_public_key"] or not network_id or (not agent_source.is_file() and not installed_local):
            raise ValueError("The staged outbound deployment changed before startup.")
        command = (["docker", "start", containers[0]] if containers and (installed_local or project == "baseline")
                   else ["docker", "compose", "-f", str(compose), "up", "-d"])
        subprocess.run(command, env=docker_environment(), timeout=480,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        running = output("docker", "inspect", "--format", "{{.State.Running}}", "komodo-agent") == "true"
    owned_network = None
    if network_id and re.fullmatch(r"[0-9a-f]{64}", network_id):
        label = output("docker", "network", "inspect", "--format",
                       '{{index .Labels "onboardrr.device-id"}}', network_id)
        if label == request.get("device_id"):
            owned_network = network_id
    return {"public_key": public_key, "running": running, "compose_mount": str(compose_mount),
            "owned_network": owned_network}


def inspect(request):
    name = request["device"]
    compose_mount = Path.home() / ".docker" / "compose"
    compose = compose_mount / "compose.komodo.yml"
    if request["periphery"]:
        if request.get("nas") is True and not request.get("local_mode"):
            check_nas_mounts(request, nas_storage(request))
        # A conflicting container without Compose labels is not an absent agent.
        columns = ["{{.ID}}", '{{.Label "com.docker.compose.service"}}', '{{.Label "com.docker.compose.project"}}',
                   '{{.Label "com.docker.compose.project.config_files"}}']
        rows = output("docker", "ps", "--filter", "name=^/komodo-agent$", "--format", "\t".join(columns)).splitlines()
        if not rows and request.get("local_mode"):
            return {"ready": False, "periphery_absent": True}
        if len(rows) != 1 or len(fields := rows[0].split("\t")) != 4 or fields[1] != "komodo-agent":
            return {"ready": False}
        _, _, project, files = fields
        source = {"baseline": compose.with_name("compose.baseline.yml"), "komodo": compose}.get(project)
        return {"ready": bool(source and str(source) in files.split(","))}
    if request.get("local_mode"):
        ready = bool(output("docker", "version", "--format", "{{.Server.Version}}")
                     and output("docker", "compose", "version", "--short"))
        return {"ready": ready}
    if request.get("nas") is True:
        check_nas_mounts(request, nas_storage(request))
        ready = bool(output("docker", "version", "--format", "{{.Server.Version}}")
                     and output("docker", "compose", "version", "--short"))
        return {"ready": ready}
    data_mount = Path("/share/docker/komodo/data") / name
    ready = all(
        mount_matches(data_mount, request["nfs_source"], "nfs4", extra) for extra in ((), ("--fstab",))
    )
    if request.get("mounts_only"):
        return {"ready": ready, "compose_mount": str(compose_mount)}
    if not (ready and output("docker", "version", "--format", "{{.Server.Version}}")
            and output("docker", "compose", "version", "--short")):
        return {"ready": False}
    network, = json.loads(output("docker", "network", "inspect", name))
    ready = (network["Name"], network["Driver"], network["Scope"]) == (name, "bridge", "local")
    owned = (request.get("device_id") and
             (network.get("Labels") or {}).get("onboardrr.device-id") == request["device_id"])
    return {"ready": ready, "compose_mount": str(compose_mount), "owned_network": network["Id"] if owned else None}


if __name__ == "__main__":
    request = {}
    try:
        request = json.load(sys.stdin)
        result = recover_outbound(request) if "action" in request else inspect(request)
        print(json.dumps(result))
    except ValueError as error:
        if "action" in request or request.get("nas"):
            print(json.dumps({"error": str(error) if type(error) is ValueError else "Invalid host configuration."}))
        else:
            print('{"ready": false}')
    except (OSError, KeyError, subprocess.SubprocessError):
        print('{"ready": false}')
