"""Report Docker and mount readiness without reading configuration contents."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path


def output(*args):
    env = None
    if args[0] == "docker":
        env = os.environ.copy()
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    try:
        return subprocess.check_output(args, env=env, stderr=subprocess.DEVNULL, timeout=5, text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def shared_beszel_socket():
    """Zero's Docker filter provides a dedicated read-only socket to the agent."""
    fmt = ('{{.Name}} {{index .Config.Labels "com.docker.compose.project"}} '
           '{{range .Mounts}}{{if eq .Name "zero-docker-beszel-api"}}{{.Destination}} {{.RW}}{{end}}{{end}}')
    return output("docker", "inspect", "--format", fmt, "docker-api", "beszel-agent").splitlines() == [
        "/docker-api baseline /run/docker-monitor/beszel true",
        "/beszel-agent baseline /run/docker-monitor false",
    ]


def periphery_mounts(device):
    # Filter inside Docker so the rest of the environment stays private.
    details = output(
        "docker", "inspect", "--format",
        '{{json .Mounts}}{{range .Config.Env}}{{if eq (index (split . "=") 0) "PERIPHERY_ROOT_DIRECTORY"}}'
        '{{println}}{{json .}}{{end}}{{end}}', "komodo-agent",
    )
    mounts, _, setting = details.partition("\n")
    root = json.loads(setting).partition("=")[2] if setting else f"/share/docker/komodo/data/{device}"
    return json.loads(mounts or "[]"), root


request = json.load(sys.stdin)
if request.get("mount_check_only"):
    result = {}
    compose_mount = str(Path.home() / ".docker" / "compose") if request.get("include_compose") else None
    mounts = [*request["mounts"], compose_mount] if compose_mount else request["mounts"]
    for path in dict.fromkeys(mounts):
        command = ["findmnt", "--noheadings", "--mountpoint", path]
        active = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False)
        persistent = subprocess.run(
            [*command, "--fstab"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False,
        )
        result[path] = all(item.returncode == 1 and not item.stderr for item in (active, persistent))
    report = {"detached": result}
    if compose_mount:
        report["compose_mount"] = compose_mount
    json.dump(report, sys.stdout)
    sys.exit()

mounts = {path: output("findmnt", "-n", "-o", "FSTYPE", "--mountpoint", path) for path in request["mounts"]}
docker = output("docker", "version", "--format", "{{.Server.Version}}")
compose = output("docker", "compose", "version", "--short")
projects = {}
baseline = {}
for name in request["projects"]:
    containers = output("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + name).split()
    states = output(
        "docker", "inspect", "--format",
        '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Status}} '
        '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}', *containers,
    ).splitlines() if containers else []
    healthy = {}
    if len(states) == len(containers):
        for state in states:
            service, _, status = state.partition(" ")
            healthy[service] = healthy.get(service, True) and status in {"running healthy", "running none"}
    projects[name] = bool(healthy) and all(healthy.values())
    if name == "baseline":
        baseline = healthy
version = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+[-+0-9a-zA-Z.]*")
local_storage = {}
device, nas_device = request.get("device"), request.get("nas_device")
if device or nas_device:
    attached, root = periphery_mounts(device or nas_device)
if device:
    name = device + "_periphery_data"
    volume = output("docker", "volume", "inspect", "--format", "{{.Driver}} {{json .Options}}", name)
    destination = Path(root)
    data = [mount for mount in attached if mount.get("Destination") == root]
    local_storage["periphery_local"] = (
        destination.anchor == "/" and ".." not in destination.parts
        and str(destination) not in {"/", "/config", "/etc", "/proc", "/var/run"}
        and volume in {"local null", "local {}"} and len(data) == 1
        and data[0].get("Type") == "volume" and data[0].get("Name") == name and data[0].get("RW") is True
    )
nas_storage = {}
if nas_device:
    expected = f"/share/docker/komodo/data/{nas_device}"
    local = request.get("local_storage") is True
    workspace = Path.home() / ".docker/compose"
    nas_storage["nas_storage"] = any(
        item.get("Destination") == expected and item.get("RW") is True and (
            (item.get("Type") == "bind" and item.get("Source")
             and Path(item["Source"]).resolve() == Path(expected).resolve()) if local else
            (item.get("Type") == "volume" and item.get("Name") == "komodo_onboardrr-periphery-data")
        ) for item in attached
    )
    if local:
        nas_storage["nas_shares"] = workspace.is_symlink() and workspace.resolve() == Path("/share/compose").resolve()
    else:
        filesystems = {}
        for line in Path("/proc/self/mounts").read_text().splitlines():
            _, target, kind, *_ = line.split()
            target = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), target)
            filesystems[target] = kind
        nas_storage["nas_shares"] = (filesystems.get(str(workspace.resolve())) in {"cifs", "smb3"}
                                     and filesystems.get(str(Path(expected).resolve())) in {"nfs", "nfs4"})
json.dump({
    "mounts": {path: fstype if fstype in {"cifs", "smb3", "nfs", "nfs4"} else None
               for path, fstype in mounts.items()},
    "docker": docker if version.fullmatch(docker) else None,
    "compose": compose if version.fullmatch(compose) else None,
    "projects": projects,
    **({"baseline": baseline} if "baseline" in projects else {}),
    **({"beszel_shared_socket": shared_beszel_socket()}
       if device == "zero" and baseline.get("docker-api") and baseline.get("beszel-agent")
       and "beszel-proxy" not in baseline else {}),
    **nas_storage,
    **local_storage,
}, sys.stdout)
