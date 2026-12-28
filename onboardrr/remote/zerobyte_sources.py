"""Export the explicitly selected local Docker data to a private backup directory."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

LABEL = "io.onboardrr.zerobyte-export"
EXPORTER = "zerobyte-critical-export"
LEGACY_SCRIPT_SHA256 = "ac4e7a7b6d7ebc3832ee547664509567711a81c0d87e4dc198828d29a433be21"
STANDARD_SOURCES = {"periphery-data", "periphery-keys", "komodo-keys", "openbao-config"}
MAX_ARCHIVE_MEMBERS = 100_000
QTS_SHARE = Path("/share")
QUORUM_TLS = ".config/onboardrr/platform/failover-quorum/tls"
SCRIPT = r"""
umask 077
target=/export/critical.tar
stage_platform() {
    [ -n "${PLATFORM_FILES:-}" ] || return 0
    directory=/sources/.onboardrr/platform
    mkdir -p "$directory" || return 1
    for spec in $PLATFORM_FILES; do
        file=${spec#*:}
        # Check the exact copy that will go into the archive, even on hourly runs.
        cat "/inputs/$file" > "$directory/$file" || return 1
        actual=$(sha256sum "$directory/$file") || return 1
        [ "${actual%% *}" = "${spec%%:*}" ] || return 1
    done
    printf '%s\n' "$PLATFORM_ROLES" > "$directory/roles.json"
}
archive() {
    stage_platform || return 1
    tmp=$(mktemp /export/.critical.tar.XXXXXXXX)
    if date +%s > /sources/.onboardrr/exported-at &&
       tar --numeric-owner -C /sources -cf "$tmp" .onboardrr/exported-at "$@" &&
       chown "$OWNER" "$tmp" && mv -f "$tmp" "$target"; then
        return 0
    fi
    rm -f "$tmp"
    return 1
}
if [ "$ONCE" = 1 ]; then
    archive "$@"
    exit $?
fi
while true; do
    sleep 3600
    archive "$@" || printf "Could not refresh critical archive\n" >&2
done
"""


def docker(*args, timeout=60):
    try:
        return subprocess.check_output(["docker", *args], stderr=subprocess.DEVNULL, text=True,
                                       timeout=timeout).strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"Docker {args[0]} failed while preparing the Zerobyte export.") from None


def container(name):
    ids = docker("ps", "-aq", "--filter", f"name=^/{name}$").splitlines()
    return json.loads(docker("inspect", "--type", "container", ids[0]))[0] if ids else None


def source_mounts(device):
    home = Path.home().resolve()
    sources = {}
    image = None
    for service, targets in (
        ("komodo-agent", {"/config/keys": "periphery-keys"}),
        ("komodo", {"/config/keys": "komodo-keys"}),
        ("openbao", {"/openbao/config": "openbao-config"}),
    ):
        found = container(service)
        if not found:
            continue
        if service in {"komodo-agent", "komodo"}:
            image = image or found["Image"]
        if service == "komodo-agent":
            root = next((item.partition("=")[2] for item in found["Config"]["Env"]
                         if item.startswith("PERIPHERY_ROOT_DIRECTORY=")), f"/share/docker/komodo/data/{device}")
            targets[root] = "periphery-data"
        for mount in found["Mounts"]:
            label = targets.get(mount["Destination"])
            if not label:
                continue
            if mount["Type"] == "volume":
                name = mount["Name"]
                expected = {"periphery-data": f"{device}_periphery_data", "komodo-keys": f"{device}_komodo_keys"}
                if expected.get(label) != name:
                    raise ValueError(f"Use the standard local Docker volume for {label}.")
                volume, = json.loads(docker("volume", "inspect", name))
                if volume["Driver"] != "local" or volume.get("Options"):
                    raise ValueError(f"Use a local Docker volume for {label}.")
                sources[label] = ("volume", name)
            elif mount["Type"] == "bind" and label in {"periphery-keys", "openbao-config"}:
                source = Path(mount["Source"]).resolve(strict=True)
                allowed = {
                    "periphery-keys": {home / ".config/onboardrr/periphery/keys", home / ".config/docker/komodo-periphery-keys"},
                    "openbao-config": {home / ".config/docker/openbao/config"},
                }[label]
                if source not in allowed or not source.is_dir():
                    raise ValueError(f"Review the {label} directory before exporting it.")
                sources[label] = ("bind", str(source))
            else:
                raise ValueError(f"Use the standard local storage for {label}.")
        if set(targets.values()) - {"periphery-keys"} - sources.keys():
            raise ValueError(f"Could not locate the critical local storage for {service}.")
    return image, sources


def checked_contents(path, *, public=False):
    """Only operator-owned generated files may be considered for the archive."""
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & (0o022 if public else 0o077) or path.resolve() != path
                or not 0 < info.st_size <= 256 * 1024):
            return None
        with path.open("rb") as stream:
            return stream.read(256 * 1024 + 1)
    except (OSError, RuntimeError):
        return None


# Inspect only the presence of selected recovery prerequisites. The contents
# (in particular seal keys, bootstrap credentials and databases) stay outside
# this export. None means a nonempty directory, "" means an exact file.
INPUTS = {
    "openbao-raft": (("/openbao/config", "raft.hcl"), ("/openbao/seal/current.key", ""), ("/openbao/tls", None)),
    "openbao-snapshot": (("/app/snapshot.py", ""), ("/run/openbao-snapshot/recipients.txt", ""), ("/recovery", None)),
    "authentik-openbao-agent": (("/etc/authentik", "agent.hcl"), ("/role", None)),
    "patroni": (("/run/database", "patroni.yaml"), ("/wal-archive", None)),
    "authentik-snapshot": (("/app/backup.py", ""), ("/recovery", None)),
    "authentik-replica": (("/run/authentik/replica-admin-password", ""),),
    "authentik-admission": (("/admission", "authentik.json"),),
    "core": (("/config/keys", None), ("/run/recovery/jwt", "")),
    "komodo-recovery-export": (("/run/komodo-recovery", "export.json"),),
    "komodo-recovery-receive": (("/run/komodo-recovery", "receive.json"), ("/recovery", None)),
    "pangolin-gerbil": (("/var/config", "key"),),
    "pangolin-traefik": (("/etc/traefik", "traefik_config.yml"),),
    "pangolin-sql": (("/run/database/sql-ca.crt", ""),),
    "failover-etcd": (("/tls", "server.crt"), ("/tls", "server.key")),
    "platform-handoff": (("/controller", "platform_handoff.py"), ("/identity", "controller.json")),
}


def input_present(source, filename):
    if not source or not Path(source).is_absolute():
        return False
    path = Path(source) / (filename or "")
    try:
        info = path.lstat()
        if path.resolve() != path:
            return False
        if filename is None:
            if not stat.S_ISDIR(info.st_mode):
                return False
            with os.scandir(path) as entries:
                return next(entries, None) is not None
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
    except (OSError, RuntimeError):
        return False


def qts_directory(alias, expected):
    """Resolve only a directory alias at the expected level on the primary NAS."""
    try:
        if alias.is_symlink() and alias.parent.resolve(strict=True) == alias.parent:
            target = expected.resolve(strict=True)
            if target.is_dir() and alias.resolve(strict=True) == target:
                return target
    except (OSError, RuntimeError):
        return None
    return None


def local_inputs(catalog, *, primary_home=None):
    """Use Compose labels because generated container names vary by host."""
    services = {(project, name) for definition in catalog.values()
                for project, names in definition["services"].items() for name in names}
    selected, observed = {}, {}
    rows = docker("ps", "-a", "--no-trunc", "--filter", "label=com.docker.compose.project", "--format",
                  '{{.ID}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}')
    for row in rows.splitlines():
        fields = row.split()
        if len(fields) != 3 or not re.fullmatch(r"[a-f0-9]{12,64}", fields[0]):
            continue
        identifier, project, name = fields
        if (project, name) in services:
            if name in INPUTS:
                if identifier in selected or len(selected) >= 128:
                    raise ValueError("Review duplicate recovery containers before syncing Zerobyte.")
                selected[identifier] = (project, name)
            else:
                observed[project, name] = None
    if not selected:
        return observed
    rows = docker("inspect", "--type", "container", "--format", "{{json .Mounts}}", *selected)
    for key, row in zip(selected.values(), rows.splitlines(), strict=True):
        sources = {mount["Destination"]: mount["Source"] for mount in json.loads(row) or [] if mount["Type"] == "bind"}
        if primary_home is not None and key[1] == "failover-etcd":
            homes = QTS_SHARE / "homes"
            if (sources.get("/tls") == str(homes / primary_home.name / QUORUM_TLS)
                    and qts_directory(homes, primary_home.parent) == primary_home.parent):
                sources["/tls"] = str(primary_home / QUORUM_TLS)
        present = all(input_present(sources.get(target), filename) for target, filename in INPUTS[key[1]])
        observed[key] = present and observed.get(key, True)
    return observed


def project_roles(home, catalog, compose):
    """Include parked projects that have never had a running container."""
    projects = {}
    for role, definition in catalog.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", role):
            raise ValueError("Invalid platform recovery role.")
        for project in definition["projects"]:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", project):
                raise ValueError("Invalid platform recovery project.")
            projects.setdefault(project, set()).add(role)
    assigned, unresolved = {}, set()
    for project, roles in projects.items():
        settings = home / ".config/onboardrr/platform" / f"{project}.env"
        manifest = compose / f"compose.{project}.yml"
        reviewed = {role for role in roles if project in catalog[role].get("reviewed", ())}
        if "reviewed-external" in reviewed:
            snapshot = project in catalog["reviewed-external"].get("snapshots", ())
            if os.path.lexists(settings) or (snapshot and os.path.lexists(manifest)):
                unresolved.add(project)
            else:
                assigned[project] = "reviewed-external"
            continue
        if reviewed:
            roles = reviewed
            if not os.path.lexists(settings):
                unresolved.add(project)
                continue
        if not os.path.lexists(settings) and not os.path.lexists(manifest):
            continue
        metadata = checked_contents(settings)
        markers = [line for line in (metadata or b"").splitlines() if line.startswith(b"ONBOARDRR_TOPOLOGY=")]
        for role in roles:
            if markers == [f'ONBOARDRR_TOPOLOGY="{role}"'.encode()]:
                assigned[project] = role
                break
        else:
            # The standalone variants also own these project names.
            if not reviewed and project in {"authentik", "pangolin"} and not markers and (metadata or not os.path.lexists(settings)):
                contents = checked_contents(manifest)
                if not contents or hashlib.sha256(contents).hexdigest() not in {
                    catalog[role]["projects"][project] for role in roles
                }:
                    continue
            unresolved.add(project)
    return assigned, unresolved


def snapshot_file(home, filename, digest, source):
    """Keep immutable generations so an interrupted approval cannot destroy a reviewed copy."""
    root = home / ".config/onboardrr/platform/recovery"
    if not is_digest(digest):
        raise ValueError("Invalid snapshot digest.")
    target = root / digest / filename
    legacy = root / filename
    if os.path.lexists(target):
        return target, False
    if source is None:
        return legacy, False
    previous = source["previous"]
    if not is_digest(previous) or target.resolve() != target:
        raise ValueError("Unsafe recovery snapshot location or previous digest.")
    old = root / previous / filename
    if not os.path.lexists(old):
        old = legacy
    if os.path.lexists(old):
        contents = checked_contents(old)
        if not contents or hashlib.sha256(contents).hexdigest() != previous:
            raise ValueError(f"Check the previous recovery snapshot for {filename}.")
        if previous == digest:
            return old, False
    return target, True


def publish_snapshot(path, digest, contents):
    if (not isinstance(contents, str) or not 0 < len(contents.encode()) <= 256 * 1024
            or hashlib.sha256(contents.encode()).hexdigest() != digest):
        raise ValueError("The Komodo source does not match the reviewed snapshot.")
    prepare_directory(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(contents.encode())
        staged.flush()
        os.fsync(staged.fileno())
        # A concurrent file, including a symlink, must never be replaced.
        os.link(staged.name, path)


def recovery_files(home, catalog, *, primary_nas=False, snapshots=None):
    compose = home / ".docker/compose"
    primary_home = home if primary_nas is True else None
    if primary_home is not None:
        compose = qts_directory(compose, QTS_SHARE / "compose") or compose
    assigned, unresolved = project_roles(home, catalog, compose)
    observed = local_inputs(catalog, primary_home=primary_home) if catalog else {}
    unresolved.update(project for project, service in observed if project not in assigned
                      and (project not in {"authentik", "pangolin"} or service == "authentik-snapshot"))
    files, coverage, warnings = {}, {}, []
    if unresolved:
        warnings.append("Zerobyte could not verify the platform role metadata for " + ", ".join(sorted(unresolved)) + ".")
    for role in sorted(set(assigned.values())):
        definition = catalog[role]
        selected, missing = [], []
        pending = []
        expected = {}
        for project, digest in definition["projects"].items():
            filename = f"compose.{project}.yml"
            if assigned.get(project) != role:
                missing.append(filename)
                continue
            path = compose / filename
            if project in definition.get("snapshots", ()):
                path, create = snapshot_file(home, filename, digest, (snapshots or {}).get(project))
                if create:
                    pending.append(project)
                    files[filename] = (path, digest)
                    selected.append(filename)
                    continue
            expected[filename] = (path, digest)
        for filename, digest in definition["assets"].items():
            if not re.fullmatch(r"[a-z][a-z0-9-]*\.cfg", filename):
                raise ValueError("Invalid platform recovery asset.")
            expected[filename] = (home / ".config/onboardrr/platform/assets" / filename, digest)
        for filename, (path, digest) in expected.items():
            data = checked_contents(path, public=filename.endswith(".cfg"))
            if not data or hashlib.sha256(data).hexdigest() != digest:
                missing.append(filename)
                continue
            files[filename] = (path, digest)
            selected.append(filename)
        if missing:
            warnings.append(f"Zerobyte · {role} has missing, unsafe or modified files: " + ", ".join(sorted(missing)) + ".")
        checks = {name: observed.get((project, name)) for project, names in definition["services"].items()
                  for name in names if name in INPUTS}
        coverage[role] = {"files": sorted(selected), "missing": sorted(missing), "local_inputs_present": checks}
        if definition.get("snapshots"):
            coverage[role]["reviewed_snapshots"] = sorted(definition["snapshots"])
        if pending:
            coverage[role]["pending_snapshots"] = sorted(pending)
    return files, coverage, warnings


def prepare_directory(destination):
    for path in (destination.parent, destination):
        if path.resolve() != path:
            raise ValueError("Use a Zerobyte export directory without symlinks.")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        details = path.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077:
            raise ValueError("Use an operator-owned private directory for the Zerobyte export.")
    if destination.resolve() != destination:
        raise ValueError("Use a Zerobyte export directory without symlinks.")


def archive_health(path):
    """Read only the first entry. Copying an old archive must not refresh its generation time."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"source_archive_status": "missing"}
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or path.resolve() != path):
        raise ValueError("Use a private, operator-owned Zerobyte archive without symlinks.")
    try:
        with path.open("rb") as stream:
            marker = tarfile.TarInfo.frombuf(stream.read(512), "utf-8", "strict")
            if not marker.isfile() or marker.name != ".onboardrr/exported-at" or marker.size != 11:
                return {"source_archive_status": "unverified"}
            raw = stream.read(marker.size)
    except (tarfile.TarError, UnicodeError):
        return {"source_archive_status": "unverified"}
    if not re.fullmatch(rb"[1-9][0-9]{9}\n", raw):
        return {"source_archive_status": "unverified"}
    generated = int(raw)
    age = time.time() - generated
    status = "future" if age < -300 else "stale" if age > 7200 else "fresh"
    return {"source_archive_status": status, "source_exported_at": generated}


