"""Retire only the recorded Zerobyte collector files for one device."""

import json
import os
import re
import stat
import subprocess
import sys
import uuid
from pathlib import Path


def private(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or path.resolve() != path or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError("Review the ownership and permissions of the Zerobyte retirement paths.")
    return True


def docker(*args):
    env = os.environ.copy()
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    try:
        return subprocess.check_output(["docker", *args], env=env, text=True, stderr=subprocess.DEVNULL, timeout=45).strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Docker {args[0]} failed during Zerobyte retirement.") from None


def collector(name, label):
    identifier = docker("ps", "-aq", "--filter", f"name=^/{name}$")
    if identifier:
        container, = json.loads(docker("inspect", "--type", "container", identifier))
        digest = (container["Config"]["Labels"] or {}).get(label, "")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError(f"The collector {name} is managed outside Onboardrr.")
    return identifier


def archived_files(path):
    return [file for file in path.glob("critical*.tar")
            if re.fullmatch(r"critical(?:-[a-f0-9]{32})?\.tar", file.name)]


def retire(request, home):
    device, role = request["device"], request["role"]
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", device) or role not in {"source", "hub"}
            or type(request.get("apply")) is not bool or type(request.get("purge")) is not bool):
        raise ValueError("Invalid Zerobyte retirement target.")
    keys = home / ".config/onboardrr/zerobyte-pull" / device
    key = keys / "id"
    public = None
    if role == "hub" and private(keys, directory=True) and private(key):
        public = subprocess.check_output(["ssh-keygen", "-y", "-f", str(key)], text=True, timeout=10).strip()
        public = " ".join(public.split()[:2])
        if not re.fullmatch(r"ssh-ed25519 [a-zA-Z0-9+/=]+", public):
            raise ValueError("Review the Zerobyte collector's public key.")
    current = home / ".config/docker/zerobyte-sources" / device
    retained = home / ".config/onboardrr/zerobyte-retired" / device
    paths = (current, retained)
    for path in paths:
        if private(path, directory=True):
            for archive in archived_files(path):
                private(archive)
    if role == "hub":
        name, label = f"zerobyte-pull-{device}", "io.onboardrr.zerobyte-pull"
    else:
        name, label = "zerobyte-critical-export", "io.onboardrr.zerobyte-export"
    identifier = collector(name, label)
    result = {"collector": bool(identifier), "public_key": public,
              "archives": sum(len(archived_files(path)) for path in paths), "path": str(current)}
    if not request["apply"]:
        return result
    if identifier:
        docker("rm", "-f", identifier)
    for path in (path for path in paths if private(path, directory=True)):
        for temporary in path.glob(".critical.tar.*"):
            if re.fullmatch(r"\.critical\.tar\.[A-Za-z0-9]{8}", temporary.name) and private(temporary):
                temporary.unlink()
    if request["purge"]:
        for path in paths:
            for archive in archived_files(path):
                if private(archive):
                    archive.unlink()
    elif private(current / "critical.tar"):
        retained.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        retained.mkdir(mode=0o700, exist_ok=True)
        if not private(retained.parent, directory=True) or not private(retained, directory=True):
            raise ValueError("The Zerobyte retention directory disappeared. Retry retirement.")
        saved = retained / "critical.tar"
        if private(saved):
            saved = retained / f"critical-{uuid.uuid4().hex}.tar"
        os.rename(current / "critical.tar", saved)
    if public:
        for name in ("id", "id.pub", "known_hosts", "passwd"):
            candidate = keys / name
            if candidate.is_file() and not candidate.is_symlink():
                candidate.unlink()
    removable = [*paths] if request["purge"] else []
    if role == "hub":
        removable.append(keys)
    for directory in removable:
        if private(directory, directory=True) and not any(directory.iterdir()):
            directory.rmdir()
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(retire(json.load(sys.stdin), Path.home().resolve())))
    except (KeyError, OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else "Could not retire the Zerobyte collector or archive."}))
