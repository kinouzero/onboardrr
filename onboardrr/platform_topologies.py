"""Generate host-local Compose projects for replicated platform services."""

import json
import shlex
from pathlib import Path

from . import ssh
from .compose_templates import load_template
from .http_json import HttpStatusError, HttpTransportError
from .inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from .kuma import kuma_tcp_values
from .linux import PROVISIONING
from .pangolin_network import destination_ipv4
from .platform_stacks import (
    REQUIRED_VARIABLE,
    pangolin_published_ports,
    platform_compose,
)
from .recovery_reviews import protect_reviewed_projects
from .storage import device_lock
from .validation import require_type

# Role, editable template, existing Compose project, and local activation policy.
# Existing roles keep project names stable so restores can reuse their containers and storage.
TOPOLOGIES = {
    "openbao-raft": ("openbao", "OpenBao Raft member", (("openbao-raft", "openbao-raft"),)),
    "openbao-snapshot": ("openbao", "OpenBao encrypted Raft snapshots",
                         (("openbao-snapshot", "openbao-snapshot"),)),
    "authentik-ha": ("authentik", "Authentik replicated application and database",
                     (("authentik-ha", "{host}-authentik"),)),
    "authentik-logical-primary": ("authentik", "Authentik primary with restricted SQL and encrypted backups",
                                  (("authentik", "authentik"),)),
    "authentik-logical-publisher": ("authentik", "Authentik logical PostgreSQL publisher relay",
                                   (("authentik-logical-publisher", "{host}-authentik-replication"),)),
    "authentik-logical-replica": ("authentik", "Authentik logical PostgreSQL replica",
                                  (("authentik-logical-replica", "{host}-authentik-replica"),)),
    "authentik-logical-standby": ("authentik", "Authentik parked application for a logical replica",
                                  (("authentik-ha", "{host}-authentik-standby"),)),
    "authentik-writer": ("authentik", "Authentik quorum-controlled PostgreSQL relay",
                         (("authentik-writer", "{host}-authentik-writer"),)),
    "authentik-quorum": ("authentik", "Authentik quorum voter",
                         (("authentik-quorum", "{host}-authentik-quorum"),)),
    "komodo-standby": ("komodo", "Komodo FerretDB recovery standby",
                       (("komodo-standby", "komodo-standby"),)),
    "komodo-standby-oidc": ("komodo", "Komodo recovery standby with internal OIDC access",
                            (("komodo-standby", "komodo-standby"),)),
    "komodo-recovery-publish": ("komodo", "Komodo encrypted recovery publisher",
                                (("komodo-recovery-publish", "komodo-recovery-publish"),)),
    "komodo-recovery-receive": ("komodo", "Komodo encrypted recovery receiver",
                                (("komodo-recovery-receive", "komodo-recovery-receive"),)),
    "pangolin-primary": ("pangolin", "Pangolin ingress and logical publisher",
                         (("pangolin-primary-db", "{host}-pangolin-recovery"),
                          ("pangolin-primary-relay", "{host}-pangolin-ha"),
                          ("pangolin-primary", "pangolin"))),
    "pangolin-replica": ("pangolin", "Pangolin logical subscriber and SQL relay",
                         (("pangolin-replica", "{host}-pangolin-ha"),)),
    "pangolin-standby": ("pangolin", "Pangolin recovery ingress",
                         (("pangolin-standby", "{host}-pangolin-recovery"),)),
    "failover-quorum": ("pangolin", "Critical services failover quorum voter",
                        (("failover-quorum", "{host}-failover-quorum"),)),
    "platform-handoff": ("pangolin", "Authentik and Komodo handoff after verified isolation",
                         (("platform-handoff", "{host}-platform-handoff"),)),
}
PG18_TOPOLOGIES = {
    f"{role}-pg18": role for role in (
        "authentik-logical-primary", "authentik-logical-replica", "authentik-logical-standby",
        "pangolin-primary", "pangolin-replica",
    )
}
for pg18_role, base_role in PG18_TOPOLOGIES.items():
    family, label, base_projects = TOPOLOGIES[base_role]
    TOPOLOGIES[pg18_role] = (family, f"{label} (PostgreSQL 18, stage only)",
                           tuple((template, f"{project}-pg18") for template, project in base_projects))

