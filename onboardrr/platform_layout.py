"""Reconcile enrolled platform projects without transferring their ownership."""

import hashlib
import json
import os
import stat
from pathlib import Path

from . import ssh
from .inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from .komodo_snapshots import plan_snapshots
from .platform_topologies import AUTHENTIK_PG18_IMAGE, PANGOLIN_PG18_IMAGE
from .recovery_reviews import EXTERNAL_ROLE
from .storage import device_lock
from .zerobyte import recovery_catalog

# The PG18 layout retains the existing Pangolin relays and ingress.
# Use the actual Compose project IDs, including the unsuffixed Authentik primary.
DEPLOYMENTS = {
    "zero": ("platform-primary", SERVER_PROFILE),
    "fly": ("platform-replica", PROFILE),
    "naruto": ("platform-recovery", PROFILE),
    "goku": ("platform-quorum", NAS_PROFILE),
}


def layout(device):
    host = device["name"]
    if host not in DEPLOYMENTS or DEPLOYMENTS[host][1] != device["profile"]:
        raise ValueError("Select an enrolled platform host with its matching inventory profile.")
    if host == "goku":
        return {"goku-failover-quorum": ("failover-etcd",)}
    if host == "zero":
        return {
            "openbao-raft": ("openbao-raft",),
            "zero-failover-quorum": ("failover-etcd",),
            "zero-authentik-quorum": ("authentik-etcd", "authentik-openbao-agent"),
            "zero-authentik-writer": ("authentik-admission", "authentik-writer"),
            "zero-authentik-replication": ("authentik-logical-relay",),
            "zero-pangolin-ha": ("etcd", "pangolin-sql", "pangolin-error-page"),
            "komodo": ("komodo", "komodo-ferretdb", "komodo-postgres"),
            "authentik": ("authentik-postgres", "authentik-valkey", "authentik-server",
                          "authentik-worker", "authentik-snapshot"),
            "zero-pangolin-recovery-pg18": ("postgres-recovery",),
            "pangolin": ("pangolin", "pangolin-gerbil", "pangolin-traefik"),
        }
    return {
        "openbao-raft": ("openbao-raft", "openbao-snapshot"),
        **({"naruto-failover-quorum": ("failover-etcd",), "komodo-standby": ()} if host == "naruto" else {}),
        f"{host}-authentik": ("authentik-etcd", "authentik-openbao-agent", "origin-tls"),
        f"{host}-pangolin-ha": ("etcd", "pangolin-sql"),
        f"{host}-authentik-replica-pg18": ("authentik-replica",),
        f"{host}-pangolin-ha-pg18": ("postgres-logical",),
        f"{host}-authentik-standby-pg18": (),
        f"{host}-pangolin-recovery": (),
        f"{host}-platform-handoff": ("platform-handoff",),
    }


def database_services(host):
    if host == "zero":
        return {"authentik": ("authentik-postgres", AUTHENTIK_PG18_IMAGE),
                "zero-pangolin-recovery-pg18": ("postgres-recovery", PANGOLIN_PG18_IMAGE)}
    if host == "goku":
        return {}
    return {f"{host}-authentik-replica-pg18": ("authentik-replica", AUTHENTIK_PG18_IMAGE),
            f"{host}-pangolin-ha-pg18": ("postgres-logical", PANGOLIN_PG18_IMAGE)}


