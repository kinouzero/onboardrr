"""Verify and copy only regular files from an Onboardrr critical archive."""

import hashlib
import json
import os
import shutil
import tarfile
from pathlib import PurePosixPath

from .remote.zerobyte_sources import (
    STANDARD_SOURCES,
    archive_health,
    compatible_archive,
)
from .zerobyte import SEPARATE_RECOVERY

PLATFORM = PurePosixPath(".onboardrr/platform")
INDEX = PLATFORM / "roles.json"


def _role_files(catalog):
    """Keep approved overrides bound to the exact role that was reviewed."""
    approved = {name: role for role, definition in catalog.items() for name in definition.get("reviewed", ())}
    roles = {}
    for role, definition in catalog.items():
        if any(approved.get(name, role) != role for name in definition["projects"]):
            continue
        files = {f"compose.{name}.yml": digest for name, digest in definition["projects"].items()}
        roles[role] = {"files": {**files, **definition["assets"]}}
    return roles


def _unique_roles(pairs):
    roles = dict(pairs)
    if len(roles) != len(pairs):
        raise ValueError("The recovery index contains duplicate roles.")
    return roles


def _verify_index(roles, stage, actual):
    if not actual:
        return {}
    try:
        index = json.loads((stage / INDEX).read_bytes(), object_pairs_hook=_unique_roles)
    except (ValueError, RecursionError):
        raise ValueError("Invalid recovery role index.") from None
    expected = {}
    for role, names in index.items():
        files = roles[role]["files"]
        if len(names) != len(files) or set(names) != files.keys():
            raise ValueError("A recovery role is incomplete or contains duplicate files.")
        for name, digest in files.items():
            # PG18 and earlier roles can have the same HAProxy or database access rules.
            if name in expected and (name.endswith(".yml") or expected[name] != digest):
                raise ValueError("Conflicting recovery definitions for a shared file.")
            expected[name] = digest
    if actual != expected:
        raise ValueError("A recovery file does not match the reviewed SHA-256 digest.")
    return {role: [str(PLATFORM / name) for name in sorted(index[role])] for role in sorted(index)}


def _copy_members(path):
    stage = path.parent
    (stage / ".onboardrr").mkdir(mode=0o700)
    standard, digests = set(), {}
    count = 0
    with tarfile.open(path, "r:") as archive:
        while (item := archive.next()) is not None:
            # Extraction never follows links or looks up earlier entries. Avoid retaining
            # every header, including on Python versions without TarFile(stream=True).
            archive.members.clear()
            relative = PurePosixPath(item.name)
            # The header scan already rejected links, special files, traversal and unknown roots.
            if (item.type not in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}
                    or relative.is_absolute() or ".." in relative.parts or "\\" in item.name
                    or not item.name.isprintable() or len(relative.parts) > 64):
                raise ValueError("Unsafe path in the recovery archive.")
            if relative.parts[0] in STANDARD_SOURCES:
                standard.add(relative.parts[0])
            target = stage / relative
            if item.isdir():
                target.mkdir(mode=0o700)
                continue
            # Never preserve archived ownership, permissions, extended attributes or executable bits.
            with (archive.extractfile(item) as source,
                  os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out):
                if relative.parent == PLATFORM and relative != INDEX:
                    if not 0 < item.size <= 256 * 1024:
                        raise ValueError("Invalid recovery manifest size.")
                    data = source.read()
                    digests[relative.name] = hashlib.sha256(data).hexdigest()
                    out.write(data)
                else:
                    shutil.copyfileobj(source, out)
            count += 1
    return sorted(standard), digests, count


def _requirements(standard, digests):
    steps = [
        "Check archive provenance, the device identity and key ownership before reusing baseline files.",
        "Restore matching database dumps and application data separately in isolation.",
        "Recover credentials, TLS, encryption keys and quorum state separately before starting services.",
    ]
    if "openbao-config" in standard or any("openbao" in name for name in digests):
        steps.append("Recover OpenBao seal material and TLS, plus the Raft snapshot or standalone PostgreSQL backup.")
    if "komodo-keys" in standard or any("komodo" in name for name in digests):
        steps.append("Verify the encrypted Komodo Core kit and restore its BSON archive into isolated FerretDB.")
    if any("authentik" in name for name in digests):
        steps.append("Restore the Authentik writer backup, media and templates before enrolling logical subscribers.")
    if any("pangolin" in name for name in digests):
        steps.append("Verify the Pangolin writer export and matching TimescaleDB version, Gerbil settings and certificates.")
    return steps


def unpack(path, catalog, snapshot_time):
    """Unpack only a private staged copy. The caller removes the entire directory on failure."""
    roles = _role_files(catalog)
    if not compatible_archive(path, STANDARD_SOURCES, roles=roles):
        raise ValueError("Unsafe critical.tar or unknown recovery roles. Check the device and its reviewed definitions.")
    marker = archive_health(path)
    generated = marker.get("source_exported_at")
    if not generated or marker["source_archive_status"] == "future" or (snapshot_time and generated > snapshot_time + 300):
        raise ValueError("Invalid archive generation time.")
    try:
        standard, digests, count = _copy_members(path)
        verified = _verify_index(roles, path.parent, digests)
    except (OSError, tarfile.TarError):
        raise ValueError("Could not stage all critical files. Check the archive and available disk space.") from None
    report = {
        "source_exported_at": generated,
        "sources": standard,
        "files_staged": count,
        "platform_files_verified": len(digests),
        "verified_roles": list(verified),
        "role_files": verified,
        "verify_separately": {
            role: SEPARATE_RECOVERY.get(role, "External project settings, databases, replication credentials and TLS")
            for role in verified
        },
        "recovery_requirements": _requirements(standard, digests),
    }
    warnings = []
    if not verified:
        warnings.append("Standard files only. This archive contains no verified platform definitions.")
    if snapshot_time and snapshot_time - generated > 7200:
        warnings.append("The critical export was more than two hours old at backup time.")
    if warnings:
        report["warnings"] = warnings
    return report