TOPOLOGY_PROFILES = (PROFILE, SERVER_PROFILE)
PARKED_TOPOLOGIES = {"authentik-logical-standby", "komodo-standby", "komodo-standby-oidc", "pangolin-standby",
                     *PG18_TOPOLOGIES}
ASSETS = {
    "authentik-logical-publisher": ("authentik-logical-publisher.cfg",),
    "authentik-logical-replica": ("authentik-replica-hba.cfg",),
    "authentik-writer": ("authentik-writer.cfg",),
    "komodo-standby": ("komodo-standby-socket.cfg",),
    "komodo-standby-oidc": ("komodo-standby-socket.cfg", "komodo-standby-oidc.cfg"),
    "pangolin-primary": ("pangolin-primary-relay.cfg",),
    "pangolin-replica": ("pangolin-logical-relay.cfg",),
}
AUTHENTIK_PG18_IMAGE = "postgres:18.7-bookworm@sha256:d61945156bb80d74caf2b77220d826eca2c1bc4e28fc8d9a4b3b7addd490ad3d"
PANGOLIN_PG18_IMAGE = ("docker.io/timescale/timescaledb-ha:pg18.7-ts2.32.3-oss@"
                      "sha256:8705aff51d262935f254d4cc302eff7ab04b1c0ad212123bffb3c2e3381c2a19")
AUTHENTIK_PG18_PRIMARY_ROOT = "${AUTHENTIK_PRIMARY_PG18_ROOT:?Set the separate Authentik PostgreSQL 18 primary root}"
AUTHENTIK_PG18_REPLICA_ROOT = ("${AUTHENTIK_LOGICAL_REPLICA_PG18_ROOT:?"
                               "Set the separate Authentik PostgreSQL 18 replica root}")
AUTHENTIK_PG18_DATA = "/var/lib/postgresql/18/docker"
# Zero's PostgreSQL forwarding filter matches Docker container names, not Compose aliases.
ZERO_PG18_CONTAINER_NAMES = {
    "authentik": ("authentik-snapshot", "authentik-authentik-snapshot-1"),
    "pangolin-primary-db": ("postgres-recovery", "zero-pangolin-recovery-postgres-recovery-1"),
    "pangolin-primary-relay": ("pangolin-sql", "zero-pangolin-ha-pangolin-sql-1"),
}


def topology_profiles(role):
    if role == "failover-quorum":
        return (*TOPOLOGY_PROFILES, NAS_PROFILE)
    return TOPOLOGY_PROFILES


def logical_authentik_primary(model):
    """Keep the original project and database mounts when adopting an enrolled primary."""
    services = model["services"]
    services.update(load_template("authentik-snapshot")["services"])
    database = services["authentik-postgres"]
    database["image"] = "postgres:16.16-bookworm"
    database["labels"]["wud.tag.include"] = "16-bookworm"
    # The enrolled PostgreSQL 16 cluster predates the versioned data layout.
    database["volumes"] = [
        mount + "/data" if isinstance(mount, str) and mount.endswith(":/var/lib/postgresql") else mount
        for mount in database["volumes"]
    ]
    image = load_template("authentik-ha")["services"]["authentik-origin-server"]["image"]
    for name in ("authentik-server", "authentik-worker"):
        service = services[name]
        service["image"] = image
        service.pop("ports", None)
        service["environment"].update(
            AUTHENTIK_POSTGRESQL__HOST="authentik-writer",
            AUTHENTIK_POSTGRESQL__NAME="${AUTHENTIK_PRIMARY_DATABASE:?Set the enrolled database name}",
            AUTHENTIK_POSTGRESQL__PASSWORD="file:///run/authentik-writer/db-password",
            AUTHENTIK_POSTGRESQL__SSLMODE="verify-full",
            AUTHENTIK_POSTGRESQL__SSLROOTCERT="/run/authentik-writer/server.crt",
            AUTHENTIK_POSTGRESQL__USER="authentik_app",
        )
        service["volumes"] = [
            "${HOME}/.config/docker/authentik/writer:/run/authentik-writer:ro",
            "${AUTHENTIK_PRIMARY_ASSETS:?Set the active asset root}/media:/media",
            "${AUTHENTIK_PRIMARY_ASSETS:?Set the active asset root}/custom-templates:/templates",
            "/etc/localtime:/etc/localtime:ro",
        ]
    return {"networks": model["networks"], "services": services}


