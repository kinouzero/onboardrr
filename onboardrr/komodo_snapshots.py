"""Refresh only approved recovery copies from unrendered Komodo definitions."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field

import yaml

from .cli_access import komodo_client
from .komodo import MONGO_ID
from .recovery_reviews import EXTERNAL_ROLE, review_update
from .validation import require_type

SENSITIVE = re.compile(r"password|passwd|passkey|secret|token|api[_-]?key|private[_-]?key|credential", re.IGNORECASE)
REFERENCE = re.compile(
    r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?\?[^{}]*)?\}|\[\[[A-Za-z_][A-Za-z0-9_]*\]\]"
    r"|(?:file://)?/(?:run|etc|secrets|tls)/[A-Za-z0-9./_-]+"
)


class ManifestLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise ValueError
        return result


def check_environment(environment):
    if isinstance(environment, list):
        entries = (var.partition("=")[::2] for var in environment)
    else:
        entries = environment.items()
    for name, value in entries:
        if (name != "ETCD_INITIAL_CLUSTER_TOKEN" and SENSITIVE.search(name) and value not in (None, "")
                and (not isinstance(value, str) or not REFERENCE.fullmatch(value))):
            raise ValueError


def checked_digest(raw, project, services):
    """Treat the hash approval as mandatory even after checking common secret formats."""
    try:
        if (not isinstance(raw, str) or not 0 < len(raw.encode()) <= 256 * 1024
                or re.search(r"-----BEGIN |://[^\s/@:]+:[^\s/@]+@|(?i:Bearer)\s+[a-zA-Z0-9._~-]+", raw)
                or re.search(r"(?i)(?:--(?:password|token|secret)|[?&](?:token|password|api_key))"
                             r"[= ]+(?!\$\{|\[\[)\S+", raw)):
            raise ValueError
        model = yaml.load(raw, Loader=ManifestLoader)
        if (not isinstance(model, dict) or set(model) - {
                "name", "services", "networks", "volumes", "secrets", "configs", "x-common", "x-macros"
        } or not isinstance(model["services"], dict) or set(model["services"]) != set(services)):
            raise ValueError
        for section in ("secrets", "configs"):
            if any("content" in item for item in model.get(section, {}).values()):
                raise ValueError
        for service in model["services"].values():
            if not isinstance(service, dict) or "extends" in service:
                raise ValueError
            check_environment(service.get("environment", {}))
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise ValueError(
            f"Review the raw Komodo manifest for {project}. Check service names, YAML and credential references."
        ) from None
    return hashlib.sha256(raw.encode()).hexdigest()


def check_local_owner(servers, server_id, config, info):
    """A local database cannot share its name with a stack on this server or an unknown owner."""
    identifier = config.get("server_id") or info.get("server_id")
    matches = [s.get("name") for s in servers if s.get("id") == identifier]
    if (not isinstance(identifier, str) or not MONGO_ID.fullmatch(identifier) or identifier == server_id
            or info.get("server_id") not in (None, "", identifier)
            or len(matches) != 1 or not isinstance(matches[0], str) or not matches[0].strip()
            or info.get("server_name") not in ("", None, matches[0])):
        raise ValueError("A local PostgreSQL 18 project may be registered in Komodo. Verify its owner.")


def sources_for(host, projects, *, api=None, local_projects=()):
    if api is None:
        api = komodo_client()

    def rows(action):
        result = api._request("/read", action, {"limit": 0})
        if not isinstance(result, list) or not all(isinstance(row, dict) for row in result):
            raise ValueError(f"Invalid Komodo response for {action}.")
        return [row for row in result if not row.get("template")]

    servers = rows("ListServers")
    owners = [s.get("id") for s in servers
              if isinstance(s.get("name"), str) and s["name"].casefold() == host.casefold()]
    if len(owners) != 1 or not isinstance(owners[0], str) or not MONGO_ID.fullmatch(owners[0]):
        raise ValueError(f"Verify the unique Komodo server for {host}.")
    owner, = owners
    local = {candidate.casefold() for name in local_projects for candidate in (name, f"{host}-{name}")}
    sources = {}
    seen = set()
    for row in rows("ListFullStacks"):
        config = require_type(row.get("config"), dict, "Invalid Komodo snapshot configuration.")
        info = require_type(row.get("info", {}), dict, "Invalid Komodo snapshot metadata.")
        project = config.get("project_name")
        if project in ("", None):
            project = row.get("name")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("Invalid Komodo snapshot project.")
        if local:
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Invalid Komodo stack name.")
            if not local.isdisjoint((project.strip().casefold(), name.strip().casefold())):
                check_local_owner(servers, owner, config, info)
        if project not in projects or config.get("server_id") != owner:
            continue
        identity = row.get("_id")
        identifier = identity.get("$oid") if isinstance(identity, dict) else None
        if (project in sources or not isinstance(identifier, str) or not MONGO_ID.fullmatch(identifier)
                or identifier in seen or info.get("server_id") not in (None, "", owner)
                or str(info.get("server_name") or host).casefold() != host.casefold()
                or any(config.get(key) for key in ("repo", "linked_repo", "files_on_host", "swarm_id"))):
            raise ValueError(f"Verify ownership and the inline source of the Komodo project {project} on {host}.")
        seen.add(identifier)
        sources[project] = config.get("file_contents")
    if set(sources) != set(projects):
        raise ValueError(f"Missing Komodo recovery projects on {host}: " + ", ".join(sorted(set(projects) - sources.keys())))
    return sources


@dataclass
class Snapshots:
    report: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict, repr=False)
    blocked: bool = False
    commit: Callable[[], None] | None = None

    def request(self, apply):
        return {project: {"previous": self.report[project]["approved_sha256"],
                          "compose": source if apply else None} for project, source in self.sources.items()}


def plan_snapshots(device, catalog, approvals, *, api=None, local_projects=()):
    external = catalog.get(EXTERNAL_ROLE, {})
    projects = external.get("snapshots", ())
    accepted = {}
    for value in approvals:
        project, _, digest = value.partition("=")
        if project not in projects or project in accepted or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Approve each reviewed Komodo snapshot once using PROJECT=SHA256.")
        accepted[project] = digest
    plan = Snapshots()
    if not projects and not local_projects:
        return plan

    plan.sources = sources_for(device["name"], projects, api=api, local_projects=local_projects)
    changes = {}
    for project, raw in plan.sources.items():
        previous = external["projects"][project]
        digest = checked_digest(raw, project, external["services"][project])
        if project in accepted and accepted[project] != digest:
            raise ValueError(f"Komodo snapshot approval does not match {project}. Preview the current source.")
        status = "verified"
        if digest != previous:
            if project in accepted:
                changes[project] = (previous, digest)
                status = "approved"
            else:
                plan.blocked = True
                status = "approval-required"
        plan.report[project] = {"approved_sha256": previous, "source_sha256": digest, "status": status}
    if changes and not plan.blocked:
        plan.commit = review_update(device, changes)
        for project, (_, new) in changes.items():
            external["projects"][project] = new
    return plan