def layout_request(device, catalog, *, apply, activate, restored):
    host = device["name"]
    projects = layout(device)
    databases = database_services(host)
    external = catalog.get(EXTERNAL_ROLE, {})
    owned = set(external.get("snapshots", ()))
    if activate is not None and (not databases or activate != host or restored):
        raise ValueError("Confirm the exact PostgreSQL 18 host after verifying isolation and write authority.")
    definitions = {}
    root = Path(restored).expanduser().absolute() / ".onboardrr/platform" if restored else None
    assets = {}
    for name in projects:
        if name == "komodo" or name in owned:
            if name in databases:
                raise ValueError(f"Verify the local PostgreSQL 18 owner for {name}.")
            continue
        choices = [(role, row["projects"][name]) for role, row in catalog.items()
                   if name in row.get("reviewed", ())]
        if not choices:
            choices = [(role, row["projects"][name]) for role, row in catalog.items() if name in row["projects"]]
        if len(choices) != 1:
            raise ValueError(f"Review the exact deployment manifest for {name} before using this profile.")
        role, digest = choices[0]
        if role == EXTERNAL_ROLE and not set(projects[name]).issubset(external["services"].get(name, ())):
            raise ValueError(f"Review the local services and Komodo assignments for {name}.")
        if name == "openbao-raft" and name not in catalog[role].get("reviewed", ()):
            raise ValueError("Review the local OpenBao Raft manifest before changing its owner.")
        if name in databases and name not in catalog[role].get("reviewed", ()):
            raise ValueError(f"Review the enrolled PostgreSQL 18 manifest for {name} first.")
        entry = {"digest": digest, "role": role}
        if root:
            entry["restore"] = reviewed_file(root / f"compose.{name}.yml", digest)
            for filename, expected in catalog[role]["assets"].items():
                if assets.setdefault(filename, expected) != expected:
                    raise ValueError(f"Conflicting approvals for the shared asset {filename}.")
        definitions[name] = entry
    return {"operation": "platform-sync", "name": host, "apply": apply, "activate": bool(activate),
            "stage_only": bool(restored), "projects": projects,
            "assets": {name: reviewed_file(root / name, digest) for name, digest in assets.items()},
            "komodo": sorted(owned), "databases": databases, "definitions": definitions}


def reviewed_file(path, digest):
    if path.resolve() != path:
        raise ValueError("Select the original isolated restore directory without links.")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= 262144):
            raise ValueError(f"Use a private, regular recovery file for {path.name}.")
        data = stream.read(262145)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"The restored manifest for {path.name} differs from its approval.")
    return data.decode()


def confirmed_project(request, name, report):
    """A project name alone cannot confirm a successful check or activation."""
    if not isinstance(report, dict):
        return False
    state = report.get("state")
    if request["stage_only"]:
        if name not in request["definitions"]:
            return state == "separate-restore"
        return state in ("preserved", "staged" if request["apply"] else "missing")

    owner = "komodo" if name in request["komodo"] else "local"
    expected = list(request["projects"][name])
    if report.get("owner") != owner or report.get("expected") != expected:
        return False
    if request["activate"] and name in request["databases"]:
        return state in ("running", "started" if request["apply"] else "start")
    return state == ("running" if expected else "parked")


def validate_layout_report(request, result):
    if isinstance(result, dict) and isinstance(result.get("error"), str) and result["error"]:
        raise ValueError(result["error"])
    expected = ("staged" if request["stage_only"] else "ready") if request["apply"] else "preview"
    if (not isinstance(result, dict) or result.get("device") != request["name"]
            or not isinstance(result.get("blockers"), list)
            or not all(isinstance(item, str) and item.strip() for item in result["blockers"])
            or result.get("status") != ("blocked" if result["blockers"] else expected)
            or not isinstance(result.get("projects"), dict)
            or result["projects"].keys() != request["projects"].keys()
            or not result["blockers"] and not all(
                confirmed_project(request, name, row) for name, row in result["projects"].items()
            )):
        raise ValueError("Invalid platform layout report from the host.")
    return result


def sync_layout(database, device, public_key, known_hosts, *, apply, activate, restored, komodo_client):
    from .primary_storage import storage_endpoint

    catalog = recovery_catalog(device)
    request = layout_request(device, catalog, apply=apply, activate=activate, restored=restored)
    host = device["name"]
    nas = device["profile"] == NAS_PROFILE
    if nas and storage_endpoint(database).name != host:
        raise ValueError("Verify the designated primary NAS before checking its quorum.")
    key = ssh.load_public_key(Path(public_key).expanduser())
    with device_lock(database, device), ssh.agent_identity(key) as identity, ssh.connect(
        device, known_hosts.expanduser(), key=identity,
    ) as client:
        # A reviewed local recovery set must be verifiable while Core is unavailable.
        if request["komodo"] and not restored:
            if not set(request["komodo"]) <= request["projects"].keys():
                raise ValueError("Review the Komodo assignments for this inventory device.")
            api = komodo_client()
            snapshots = plan_snapshots(device, catalog, (), api=api, local_projects=tuple(request["databases"]))
            if snapshots.blocked:
                raise ValueError("Review the changed Komodo definitions with zerobyte-sync first.")
        result = json.loads(ssh.script(client, "platform_stack.py", json.dumps(request).encode(),
                                       timeout=600, entware=nas))
        return validate_layout_report(request, result)