def logical_authentik_application(model):
    """Reuse the pinned application services without the legacy Patroni path."""
    services = {key: model["services"][key] for key in ("authentik-origin-server", "authentik-origin-worker")}
    for service in services.values():
        env = service["environment"]
        env.pop("AUTHENTIK_POSTGRESQL__SSLROOTCERT")
        env.update(AUTHENTIK_POSTGRESQL__HOST="/run/authentik-sql",
                   AUTHENTIK_POSTGRESQL__PASSWORD="file:///recovery/armed",
                   AUTHENTIK_POSTGRESQL__SSLMODE="disable",
                   AUTHENTIK_POSTGRESQL__USER="authentik_app")
        # Never pass the former Patroni password to a logical standby.
        assets = "${AUTH_ORIGIN_ROOT:?Set the Authentik asset root}"
        files = sorted({value.removeprefix("file://") for value in env.values()
                        if isinstance(value, str) and value.startswith("file:///run/authentik/")})
        service["volumes"] = [mount for mount in service["volumes"] if mount["target"] != "/run/authentik"]
        for mount in service["volumes"]:
            mount["source"] = mount["source"].replace("${AUTH_ORIGIN_ROOT}", assets)
        for source, target in (
            *((f"{assets}/runtime/application/{path.rsplit('/', 1)[1]}", path) for path in files),
            ("${AUTHENTIK_LOGICAL_REPLICA_ROOT:?Set the logical replica root}/socket", "/run/authentik-sql"),
            ("/run/onboardrr-authentik/armed", "/recovery/armed"),
        ):
            service["volumes"].append({"bind": {"create_host_path": False}, "read_only": True,
                                       "source": source, "target": target, "type": "bind"})
    return {"networks": model["networks"], "services": services}