def compatible_archive(path, sources, *, roles=None):
    """Scan uncompressed headers and the optional role index without extracting files.

    A partial upgrade requires the exact standard roots. A full export may add
    sources but must retain all previous roles and their exported files.
    """
    roots = set(sources)
    if not roots or not roots <= STANDARD_SOURCES:
        return False
    try:
        details = path.lstat()
        if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_nlink != 1
                or details.st_mode & 0o077 or path.resolve() != path or details.st_size % 512):
            return False
        for directory in (path.parent, path.parent.parent):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
        seen, platform, indexed = set(), set(), set()
        with path.open("rb") as stream:
            if not os.path.samestat(details, os.fstat(stream.fileno())):
                return False
            for index in range(MAX_ARCHIVE_MEMBERS):
                header = stream.read(512)
                if header == bytes(512):
                    # Two end blocks and optional zero padding. Refuse concatenated archives.
                    tail = stream.read(65537)
                    return (bool(seen) and (roles is not None or seen == roots)
                            and platform == indexed and 512 <= len(tail) <= 65536 and not any(tail))
                item = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
                if item.type == tarfile.GNUTYPE_LONGNAME:
                    # GNU tar prefixes the truncated header with the effective name.
                    # Do not let a path component beyond byte 100 escape validation.
                    if item.name != "././@LongLink" or not 1 < item.size <= 4097:
                        return False
                    value = stream.read((item.size + 511) // 512 * 512)[:item.size]
                    if len(value) != item.size or not value.endswith(b"\0") or b"\0" in value[:-1]:
                        return False
                    item = tarfile.TarInfo.frombuf(stream.read(512), "utf-8", "surrogateescape")
                    if not value.startswith(item.name.encode("utf-8", "surrogateescape")):
                        return False
                    item.name = value[:-1].decode("utf-8", "strict")
                if index == 0 and item.name == ".onboardrr/exported-at" and item.isfile() and item.size == 11:
                    if not re.fullmatch(rb"[1-9][0-9]{9}\n", stream.read(512)[:11]):
                        return False
                    continue
                if item.size < 0 or item.type not in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}:
                    return False
                if item.isdir() and item.size:
                    return False
                parts = item.name.rstrip("/").split("/")
                if any(part in {"", ".", ".."} for part in parts):
                    return False
                if roles and parts[:2] == [".onboardrr", "platform"]:
                    if len(parts) == 2 and item.isdir():
                        continue
                    if len(parts) != 3 or not item.isfile():
                        return False
                    if parts[2] == "roles.json":
                        if indexed or not 0 < item.size <= 65536:
                            return False
                        previous = json.loads(stream.read((item.size + 511) // 512 * 512)[:item.size])
                        if not isinstance(previous, dict) or not previous:
                            return False
                        for role, files in previous.items():
                            if (role not in roles or not isinstance(files, list) or not files
                                    or not set(files) <= set(roles[role]["files"])):
                                return False
                            indexed.update(files)
                        continue
                    platform.add(parts[2])
                elif parts[0] not in roots:
                    return False
                if len(parts) == 1:
                    if not item.isdir() or parts[0] in seen:
                        return False
                    seen.add(parts[0])
                stream.seek((item.size + 511) // 512 * 512, os.SEEK_CUR)
    except (OSError, OverflowError, RuntimeError, tarfile.TarError, TypeError, ValueError):
        return False
    return False


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def managed_hub_copy(device, target, sources):
    if not compatible_archive(target, sources):
        return False
    collector = container(f"zerobyte-pull-{device}") or {}
    labels = collector.get("Config", {}).get("Labels") or {}
    label = labels.get("io.onboardrr.zerobyte-pull")
    mounts = [row for row in collector.get("Mounts", []) if row.get("Destination") == "/archive"]
    return bool(is_digest(label)
                and len(mounts) == 1 and mounts[0].get("Type") == "bind"
                and mounts[0].get("Source") == str(target.parent) and mounts[0].get("RW") is True)


def managed_exporter(existing, destination, sources):
    """Allow a partial refresh only when the running collector has exactly this standard scope."""
    if not existing:
        return False
    config = existing.get("Config", {})
    command = config.get("Cmd") or []
    label = (config.get("Labels") or {}).get(LABEL, "")
    if (not is_digest(label) or not is_digest(existing.get("Id"))
            or existing.get("State", {}).get("Running") is not True
            or existing.get("HostConfig", {}).get("NetworkMode") != "none"
            or config.get("Entrypoint") != ["/bin/sh"] or command[:1] != ["-ec"]
            or command[2:] != ["zerobyte-export", *sorted(sources)]
            or not isinstance(command[1], str)
            or (command[1] != SCRIPT and hashlib.sha256(command[1].encode()).hexdigest() != LEGACY_SCRIPT_SHA256)
            or any(row.startswith(("PLATFORM_FILES=", "PLATFORM_ROLES=")) for row in config.get("Env") or [])):
        return False
    expected = {f"/sources/{name}": (kind, source, False) for name, (kind, source) in sources.items()}
    expected["/export"] = ("bind", str(destination), True)
    for mount in existing.get("Mounts", []):
        target = mount.get("Destination")
        kind = mount.get("Type")
        if target == "/sources/.onboardrr" and kind == "tmpfs":
            continue
        source = mount.get("Name" if kind == "volume" else "Source")
        if expected.pop(target, None) != (kind, source, mount.get("RW")):
            return False
    return not expected


def mount_path(path):
    value = str(path)
    if any(character in value for character in ",\r\n"):
        raise ValueError("A Zerobyte path cannot be represented as a Docker mount.")
    return value


def export(device, apply, catalog=None, *, standard_only=None, primary_nas=False, snapshots=None):
    image, sources = source_mounts(device)
    home = Path.home().resolve()
    files, coverage, warnings = recovery_files(home, catalog or {}, primary_nas=primary_nas, snapshots=snapshots)
    destination = home / ".config/docker/zerobyte-sources" / device
    archive = destination / "critical.tar"
    existing = None
    result = {"sources": sorted(sources), "path": str(destination)}
    if coverage or warnings:
        result["recovery_coverage"] = coverage
        if warnings:
            result["warnings"] = warnings
            if image and compatible_archive(archive, sources):
                existing = container(EXPORTER)
            if not managed_exporter(existing, destination, sources):
                warnings.append("No matching managed standard-only exporter and private archive could be verified.")
                return {**result, "blocked": True}
            # Never include even a subset of a role when its definitions could not be verified.
            files = {}
            for details in coverage.values():
                details["selected_for_export"] = False
            result.update(coverage_scope="standard-only", exporter_id=existing["Id"])
            warnings.append("Zerobyte can refresh only the existing standard sources. Platform roles remain excluded.")
        result["sources"].extend(f".onboardrr/platform/{name}" for name in sorted(files))
        if not image:
            return {**result, "blocked": True, "warnings": ["Install the local baseline to export platform files."]}
        for role, details in coverage.items():
            unavailable = [name for name, present in details["local_inputs_present"].items() if present is False]
            if unavailable:
                result.setdefault("warnings", []).append(
                    f"Zerobyte · {role} has unavailable recovery inputs for " + ", ".join(sorted(unavailable)) + "."
                )
    if apply and result.get("exporter_id") != standard_only:
        raise ValueError("The Zerobyte export scope changed during preparation. Retry the preview.")
    if not sources and not files:
        return result
    result.update(archive_health(archive))
    had_archive = result["source_archive_status"] != "missing"
    if not existing and had_archive and not compatible_archive(archive, sources, roles=coverage):
        return {**result, "blocked": True, "recovery_coverage": coverage, "warnings": [
            *result.get("warnings", []), "Review the existing Zerobyte archive. Its coverage could not be preserved."
        ]}
    if not apply:
        return result
    if not image:
        raise ValueError("Install the local baseline before exporting critical Docker files.")
    arguments = ["--network", "none", "--read-only", "--security-opt", "no-new-privileges:true",
                 "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE", "--cap-add", "CHOWN",
                 "--tmpfs", "/sources/.onboardrr:rw,noexec,nosuid,nodev,size=4m",
                 "--health-cmd", 'test "$(( $(date +%s) - $(stat -c %Y /export/critical.tar) ))" -le 7200',
                 "--health-interval", "5m",
                 "--user", "0:0", "--entrypoint", "/bin/sh", "--env", f"OWNER={os.getuid()}:{os.getgid()}",
                 "--mount", f"type=bind,src={mount_path(destination)},dst=/export"]
    for label, (kind, source) in sorted(sources.items()):
        arguments.extend(("--mount", f"type={kind},src={mount_path(source)},dst=/sources/{label},readonly"))
    targets = sorted(sources)
    if files:
        checksums = []
        for filename, (path, digest) in sorted(files.items()):
            arguments.extend(("--mount", f"type=bind,src={mount_path(path)},dst=/inputs/{filename},readonly"))
            checksums.append(f"{digest}:{filename}")
        inventory = {role: entry["files"] for role, entry in coverage.items()}
        arguments.extend(("--env", f"PLATFORM_FILES={' '.join(checksums)}",
                          "--env", f"PLATFORM_ROLES={json.dumps(inventory, sort_keys=True)}"))
        targets.append(".onboardrr/platform")
    command = [image, "-ec", SCRIPT, "zerobyte-export", *targets]
    digest = hashlib.sha256(json.dumps([arguments, command]).encode()).hexdigest()
    name = EXPORTER
    existing = existing or container(name)
    was_running = False
    if existing:
        configured = (existing["Config"].get("Labels") or {}).get(LABEL)
        if not is_digest(configured):
            raise ValueError("The existing Zerobyte export container is managed outside Onboardrr.")
        identifier = existing.get("Id")
        was_running = existing.get("State", {}).get("Running")
        if not is_digest(identifier) or type(was_running) is not bool:
            raise ValueError("Verify the existing Zerobyte exporter identity and state.")
    prepare_directory(destination)
    if files:
        for project in coverage.get("reviewed-external", {}).pop("pending_snapshots", ()):
            path, checksum = files[f"compose.{project}.yml"]
            publish_snapshot(path, checksum, snapshots[project]["compose"])
    if was_running:
        if configured == digest and result["source_archive_status"] == "fresh":
            return result
        docker("stop", identifier)
    try:
        # A previous exporter may publish a different archive while it stops.
        if (had_archive or os.path.lexists(archive)) and not compatible_archive(
                archive, sources, roles=None if standard_only else coverage):
            raise ValueError("The existing Zerobyte archive changed. Review it before refreshing.")
        docker("run", "--rm", *arguments, "--env", "ONCE=1", *command, timeout=300)
        health = archive_health(archive)
        if health["source_archive_status"] != "fresh":
            raise ValueError("The Zerobyte export did not produce a fresh, timestamped archive.")
        result.update(health, refreshed=True)
    except (OSError, ValueError):
        if was_running:
            docker("start", identifier)
        raise
    if existing:
        docker("rm", identifier)
    docker("run", "--detach", "--restart", "always", "--name", name,
           "--label", f"{LABEL}={digest}", *arguments, "--env", "ONCE=0", *command)
    return result


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        name = request["device"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
            raise ValueError("Invalid inventory device name.")
        if "check_copy" in request:
            target = Path.home().resolve() / ".config/docker/zerobyte-sources" / name / "critical.tar"
            print(json.dumps({"standard_only": managed_hub_copy(name, target, request["check_copy"])}))
        else:
            print(json.dumps(export(
                name, request["apply"], request["catalog"], standard_only=request.get("standard_only"),
                primary_nas=request.get("primary_nas", False), snapshots=request.get("snapshots"),
            )))
    except (KeyError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else "Could not prepare the Zerobyte source."}))
