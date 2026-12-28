"""Retire explicitly selected, isolated platform projects with verified ownership."""

import json
from pathlib import Path

from . import ssh
from .inventory import NAS_PROFILE
from .platform_stacks import PLATFORM_PROFILES, PLATFORM_STACKS
from .platform_topologies import TOPOLOGIES, registered_projects, topology_profiles
from .recovery_reviews import protect_reviewed_projects
from .storage import device_lock
from .zerobyte import recovery_catalog

SERVERS = {f"{family}-server": family for family in PLATFORM_STACKS}

# Local relationships outside Compose's own project boundaries. Multi-project
# topologies (such as the three Pangolin primary projects) always move together.
CONSUMERS = {
    "openbao-raft": ("openbao-snapshot",),
    "komodo-server": ("komodo-recovery-publish",),
    "komodo-recovery-receive": ("komodo-standby", "komodo-standby-oidc"),
    "authentik-quorum": ("authentik-ha",),
    "authentik-logical-primary": ("authentik-logical-publisher", "authentik-writer"),
    "authentik-logical-replica": ("authentik-logical-standby",),
    "pangolin-replica": ("pangolin-standby",),
    "failover-quorum": ("platform-handoff", "authentik-writer", "komodo-standby", "komodo-recovery-publish",
                        "pangolin-standby", "pangolin-primary"),
}


def retirement_choices():
    choices = {role: (label, topology_profiles(role)) for role, (_, label, _) in reversed(TOPOLOGIES.items())}
    for key, family in SERVERS.items():
        name = {"openbao": "OpenBao Server", "komodo": "Komodo Core"}.get(family, family.title())
        choices[key] = (name, PLATFORM_PROFILES[family])
    return choices


def dependent_projects(role, host):
    base = role.removesuffix("-pg18")
    consumers = set(CONSUMERS.get(base, ()))
    if base.startswith(("authentik-", "komodo-")) and base != "authentik-quorum":
        consumers.add("platform-handoff")
    return {pattern.format(host=host) for key, (_, _, templates) in TOPOLOGIES.items()
            if key.removesuffix("-pg18") in consumers for _, pattern in templates}


def retirement_request(device, components, apply):
    host = device["name"]
    selected = set(components)
    choices = retirement_choices()
    if not selected or any(key not in choices or device["profile"] not in choices[key][1] for key in selected):
        raise ValueError("Select supported critical services or topology roles for this host.")
    if selected <= SERVERS.keys():
        # Standalone ownership comes from host receipts. No topology needs rendering.
        protect_reviewed_projects(device, [{"name": SERVERS[key]} for key in selected])
        catalog = {}
    else:
        catalog = recovery_catalog(device)
    reviewed = {name: role for role, item in catalog.items() for name in item.get("reviewed", ())}
    projects = {}
    consumers = set()
    for role in choices:
        if role not in selected:
            continue
        consumers.update(dependent_projects(role, host))
        if role in SERVERS:
            family = SERVERS[role]
            manifests = {family: None}
            services = PLATFORM_STACKS
        else:
            manifests = catalog[role]["projects"]
            services = catalog[role]["services"]
        for name, digest in manifests.items():
            if reviewed.get(name, role) != role:
                raise ValueError(f"{name} is assigned to another role or an external manager.")
            if name in projects:
                raise ValueError(f"Select just one owner for the {name} project.")
            projects[name] = {
                "role": role,
                "project": "secrets" if role == "openbao-server" else name,
                "services": list(services[name]),
                "digest": digest,
            }
    return {"host": host, "projects": projects, "consumers": sorted(consumers - projects.keys()), "apply": apply}


def confirmed_retirement(request, report):
    """Only advance a mixed uninstall after the host confirms the requested projects."""
    if not isinstance(report, dict) or report.get("device") != request["host"]:
        return False
    status = report.get("status")
    if status == "blocked":
        return isinstance(report.get("blockers"), list) and bool(report["blockers"])
    projects = request["projects"]
    count = report.get("containers")
    manifests = report.get("manifests")
    if (report.get("projects") != list(projects) or report.get("blockers")
            or type(count) is not int or count < 0 or not isinstance(manifests, list)):
        return False
    if status == "absent":
        return count == 0 and not manifests
    expected = {f"compose.{name}.yml": len(project["services"]) for name, project in projects.items()}
    if (not manifests or manifests != sorted(name for name in expected if name in manifests)
            or count > sum(expected[name] for name in manifests)):
        return False
    if request["apply"]:
        archives = report.get("archives")
        return status == "removed" and isinstance(archives, list) and bool(archives)
    return status == "preview"


def retire_platform(database, device, components, public_key, known_hosts, *, apply, komodo_client):
    host = device["name"]

    def blocked(message):
        return {"device": host, "status": "blocked", "blockers": [message]}

    with device_lock(database, device):
        request = retirement_request(device, components, apply)
        names = set(request["projects"]) | set(request["consumers"])
        names.update(p["project"] for p in request["projects"].values())
        try:
            registrations = registered_projects(komodo_client(), host, [{"name": n} for n in names]) if komodo_client else None
        except ValueError:
            registrations = None
        if registrations is None:
            return blocked("Verify access to Komodo before retiring critical projects.")
        if registrations:
            return blocked("Release the selected projects and their dependents from Komodo before retirement.")
        key = ssh.load_public_key(Path(public_key).expanduser())
        with (
            ssh.agent_identity(key) as identity,
            ssh.connect(device, Path(known_hosts).expanduser(), key=identity) as client,
        ):
            report = json.loads(ssh.script(client, "retire_platform.py", json.dumps(request).encode(),
                                           timeout=180, entware=device["profile"] == NAS_PROFILE))
    if not confirmed_retirement(request, report):
        raise ValueError("The host did not confirm critical project retirement.")
    return report