def opt_in_postgres18(model, role, template):
    """Use restored PostgreSQL 18 data under a separately named staged project."""
    services = model["services"]
    if role == "authentik-logical-standby":
        for service in services.values():
            for mount in service["volumes"]:
                if mount["target"] == "/run/authentik-sql":
                    mount["source"] = f"{AUTHENTIK_PG18_REPLICA_ROOT}/socket"
        return

    if role in {"authentik-logical-primary", "authentik-logical-replica"}:
        if role == "authentik-logical-primary":
            database = services["authentik-postgres"]
            database["command"] = ["postgres", "-c", "wal_level=logical"]
            database["volumes"] = [
                {"bind": {"create_host_path": False}, "source": f"{AUTHENTIK_PG18_PRIMARY_ROOT}/database",
                 "target": "/var/lib/postgresql", "type": "bind"},
                *[mount for mount in database["volumes"] if not mount.endswith(":/var/lib/postgresql/data")],
            ]
            backup = services["authentik-snapshot"]
            backup["image"] = AUTHENTIK_PG18_IMAGE
            backup["command"][-1] = (
                "apt-get update -qq\n"
                "DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends age python3\n"
                "exec gosu 1000:1000 python3 -I -B /app/backup.py --schedule\n"
            )
            backup["healthcheck"]["test"][1] = "gosu"
            backup["tmpfs"] = ["/var/lib/postgresql:rw,nosuid,nodev,size=16m"]
            recovery = f"${{AUTHENTIK_PRIMARY_PG18_SNAPSHOT_DIR:-{AUTHENTIK_PG18_PRIMARY_ROOT}/snapshot-recovery}}"
            backup["volumes"] = [
                {"bind": {"create_host_path": False}, "source": recovery, "target": "/recovery", "type": "bind"}
                if mount.endswith(":/recovery") else mount
                for mount in backup["volumes"]
            ]
        else:
            database = services["authentik-replica"]
            for mount in database["volumes"]:
                if mount["target"] == "/var/lib/postgresql/data":
                    mount["target"] = "/var/lib/postgresql"
                if mount["source"].startswith("${AUTHENTIK_LOGICAL_REPLICA_ROOT:"):
                    mount["source"] = AUTHENTIK_PG18_REPLICA_ROOT + mount["source"].split("}", 1)[1]
        database["image"] = AUTHENTIK_PG18_IMAGE
        database["environment"]["PGDATA"] = AUTHENTIK_PG18_DATA
        database["labels"]["wud.watch"] = "false"
        database["labels"].pop("wud.tag.include", None)
        database["entrypoint"] = [
            "/bin/sh", "-ec",
            'test "$$(cat "$$PGDATA/PG_VERSION")" = 18\nexec /usr/local/bin/docker-entrypoint.sh "$$@"\n',
            "postgres-pg18",
        ]
        return

    if template == "pangolin-primary-db":
        database = services["postgres-recovery"]
        version_file = '"$$data_dir/PG_VERSION"'
        model["volumes"]["postgres-recovery"]["name"] = (
            "${PANGOLIN_WRITER_PG18_VOLUME:?Set the separate restored PostgreSQL 18 primary volume}"
        )
    elif template == "pangolin-replica":
        database = services["postgres-logical"]
        version_file = "/home/postgres/pgdata/pgdata/PG_VERSION"
        for mount in database["volumes"]:
            if mount["target"] == "/home/postgres/pgdata":
                mount["source"] = ("${PANGOLIN_REPLICA_PG18_ROOT:?Set the separate PostgreSQL 18 replica root}"
                                   "/logical-postgres")
    else:
        return

    startup = database["entrypoint"][-1].replace(f"test -s {version_file}", "", 1)
    database["image"] = PANGOLIN_PG18_IMAGE
    database["entrypoint"][-1] = (
        'test "$$(cat /home/postgres/pgdata/pgdata/PG_VERSION)" = 18\n'
        + startup.replace("/usr/lib/postgresql/17/bin/", "/usr/lib/postgresql/18/bin/")
    )
    database["healthcheck"]["test"][1] = "/usr/lib/postgresql/18/bin/pg_isready"


def preserve_zero_pg18_endpoints(model, template):
    if template in ZERO_PG18_CONTAINER_NAMES:
        service, name = ZERO_PG18_CONTAINER_NAMES[template]
        model["services"][service]["container_name"] = name
    if template == "pangolin-primary":
        pangolin = model["services"]["pangolin"]
        wrapper = "/usr/local/lib/pangolin/startup.cjs"
        pangolin["command"] = ["npm", "run", "start"]
        pangolin["entrypoint"] = ["node", wrapper, "/usr/local/bin/docker-entrypoint.sh"]
        pangolin["volumes"].append({
            "bind": {"create_host_path": False},
            "read_only": True,
            "source": "${PANGOLIN_PG18_STARTUP_FILE:-${HOME}/.config/docker/pangolin/startup.cjs}",
            "target": wrapper,
            "type": "bind",
        })


def enable_standby_oidc(model):
    """Keep the internal Core network isolated and proxy only the configured issuer."""
    services = model["services"]
    services["standby-oidc"] = load_template("komodo-standby-oidc")["services"]["standby-oidc"]
    core = services["core"]
    core.setdefault("depends_on", {})["standby-oidc"] = {"condition": "service_healthy"}
    host = "${KOMODO_STANDBY_AUTH_HOST:?Set the Authentik hostname}"
    gateway = "${KOMODO_STANDBY_GATEWAY:?Set the internal bridge gateway}"
    core["extra_hosts"] = [f"{host}={gateway}"]
    core["environment"].update(
        KOMODO_HOST="${KOMODO_STANDBY_URL:?Set the public Komodo URL}",
        KOMODO_OIDC_CLIENT_ID_FILE="/run/recovery/oidc-client-id",
        KOMODO_OIDC_CLIENT_SECRET_FILE="/run/recovery/oidc-client-secret",
        KOMODO_OIDC_ENABLED="true",
        KOMODO_OIDC_PROVIDER=f"https://{host}/application/o/komodo/",
    )
    for name in ("oidc-client-id", "oidc-client-secret"):
        root = "${KOMODO_STANDBY_ROOT:?Set the standby root}"
        core["volumes"].append({"bind": {"create_host_path": False}, "read_only": True,
                                "source": f"{root}/bootstrap/{name}",
                                "target": f"/run/recovery/{name}", "type": "bind"})


