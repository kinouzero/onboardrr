"""Apply operator-reviewed checksums to known recovery projects on one device."""

import hashlib
import os
import re
import secrets
import stat
import tomllib
from contextlib import ExitStack, contextmanager

from .inventory import NAS_PROFILE, PROFILE, normalize_name
from .runtime import configuration_directory

EXTERNAL_ROLE = "reviewed-external"
# These local projects have no installation template or managed role.
LOCAL_PROJECTS = {
    "authentik-archive": (NAS_PROFILE, ("authentik-snapshot-replica", "authentik-wal-collector")),
    "recovery-probe": (PROFILE, ("recovery-probe",)),
}


@contextmanager
def _review(name):
    path = configuration_directory() / "recovery" / f"{name}.toml"
    with ExitStack() as opened:
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.callback(os.close, directory)
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            opened.callback(os.close, descriptor)
        except FileNotFoundError:
            yield None
            return
        except OSError:
            raise ValueError(f"Cannot safely open the recovery review for {name}.") from None
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > 65536):
            raise ValueError(f"Use an owner-only recovery review file for {name}.")
        try:
            content = os.read(descriptor, 65537)
            review = tomllib.loads(content.decode())
        except (ValueError, RecursionError):
            raise ValueError(f"Invalid recovery review for {name}.") from None
        yield directory, content, review, info


def protect_reviewed_projects(device, projects, role=None):
    """Keep a fresh install or explicit adoption from undoing an enrolled migration."""
    name = normalize_name(device["name"])
    with _review(name) as opened:
        if opened is None:
            return
        review = opened[2]
    if not device.get("id") or review.get("device_id") != device["id"] or not isinstance(review.get("projects"), dict):
        raise ValueError(f"Check the inventory identity and reviewed projects for {name}.")
    for project in projects:
        target = project["name"]
        if target not in review["projects"]:
            continue
        entry = review["projects"][target]
        if (not role or not isinstance(entry, dict) or entry.get("role") != role
                or entry.get("sha256") != hashlib.sha256(project["compose"].encode()).hexdigest()):
            raise ValueError(f"Preserve the reviewed {target} project on {name}. Verify its deployment before replacing it.")


def apply_reviews(device, catalog):
    """Keep deployment templates unchanged and require a new review after any drift."""
    name = normalize_name(device["name"])
    with _review(name) as opened:
        if opened is None:
            return
        review = opened[2]
    projects = review.get("projects")
    if (not device.get("id") or review.get("device_id") != device["id"] or not projects
            or not isinstance(projects, dict) or set(review) != {"device_id", "projects"}):
        raise ValueError(f"Check the inventory identity and reviewed projects for {name}.")

    known = {project for definition in catalog.values() for project in definition["projects"]}
    for project, entry in projects.items():
        if ((project not in known and project not in LOCAL_PROJECTS)
                or not isinstance(entry, dict) or not {"role", "sha256"} <= entry.keys()
                or set(entry) - {"role", "sha256", "services", "source"}
                or not isinstance(entry["role"], str) or not isinstance(entry["sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])):
            raise ValueError(f"Check the approved project names and SHA-256 digests for {name}.")
        role = entry["role"]
        if role == EXTERNAL_ROLE:
            # A separately managed manifest does not prove that the entire topology is deployed.
            services = entry.get("services", sorted({
                service for other in catalog.values() for service in other["services"].get(project, ())
            }))
            if (not isinstance(services, list) or not services or len(services) > 128
                    or not all(isinstance(s, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", s) for s in services)
                    or entry.get("source", "compose") not in ("compose", "snapshot")):
                raise ValueError(f"Check the external recovery services and source for {name}.")
            if project in LOCAL_PROJECTS:
                profile, expected = LOCAL_PROJECTS[project]
                if (device.get("profile") != profile or entry.get("source", "compose") != "compose"
                        or tuple(sorted(services)) != expected):
                    raise ValueError(f"Check the local recovery profile, services and source for {name}.")
            definition = catalog.setdefault(role, {"projects": {}, "services": {}, "assets": {}})
            definition["services"][project] = services
            if entry.get("source") == "snapshot":
                definition.setdefault("snapshots", []).append(project)
        else:
            if role not in catalog or project not in catalog[role]["projects"] or set(entry) != {"role", "sha256"}:
                raise ValueError(f"The approved project does not belong to its recovery role on {name}.")
            definition = catalog[role]
        definition["projects"][project] = entry["sha256"]
        definition.setdefault("reviewed", []).append(project)


def review_update(device, changes):
    """Prepare a digest-only edit, preserving comments and unrelated approvals."""
    name = normalize_name(device["name"])
    conflict = f"The recovery review for {name} changed. Preview the snapshot approvals again."
    with _review(name) as opened:
        if opened is None:
            raise ValueError(conflict)
        _, original, review, _ = opened
    projects = review.get("projects")
    if review.get("device_id") != device["id"] or not isinstance(projects, dict):
        raise ValueError(conflict)
    replacements = {}
    for project, (old, new) in changes.items():
        entry = projects.get(project)
        if (not isinstance(entry, dict) or entry.get("role") != EXTERNAL_ROLE
                or entry.get("source") != "snapshot" or entry.get("sha256") != old):
            raise ValueError(conflict)
        if original.count(old.encode()) != 1:
            raise ValueError(f"Update the ambiguous {project} SHA-256 entry in the private review file manually.")
        replacements[old.encode()] = new.encode()
        entry["sha256"] = new
    updated = re.sub(rb"[a-f0-9]{64}", lambda token: replacements.get(token[0], token[0]), original)
    if tomllib.loads(updated.decode()) != review:
        raise ValueError(conflict)

    def commit():
        with _review(name) as latest:
            if latest is None or latest[1] != original:
                raise ValueError(conflict)
            directory, _, _, info = latest
            filename = f"{name}.toml"
            temporary = f".{name}-{secrets.token_hex(16)}"
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(updated)
                    stream.flush()
                    os.fsync(stream.fileno())
                current = os.stat(filename, dir_fd=directory, follow_symlinks=False)
                if (not os.path.samestat(info, current) or current.st_ctime_ns != info.st_ctime_ns
                        or current.st_size != info.st_size):
                    raise ValueError(conflict)
                os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temporary, dir_fd=directory)
                raise

    return commit
