"""Set up a private, host-key-pinned pull from a single archive exporter."""

import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

RUN = r"""
umask 077
fresh() {
    generated=$(tar -xOf "$1" .onboardrr/exported-at | head -c 12)
    case "$generated" in
        *[!0-9]*|0*) return 1 ;;
    esac
    [ "${#generated}" -eq 10 ] || return 1
    age=$(( $(date +%s) - generated ))
    [ "$age" -ge -300 ] && [ "$age" -le 7200 ]
}
pull() {
    pending=$(mktemp /archive/.critical.tar.XXXXXXXX)
    if (ulimit -f 2097152; timeout 285 ssh -F /dev/null -nT -i /keys/id \
        -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
        -o UserKnownHostsFile=/keys/known_hosts -o GlobalKnownHostsFile=/dev/null \
        -o ConnectTimeout=12 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 \
        -p "$1" "$2@$3" onboardrr-backup) >"$pending" &&
       [ -s "$pending" ] && tar -tf "$pending" >/dev/null && fresh "$pending"; then
        mv -f "$pending" /archive/critical.tar
        return
    fi
    rm -f "$pending"
    return 1
}
if [ "$ONCE" = 1 ]; then
    pull "$@"
    exit $?
fi
while true; do
    sleep 900
    pull "$@" || printf 'Could not refresh the remote critical archive\n' >&2
done
"""
LABEL = "io.onboardrr.zerobyte-pull"


def output(*args, timeout=30):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=timeout, text=True).strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Could not complete {args[0]} for the Zerobyte archive pull.") from None


def private_directory(path, *, create=True):
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    details = path.lstat()
    if (not stat.S_ISDIR(details.st_mode) or path.resolve() != path or details.st_uid != os.getuid()
            or details.st_mode & 0o077):
        raise ValueError("Use an operator-owned private Zerobyte directory without symlinks.")


def write_file(path, content):
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def private_key(directory, *, create=False):
    private_directory(directory.parent, create=create)
    private_directory(directory, create=create)
    key = directory / "id"
    if create and not os.path.lexists(key):
        output("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
    details = key.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077:
        raise ValueError("The archive pull key must be a private operator-owned file.")
    return key


def key_pair(directory):
    key = private_key(directory, create=True)
    return " ".join(output("ssh-keygen", "-y", "-f", str(key)).split()[:2])


def managed_collector(name):
    identifier = output("docker", "ps", "-aq", "--filter", f"name=^/{name}$")
    if not identifier:
        return None, None
    state, = json.loads(output("docker", "inspect", "--type", "container", identifier))
    label = (state["Config"].get("Labels") or {}).get(LABEL)
    if not isinstance(label, str) or not re.fullmatch(r"[a-f0-9]{64}", label):
        raise ValueError("An archive pull container already exists outside Onboardrr.")
    return identifier, label if state["State"]["Running"] else None


def pull(request, directory):
    address = str(ipaddress.IPv4Address(request["host"]))
    port, user = request["port"], request["user"]
    if type(port) is not int or not 1 <= port <= 65535 or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", user):
        raise ValueError("Use a valid SSH user and port for the archive pull.")
    host_key = request["host_key"]
    if not re.fullmatch(r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [a-zA-Z0-9+/=]+", host_key):
        raise ValueError("Use the verified public SSH host key for the archive pull.")
    endpoint = address if port == 22 else f"[{address}]:{port}"
    # Key enrollment and archive collection run in separate SSH sessions.
    private_key(directory)
    device = request["device"]
    archive = Path.home().resolve() / ".config/docker/zerobyte-sources" / device
    saved = archive / "critical.tar"
    if os.path.lexists(saved):
        info = saved.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use a private, operator-owned Zerobyte archive without symlinks.")
    image = output("docker", "inspect", "--format", "{{.Image}}", "zerobyte")
    args = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "--health-cmd", 'test "$(( $(date +%s) - $(stat -c %Y /archive/critical.tar) ))" -le 1800',
            "--health-interval", "5m",
            "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "/bin/sh",
            "--mount", f"type=bind,src={directory},dst=/keys,readonly",
            "--mount", f"type=bind,src={directory / 'passwd'},dst=/etc/passwd,readonly",
            "--mount", f"type=bind,src={archive},dst=/archive"]
    command = [image, "-ec", RUN, "zerobyte-pull", str(port), user, address]
    digest = hashlib.sha256(json.dumps([args, command, host_key]).encode()).hexdigest()
    name = f"zerobyte-pull-{device}"
    existing, running_digest = managed_collector(name)
    matching = running_digest == digest
    private_directory(archive.parent)
    private_directory(archive)
    write_file(directory / "known_hosts", f"{endpoint} {host_key}\n")
    write_file(directory / "passwd", f"archive:x:{os.getuid()}:{os.getgid()}:Archive pull:/keys:/bin/sh\n")
    if (matching and not request.get("refresh") and saved.is_file()
            and 0 <= time.time() - saved.stat().st_mtime < 1800):
        return int(saved.stat().st_mtime)
    output("docker", "run", "--rm", *args, "--env", "ONCE=1", *command, timeout=305)
    if matching:
        return int(saved.stat().st_mtime)
    if existing:
        output("docker", "rm", "-f", existing)
    output("docker", "run", "--detach", "--name", name, "--restart", "always", "--label", f"{LABEL}={digest}",
           *args, "--env", "ONCE=0", *command)
    return int(saved.stat().st_mtime)


def main(request):
    device = request["device"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", device):
        raise ValueError("Invalid inventory device name.")
    directory = Path.home().resolve() / ".config/onboardrr/zerobyte-pull" / device
    if request["action"] == "key":
        managed_collector(f"zerobyte-pull-{device}")
        return {"public_key": key_pair(directory)}
    if request["action"] == "pull":
        return {"ready": True, "collected_at": pull(request, directory)}
    raise ValueError("Unknown Zerobyte archive pull operation.")


if __name__ == "__main__":
    try:
        print(json.dumps(main(json.load(sys.stdin))))
    except (ValueError, OSError, KeyError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else "Could not prepare the archive pull."}))