def topology_payload(device, family, topology, *, apply=False, adopt=False, stage_only=False):
    if topology not in TOPOLOGIES or TOPOLOGIES[topology][0] != family:
        raise ValueError(f"Select a deployment topology for {family}.")
    if device["profile"] not in topology_profiles(topology):
        raise ValueError("This platform topology is unavailable for the selected device profile.")
    if topology in PG18_TOPOLOGIES and adopt:
        raise ValueError("Stage PostgreSQL 18 in separate projects before planning a migration.")
    base = PG18_TOPOLOGIES.get(topology, topology)
    host = device["name"]
    projects = []
    for template, name_pattern in TOPOLOGIES[topology][2]:
        name = name_pattern.format(host=host)
        model = load_template(template)
        if base == "authentik-logical-primary":
            model = logical_authentik_primary(model)
        if base == "authentik-logical-standby":
            model = logical_authentik_application(model)
        if topology == "komodo-standby-oidc":
            enable_standby_oidc(model)
        if topology in PG18_TOPOLOGIES:
            opt_in_postgres18(model, base, template)
            if host == "zero":
                preserve_zero_pg18_endpoints(model, template)
        model["name"] = name
        for service in model["services"].values():
            if "build" in service or not service.get("image"):
                raise ValueError(f"{template}.yml must use prebuilt upstream images.")
            labels = service.setdefault("labels", {})
            labels["komodo.skip"] = ""
            if "kuma.__docker" in labels:
                labels["kuma.__docker"] = '"${HOSTNAME}", "${HOST_IP}"'
            if topology in PARKED_TOPOLOGIES:
                service["profiles"] = ["recovery"]
                service["restart"] = "no"
        if template == "pangolin-primary":
            pangolin_published_ports(model["services"]["pangolin-gerbil"])
        contents = platform_compose(model, preserve_restart=topology in PARKED_TOPOLOGIES)
        projects.append({"name": name, "compose": contents, "services": sorted(model["services"]),
                         "required": sorted(set(REQUIRED_VARIABLE.findall(contents)))})
    return {"name": host, "profile": device["profile"], "stack": family, "topology": topology, "projects": projects,
            "assets": {name: (PROVISIONING / "templates/platform" / name).read_text()
                       for name in ASSETS.get(base, ())},
            "apply": apply, "adopt": adopt,
            "stage_only": stage_only or topology in PARKED_TOPOLOGIES}


def registered_projects(client, host, projects):
    expected = {name.casefold() for project in projects for name in (project["name"], f"{host}-{project['name']}")}
    # A stack may override its Compose project name. Resolve all candidate server IDs in one read.
    rows = require_type(client._request("/read", "ListFullStacks", {"limit": 0}), list, "Invalid Komodo stack list.")
    registered = []
    servers = None
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].strip():
            raise ValueError("Invalid Komodo stack.")
        if row.get("template") is True:
            continue
        config = require_type(row.get("config", {}), dict, "Invalid Komodo stack metadata.")
        info = require_type(row.get("info", {}), dict, "Invalid Komodo stack metadata.")
        project = config.get("project_name")
        if project is None or project == "":
            project = row["name"]
        if not isinstance(project, str) or not project.strip():
            raise ValueError("Invalid Komodo project name.")
        if expected.isdisjoint((row["name"].strip().casefold(), project.strip().casefold())):
            continue
        owner = info.get("server_name")
        identifiers = [data["server_id"] for data in (config, info) if data.get("server_id") not in (None, "")]
        if any(not isinstance(item, str) or not item.strip() for item in identifiers) or len(set(identifiers)) > 1:
            raise ValueError("Ambiguous Komodo server.")
        if identifiers:
            identifier = identifiers[0]
            if servers is None:
                servers = require_type(client._request("/read", "ListServers", {"limit": 0}), list,
                                       "Invalid Komodo server list.")
            matches = [item.get("name") for item in servers if isinstance(item, dict) and item.get("id") == identifier]
            if len(matches) != 1 or (owner and matches[0] != owner):
                raise ValueError("Ambiguous Komodo server.")
            owner = matches[0]
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Missing Komodo server.")
        if owner.strip().casefold() == host.casefold():
            registered.append(row["name"])
    return sorted(registered)


def watchdog_report(payload):
    report = json.loads(payload)
    if isinstance(report, dict) and report.get("ready") is True:
        report.setdefault("blockers", [])
    if (not isinstance(report, dict) or type(report.get("ready")) is not bool
            or not isinstance(report.get("blockers"), list)
            or not all(isinstance(item, str) for item in report["blockers"])
            or (report["ready"] and (report["blockers"] or report.get("pending")))):
        raise ValueError("The host returned an invalid hardware watchdog report.")
    return report


def prepare_watchdog(client, password_provider):
    source = (ssh.REMOTE / "patroni_watchdog.py").read_text()
    invocation = f"python3 -c {shlex.quote(source)} --apply"
    status, user = ssh.command(client, "id -u")
    if status:
        raise ValueError("Could not check the operator account for watchdog preparation.")
    password = b""
    if user.strip() != b"0":
        if ssh.command(client, "sudo -n -- true")[0] == 0:
            invocation = "sudo -n -- " + invocation
        else:
            supplied = password_provider()
            if supplied is None:
                raise ValueError("Watchdog preparation requires sudo. Use --ask-become-pass if needed.")
            invocation = "sudo -S -k -p '' -- " + invocation
            password = (supplied + "\n").encode()
    status, result = ssh.command(client, invocation, password, timeout=160)
    if status:
        raise ValueError("Could not prepare the hardware watchdog over SSH. Verify sudo access.")
    return watchdog_report(result)


def run_topology(client, request, password_provider):
    def deploy(payload):
        response = json.loads(ssh.script(client, "platform_stack.py", json.dumps(payload).encode(),
                                         timeout=900, entware=payload.get("profile") == NAS_PROFILE))
        invalid = "The host returned an invalid platform topology report."
        if not isinstance(response, dict) or not response:
            raise ValueError(invalid)
        if "error" in response:
            detail = response["error"]
            raise ValueError(detail if isinstance(detail, str) and detail else invalid)
        blockers = response.get("blockers")
        if (not isinstance(blockers, list) or not all(isinstance(item, str) for item in blockers)
                or response.get("device") != payload["name"]
                or response.get("stack") != payload["stack"]
                or response.get("topology") != payload["topology"]):
            raise ValueError(invalid)
        expected = "preview"
        if payload["apply"]:
            expected = "staged" if payload["stage_only"] else "running"
        allowed = ("preview", "blocked", "incomplete") if blockers else (expected,)
        if response.get("status") not in allowed:
            raise ValueError("The host returned an invalid platform topology status for this operation.")
        return response

    if request["topology"] != "authentik-ha":
        return deploy(request)
    watchdog = watchdog_report(ssh.script(client, "patroni_watchdog.py", b"", timeout=25))
    if request["stage_only"]:
        return {**deploy(request), "watchdog": watchdog}
    active_apply = request["apply"]
    if watchdog["ready"]:
        return {**deploy(request), "watchdog": watchdog}

    preview = deploy({**request, "apply": False})
    if watchdog["blockers"]:
        return {**preview, "status": "blocked", "watchdog": watchdog,
                "blockers": [*preview["blockers"], *watchdog["blockers"]]}
    if not active_apply or preview["blockers"]:
        return {**preview, "watchdog": watchdog}
    watchdog = prepare_watchdog(client, password_provider)
    if not watchdog["ready"]:
        return {**preview, "status": "blocked", "watchdog": watchdog,
                "blockers": watchdog["blockers"] or ["The hardware watchdog is unavailable to Patroni."]}
    return {**deploy(request), "watchdog": watchdog}


def _topology_ownership(request, komodo_client, offline_recovery):
    def blocked(reason, ownership="unknown"):
        return {"device": request["name"], "topology": request["topology"], "status": "blocked",
                "komodo_ownership": ownership, "blockers": [reason]}

    try:
        registered = registered_projects(komodo_client(), request["name"], request["projects"]) if komodo_client else None
    except (HttpTransportError, HttpStatusError) as error:
        if isinstance(error, HttpStatusError) and error.status not in (408, 502, 503, 504):
            return blocked(f"Komodo ownership check failed with HTTP {error.status}. Verify controller access.")
        registered = None
    except ValueError:
        return blocked("Cannot verify Komodo ownership. Check credentials and stack and server metadata.")
    if registered:
        return blocked("Release the Komodo registrations before local deployment: " + ", ".join(registered) + ".", "managed")
    if registered is None:
        if request["adopt"]:
            return blocked("Verify that the existing critical projects have been released from Komodo before adopting them.")
        if request["apply"] and not request["stage_only"] and not offline_recovery:
            return blocked("Komodo ownership is unknown. Restore access or explicitly use --offline-recovery after checking the previous manager.")
    return {"komodo_ownership": "unknown" if registered is None else "clear"}


def install_topology(database, device, family, topology, public_key, known_hosts, *, apply, adopt, stage_only,
                     prepare_agent=None, komodo_client=None, password_provider=lambda: None, offline_recovery=False):
    if offline_recovery and adopt:
        raise ValueError("Offline recovery cannot adopt a project. Verify ownership with Komodo first.")
    request = topology_payload(device, family, topology, apply=apply, adopt=adopt, stage_only=stage_only)
    protect_reviewed_projects(device, request["projects"], topology)
    ownership = _topology_ownership(request, komodo_client, offline_recovery)
    if ownership.get("blockers"):
        return ownership
    try:
        request["kuma_tcp"] = kuma_tcp_values(device)
    except (HttpTransportError, HttpStatusError) as error:
        if isinstance(error, HttpStatusError) and error.status not in (502, 503, 504):
            raise
        # A restore can start with the local cache while the central secret store is offline.
        request["kuma_tcp"] = {"HOST_IP": destination_ipv4(device, None)}
    key = ssh.load_public_key(Path(public_key).expanduser())

    def run():
        with (
            device_lock(database, device),
            ssh.agent_identity(key) as identity,
            ssh.connect(device, known_hosts, key=identity) as client,
        ):
            result = run_topology(client, request, password_provider)
            if result.get("blockers"):
                return result
            if apply and topology not in PG18_TOPOLOGIES:
                from .zerobyte import sync_if_available

                result["zerobyte"] = sync_if_available(device, client, database=database, identity=identity,
                                                         known_hosts=known_hosts)
            return result

    response = run()
    if apply and not stage_only and prepare_agent and topology not in PARKED_TOPOLOGIES | {"openbao-raft"} and any(
        blocker.startswith("The OpenBao Compose environment needs:") for blocker in response.get("blockers", ())
    ):
        prepare_agent()
        # Agent preparation runs outside the deployment lock and can outlast the first ownership check.
        ownership = _topology_ownership(request, komodo_client, offline_recovery)
        if ownership.get("blockers"):
            return ownership
        response = run()
    response.update(ownership)
    if response["komodo_ownership"] == "unknown":
        warning = "Komodo ownership is unknown."
        if not request["stage_only"] and not offline_recovery:
            response.setdefault("blockers", []).append(warning + " Verify ownership before starting services or use --offline-recovery.")
        else:
            response.setdefault("warnings", []).append(warning + " Verify the previous manager before resuming normal operation.")
    return response
