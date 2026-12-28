"""Register critical host files with Zerobyte when a backup source is available."""

import hashlib
import ipaddress
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

from . import ssh
from .http_json import HttpStatusError, JsonService
from .inventory import NAS_PROFILE, Inventory
from .komodo_snapshots import plan_snapshots, sources_for
from .primary_storage import storage_endpoint
from .recovery_reviews import EXTERNAL_ROLE, apply_reviews
from .secrets import configured_openbao, stored_host_ipv4
from .storage import device_lock
from .validation import require_type

# A Compose manifest can be recovered independently of the service's state.
# Keep the second part of the restore procedure explicit for each role.
SEPARATE_RECOVERY = {
    "openbao-raft": "Raft snapshot, node configuration, TLS and separately held seal material",
    "openbao-snapshot": "Encrypted Raft snapshots, snapshot worker, AppRole and offline decryption key",
    "authentik-ha": "PostgreSQL backup and WAL, media, templates, Patroni configuration, etcd and TLS",
    "authentik-logical-primary": "Encrypted database and asset backups, writer credentials and TLS",
    "authentik-logical-primary-pg18": "Verified PostgreSQL 18 restore, encrypted database and asset backups, writer credentials and TLS",
    "authentik-logical-publisher": "Publisher access rules, TLS and source database backup",
    "authentik-logical-replica": "Database backup, replication subscription and credentials",
    "authentik-logical-replica-pg18": "Verified PostgreSQL 18 restore, replication subscription and credentials",
    "authentik-logical-standby": "Application credentials, media, templates and logical replica",
    "authentik-logical-standby-pg18": "Application credentials, media, templates and verified PostgreSQL 18 replica socket",
    "authentik-writer": "Admission controller, enrollment and quorum credentials",
    "authentik-quorum": "etcd recovery, TLS and OpenBao Agent enrollment",
    "komodo-standby": "Verified recovery kit, bootstrap credentials, keys, admission and ingress",
    "komodo-standby-oidc": "Verified recovery kit, bootstrap and OIDC credentials, keys, admission and ingress",
    "komodo-recovery-publish": "Recovery worker, recipient settings and confirmed delivery of the encrypted kit",
    "komodo-recovery-receive": "Encrypted recovery kit, offline decryption key, receiver settings and TLS",
    "pangolin-primary": "Database backup, application and Gerbil configuration, Traefik certificates and TLS",
    "pangolin-primary-pg18": "Verified PostgreSQL 18 restore, application and Gerbil configuration, Traefik certificates and TLS",
    "pangolin-replica": "Database backup, subscription, access rules and TLS",
    "pangolin-replica-pg18": "Verified PostgreSQL 18 restore, subscription, access rules and TLS",
    "pangolin-standby": "Verified standby generation, application, Gerbil, Traefik and TLS",
    "failover-quorum": "etcd recovery, member identity and TLS",
    "platform-handoff": "Reviewed controller, independently provisioned SSH, TLS and quorum identities",
}


def recovery_catalog(device):
    """Send only public names and checksums of approved unrendered definitions."""
    from .platform_topologies import TOPOLOGIES, topology_payload, topology_profiles

    def digest(contents):
        return hashlib.sha256(contents.encode()).hexdigest()

    catalog = {}
    for role, (family, _, _) in TOPOLOGIES.items():
        if device["profile"] not in topology_profiles(role):
            continue
        definition = topology_payload(device, family, role)
        catalog[role] = {
            "projects": {project["name"]: digest(project["compose"]) for project in definition["projects"]},
            "services": {project["name"]: project["services"] for project in definition["projects"]},
            "assets": {name: digest(contents) for name, contents in definition["assets"].items()},
        }
    if device.get("id"):
        apply_reviews(device, catalog)
    return catalog


def optional_record(mount, path, *fields):
    bao = configured_openbao(mount=mount)
    if bao is None:
        return {}
    try:
        return bao.fields_with_version(path, *fields)[0]
    except HttpStatusError as error:
        if error.status == 404:
            return {}
        raise


def configuration():
    return optional_record("services", "zerobyte/onboardrr", "url", "api_key", "local_host",
                           "local_mount", "repository", "cron", "sftp_hosts")


class Zerobyte:
    def __init__(self, url, token):
        if not isinstance(url, str) or not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError("Set url and api_key in services/zerobyte/onboardrr.")
        self.http = JsonService("Zerobyte", url)
        self.headers = {"x-api-key": token, "Content-Type": "application/json"}

    def request(self, method, resource, data=None, *, object_response=False):
        result = self.http.request(method, f"/api/v1/{resource}", operation=f"{method} {resource}",
                                   headers=self.headers, data=data)
        expected = list if method == "GET" and not object_response else dict
        if not isinstance(result, expected) or (isinstance(result, list) and
                                               not all(isinstance(row, dict) for row in result)):
            raise ValueError(f"Zerobyte returned an invalid {resource} response.")
        if resource == "volumes":
            volumes = result if isinstance(result, list) else [result]
            if any(row.get("config") is not None and not isinstance(row["config"], dict) for row in volumes):
                raise ValueError("Zerobyte returned an invalid volume configuration.")
        return result


def backup_path(value):
    path = PurePosixPath(value) if isinstance(value, str) else None
    if path is None or path.anchor != "/" or path == path.parent or ".." in path.parts:
        raise ValueError("Use an absolute, dedicated Zerobyte backup path.")
    return path


def device_source(device, settings, export):
    path = backup_path(export["path"])
    if device["name"] == settings.get("local_host"):
        return {"backend": "directory", "path": str(backup_path(settings.get("local_mount")) / path.parent.name / path.name)}
    mapping = require_type(settings.get("sftp_hosts", {}), dict,
                           "Set sftp_hosts to an object keyed by inventory host name.")
    record = mapping.get(device["name"])
    if record is None:
        return None
    require_type(record, dict, "Configure a dedicated read-only SFTP account and its verified host key in OpenBao.")
    host = record.get("host") or stored_host_ipv4(device["name"])
    fields = {key: record.get(key) for key in ("username", "privateKey", "knownHosts")}
    if (not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", host)
            or not all(isinstance(value, str) and value.strip() for value in fields.values())):
        raise ValueError("Configure a dedicated read-only SFTP account and its verified host key in OpenBao.")
    port = record.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Use a valid Zerobyte SFTP port.")
    return {"backend": "sftp", "path": str(backup_path(record.get("path", str(path)))), "host": host, "port": port,
            **fields, "readOnly": True, "skipHostKeyCheck": False}


def short_id(resource):
    value = resource.get("shortId")
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("Zerobyte returned an invalid resource identifier.")
    return value


def one(rows, name):
    matches = [row for row in rows if row.get("name") == name]
    if len(matches) > 1:
        raise ValueError(f"Zerobyte has multiple resources named {name}.")
    return matches[0] if matches else None


def covers_archive(job, path):
    # Literal unrelated exclusions can coexist with the staging directory.
    exclusions = job.get("excludePatterns") or []
    return (isinstance(exclusions, list)
            and not any(job.get(key) for key in ("excludeIfPresent", "includePaths", "includePatterns", "customResticParams"))
            and all(pattern == ".critical.tar.*" or isinstance(pattern, str) and re.fullmatch(r"[a-zA-Z0-9@._/-]+", pattern)
                    and not {*path.parts, "critical.tar"}.intersection(PurePosixPath(pattern).parts)
                    and not pattern.startswith("/") for pattern in exclusions))


def existing_schedule(volumes, jobs, export, device, source, *, address):
    """Reuse a whole-directory job when it clearly includes the export."""
    for volume in volumes:
        config = volume.get("config") or {}
        if type(volume.get("id")) is not int or volume.get("sourceKind") != "managed" or not config.get("path"):
            continue
        try:
            parent = backup_path(config["path"])
        except ValueError:
            continue
        if config.get("backend") == "directory" and source and source["backend"] == "directory":
            path = backup_path(source["path"])
        elif (config.get("backend") == "sftp"
              and isinstance(config.get("host"), str) and config["host"]
              and config["host"] in {device["host"], address}
              and config.get("skipHostKeyCheck") is False
              and (config.get("port") or 22) == device["ssh_port"]):
            path = backup_path(export["path"])
        else:
            continue
        if parent != path and parent not in path.parents:
            continue
        for job in jobs:
            if (job.get("volumeId") == volume.get("id") and job.get("enabled") is True and
                    covers_archive(job, path)):
                return job
    return None


def snapshot_mount(volume):
    if volume["config"]["backend"] == "directory":
        return volume["config"]["path"]
    return f"/var/lib/zerobyte/volumes/{short_id(volume)}/_data"


def schedule_snapshots(api, repository, job, volume, *, exclusive=True):
    """Only read-only inspection can accept additional tags of unknown ownership."""
    job_id = short_id(job)
    mount = snapshot_mount(volume)
    resource = f"repositories/{short_id(repository)}/snapshots"
    rows = api.request("GET", f"{resource}?{urlencode({'backupId': job_id})}")
    for row in rows:
        identifier = row.get("short_id", "")
        tags = row.get("tags")
        if (not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{8,64}", identifier)
                or row.get("paths") != [mount] or not isinstance(tags, list) or job_id not in tags
                or (exclusive and tags != [job_id])):
            raise ValueError("Zerobyte returned a snapshot outside the dedicated archive source.")
    return rows


def inspect_snapshot(api, repository, job, volume, path, result):
    """Report archive presence and restore history independently. Never initiate a restore."""
    result["snapshot_archive"] = {"status": "unverified"}
    result["snapshot_restore"] = {"status": "unverified"}
    try:
        rows = schedule_snapshots(api, repository, job, volume, exclusive=False)
        if not rows:
            result["snapshot_archive"] = {"status": "no-snapshots"}
            result.setdefault("warnings", []).append("Zerobyte has no snapshot for this schedule yet.")
            return
        if any(type(row.get("time")) is not int or row["time"] <= 0 for row in rows):
            raise ValueError("Invalid snapshot time.")
        latest = max(rows, key=lambda row: row["time"])
        identifier = latest["short_id"]
        repo = short_id(repository)
        relative = backup_path(path).relative_to(backup_path(volume["config"]["path"]))
        archive = str(backup_path(snapshot_mount(volume)) / relative / "critical.tar")
        query = urlencode({"path": archive, "limit": 2})
        listing = api.request("GET", f"repositories/{repo}/snapshots/{identifier}/files?{query}", object_response=True)
        snapshot, files = listing.get("snapshot"), listing.get("files")
        if (not isinstance(snapshot, dict) or snapshot.get("short_id") != identifier
                or snapshot.get("paths") != latest["paths"] or not isinstance(files, list)):
            raise ValueError("Unexpected snapshot listing.")
        present = any(isinstance(item, dict) and item.get("type") == "file" and item.get("path") == archive
                      and type(item.get("size")) is int and item["size"] > 0 for item in files)
        result["snapshot_archive"] = {"status": "listed" if present else "missing", "id": identifier,
                                      "created_at": latest["time"] // 1000}
        if not present:
            result.setdefault("warnings", []).append("The latest snapshot did not list this host's critical.tar.")
            return
    except (OSError, ValueError):
        result.setdefault("warnings", []).append("Could not verify critical.tar in the latest Zerobyte snapshot.")
        return
    try:
        history = api.request("GET", "tasks/history?kind=restore&page=1", object_response=True)
        items = require_type(history.get("items"), list, "Invalid restore history.")
        last = None
        for task in items:
            target = task.get("target") if isinstance(task, dict) else None
            if (isinstance(target, dict) and task.get("kind") == "restore"
                    and target.get("repositoryShortId") == repo and target.get("snapshotId") == identifier
                    and type(task.get("finishedAt")) is int and task["finishedAt"] >= latest["time"]
                    and task.get("outcome") in ("success", "warning", "error", "cancelled", "stale")
                    and (last is None or task["finishedAt"] > last["finishedAt"])):
                last = task
        if last is None:
            result["snapshot_restore"] = {"status": "not-in-recent-history"}
        else:
            result["snapshot_restore"] = {"status": last["outcome"], "finished_at": last["finishedAt"] // 1000}
            if last["outcome"] != "success":
                result.setdefault("warnings", []).append("Review the last restore attempt for this Zerobyte snapshot.")
    except (OSError, ValueError):
        result.setdefault("warnings", []).append("Zerobyte restore history is unavailable.")


def reconcile(device, api, settings, export, prepare, *, apply, pull=None, inspect_backups=False):
    name = f"critical-{device['name']}"
    source = device_source(device, settings, export)
    volumes = api.request("GET", "volumes")
    jobs = api.request("GET", "backups")
    repositories = api.request("GET", "repositories")
    existing = (one(jobs, name) if source else None) or existing_schedule(
        volumes, jobs, export, device, source, address=stored_host_ipv4(device["name"]))
    result = {"device": device["name"], "sources": export["sources"]}
    for key in ("source_archive_status", "source_exported_at", "recovery_coverage", "coverage_scope"):
        if key in export:
            result[key] = export[key]
    if export.get("warnings"):
        result["warnings"] = list(export["warnings"])
    if result.get("source_archive_status") in ("stale", "future", "unverified"):
        result.setdefault("warnings", []).append(
            "The previous Zerobyte source archive has an invalid or outdated generation time."
        )
    if not existing and not source and pull is not None:
        hub = {**device, "name": settings["local_host"]}
        source = device_source(hub, settings, export)
        existing = one(jobs, name) or existing_schedule(volumes, jobs, export, device, source, address=None)
        original_prepare = prepare
        prepare = lambda: pull(original_prepare)
        result["transport"] = "restricted-ssh-pull"
    if existing and existing.get("name") == name:
        existing_volume = one(volumes, name)
        if not source or not existing_volume or existing_volume.get("id") != existing.get("volumeId"):
            raise ValueError(f"Review the source of the existing Zerobyte schedule {name}.")
        check_volume(existing_volume, source, name)
        if type(existing.get("enabled")) is not bool:
            raise ValueError("Zerobyte returned an invalid schedule state.")
        if not covers_archive(existing, backup_path(source["path"])):
            return {**result, "status": "source-required",
                    "reason": "Review the Zerobyte schedule filters. They may exclude critical.tar."}
    partial = export.get("coverage_scope") == "standard-only"
    if partial:
        result.update(status="source-required", reason="Review the platform recovery files. Only standard sources are covered.")
        if not existing or existing.get("enabled") is not True:
            return {**result, "reason": "A standard-only refresh requires an existing enabled schedule covering this archive."}
    if existing:
        last_status = existing.get("lastBackupStatus")
        result["schedule_last_backup_status"] = last_status
        if result.get("source_archive_status") == "missing":
            result.setdefault("warnings", []).append("The Zerobyte schedule had no local source archive.")
        if last_status in ("error", "failed", "partial", "warning"):
            result.setdefault("warnings", []).append(
                "The last Zerobyte backup did not complete successfully. Check the latest snapshot."
            )
        repo = next((repo for repo in repositories if repo.get("id") == existing.get("repositoryId")), None)
        if repo is None or repo.get("type") != "s3":
            raise ValueError(f"Review the S3 repository for {existing['name']}.")
    elif not source:
        return {**result, "status": "source-required", "reason": "Configure the Zerobyte host or a restricted SFTP source."}
    else:
        selected = settings.get("repository")
        candidates = [repo for repo in repositories if repo.get("type") == "s3" and
                      (not selected or selected in (repo.get("id"), repo.get("name")))]
        if len(candidates) != 1:
            raise ValueError("Select a single Zerobyte S3 repository in services/zerobyte/onboardrr.")
        repo, = candidates

    if not repo.get("id"):
        raise ValueError("The Zerobyte S3 repository has no ID.")
    result.update(repository=repo["name"], repository_status=repo.get("status"),
                  schedule=existing["name"] if existing else name)
    if repo.get("status") == "error":
        return {**result, "status": "repository-unavailable", "reason": "Check the S3 repository in Zerobyte."}
    if existing:
        volume = next(row for row in volumes if row.get("id") == existing["volumeId"])
    else:
        volume = one(volumes, name)
        if volume:
            check_volume(volume, source, name)
    if volume and volume.get("status") == "error":
        return {**result, "status": "source-required", "reason": "Check the source volume in Zerobyte."}
    if existing and inspect_backups:
        path = source["path"] if source else export["path"]
        inspect_snapshot(api, repo, existing, volume, path, result)
    if not apply:
        return result if partial else {**result, "status": "preview"}
    prepared = prepare()
    if (not isinstance(prepared, dict) or prepared.get("source_archive_status") != "fresh"
            or type(prepared.get("source_exported_at")) is not int):
        raise ValueError("A fresh Zerobyte export is required before scheduling a backup.")
    result.update(source_archive_status="fresh", source_exported_at=prepared["source_exported_at"])
    if "recovery_coverage" in prepared:
        result.update(sources=prepared["sources"], recovery_coverage=prepared["recovery_coverage"])
        if prepared.get("warnings"):
            result["warnings"] = list(dict.fromkeys([*result.get("warnings", ()), *prepared["warnings"]]))
    if "collected_at" in prepared:
        result["collected_at"] = prepared["collected_at"]
    if partial:
        return {**result, "standard_export": "refreshed" if prepared.get("refreshed") else "current"}
    if existing:
        if not existing.get("enabled"):
            updated = api.request("PATCH", f"backups/{short_id(existing)}", {"enabled": True})
            if updated.get("enabled") is not True:
                raise ValueError("Zerobyte did not enable the dedicated schedule.")
        return {**result, "status": "scheduled"}
    if not volume:
        volume = api.request("POST", "volumes", {"sourceKind": "managed", "name": name, "config": source})
        check_volume(volume, source, name)
    if volume.get("status") == "error":
        raise ValueError(f"Zerobyte cannot read the source for {name}.")
    expected = {"name": name, "volumeId": volume["id"], "repositoryId": repo["id"], "enabled": True}
    created = api.request("POST", "backups", {
        **expected, "cronExpression": settings.get("cron", "45 3 * * *"),
        "excludePatterns": [".critical.tar.*"],
        "retentionPolicy": {"keepDaily": 14, "keepWeekly": 4, "keepMonthly": 6},
    })
    # A short creation receipt needs a read-back. Never submit the same job twice.
    if expected.keys() - created.keys():
        confirmed = one(api.request("GET", "backups"), name) or {}
        if any(key in created and created[key] != confirmed.get(key) for key in (*expected, "shortId")):
            raise ValueError("Zerobyte returned conflicting backup schedule details.")
        created = confirmed
    if (any(type(created.get(key)) is not type(value) or created[key] != value for key, value in expected.items())
            or not covers_archive(created, backup_path(source["path"]))):
        raise ValueError("Zerobyte did not confirm the requested backup schedule.")
    return {**result, "status": "scheduled"}


def check_volume(volume, source, name):
    keys = ("backend", "path") if source["backend"] == "directory" else (
        "backend", "path", "host", "username", "port", "readOnly", "skipHostKeyCheck",
    )
    config = volume.get("config") or {}
    if (type(volume.get("id")) is not int or volume.get("sourceKind") != "managed" or
            any(config.get(key) != source[key] for key in keys)):
        raise ValueError(f"Review the existing Zerobyte volume {name} before scheduling a backup.")


def pull_archive(database, device, client, prepare, settings, identity, known_hosts, *, check_copy=None):
    hub = Inventory(database).get(settings["local_host"])
    transport = client.get_transport()
    key = transport.get_remote_server_key()
    peer = ipaddress.ip_address(transport.getpeername()[0])
    host = str(peer) if peer.version == 4 else stored_host_ipv4(device["name"])
    if not host:
        raise ValueError("Store the device LAN IPv4 in OpenBao so Zerobyte can reach it.")
    payload = {"device": device["name"], "host": host, "port": device["ssh_port"], "user": device["ssh_user"],
               "host_key": f"{key.get_name()} {key.get_base64()}"}
    with ssh.connect(hub, known_hosts, key=identity) as central:
        def run(action, **options):
            values = {**payload, "action": action, **options}
            response = json.loads(ssh.script(central, "zerobyte_pull.py", json.dumps(values).encode(),
                                             timeout=360 if action == "pull" else 45,
                                             entware=hub["profile"] == NAS_PROFILE))
            if response.get("error"):
                raise ValueError(response["error"])
            return response

        if check_copy:
            probe = json.dumps({"device": device["name"], "check_copy": check_copy}).encode()
            check = json.loads(ssh.script(central, "zerobyte_sources.py", probe, timeout=60,
                                          entware=hub["profile"] == NAS_PROFILE))
            if check.get("standard_only") is not True:
                raise ValueError("Review the existing Zerobyte hub copy before a standard-only refresh.")
        exported = prepare()
        public_key = run("key")["public_key"]
        key_request = json.dumps({"public_key": public_key, "device": device["name"]}).encode()
        ssh.script(client, "install_key.py", key_request, entware=device["profile"] == NAS_PROFILE)
        collected = run("pull", refresh=exported.get("refreshed", False))
        return {**exported, "collected_at": collected["collected_at"]}


def sync_connected(device, client, *, apply, settings, database=None, identity=None, known_hosts=None, inspect_backups=False,
                   approve_snapshots=()):
    if not settings:
        return {"device": device["name"], "status": "skipped", "reason": "Zerobyte is not configured."}

    catalog = recovery_catalog(device)
    snapshots = plan_snapshots(device, catalog, approve_snapshots)
    review = {"komodo_snapshots": snapshots.report} if snapshots.report else {}
    if snapshots.blocked:
        return {"device": device["name"], "status": "source-required", **review,
                "reason": "Review the changed raw Komodo definitions, then pass --approve-snapshot PROJECT=SHA256 for each."}
    primary_nas = (device["profile"] == NAS_PROFILE and database is not None
                   and storage_endpoint(database).name == device["name"])

    def export(run, standard_only=None):
        if run and snapshots.commit and sources_for(device["name"], snapshots.report) != snapshots.sources:
            raise ValueError("Komodo changed during the recovery review. Preview the snapshot approvals again.")
        payload = json.dumps({"device": device["name"], "apply": run, "catalog": catalog, "snapshots": snapshots.request(run),
                              "standard_only": standard_only, "primary_nas": primary_nas}).encode()
        response = json.loads(ssh.script(client, "zerobyte_sources.py", payload, timeout=360 if run else 60,
                                         entware=device["profile"] == NAS_PROFILE))
        if response.get("error"):
            raise ValueError(response["error"])
        for role, details in response.get("recovery_coverage", {}).items():
            if role not in catalog:
                raise ValueError("Unexpected topology in the Zerobyte recovery report.")
            details["verify_separately"] = (
                "External project settings, database backups, replication credentials and TLS"
                if role == EXTERNAL_ROLE else SEPARATE_RECOVERY[role]
            )
        if run and response.get("blocked"):
            raise ValueError("Platform recovery files changed during the Zerobyte sync. Review the preview and retry.")
        return response

    planned = export(False)
    if planned.get("blocked") or (snapshots.report and planned.get("coverage_scope") == "standard-only"):
        return {"device": device["name"], "status": "source-required", **review,
                "reason": "Review the platform recovery files before refreshing the Zerobyte archive.",
                **{key: planned[key] for key in ("sources", "warnings", "recovery_coverage")}}
    if not planned["sources"]:
        return {"device": device["name"], "status": "skipped", "reason": "No critical local Docker data found."}
    api = Zerobyte(settings.get("url"), settings.get("api_key"))
    pull = None
    if database is not None and settings.get("local_host") and settings["local_host"] != device["name"]:
        def pull(prepare):
            check_copy = planned["sources"] if planned.get("coverage_scope") == "standard-only" else None
            return pull_archive(database, device, client, prepare, settings, identity, known_hosts, check_copy=check_copy)

    result = reconcile(device, api, settings, planned, lambda: export(True, planned.get("exporter_id")), apply=apply, pull=pull,
                       inspect_backups=inspect_backups)
    if apply and snapshots.commit and result.get("status") == "scheduled":
        coverage = result.get("recovery_coverage", {}).get(EXTERNAL_ROLE, {})
        if (coverage.get("missing") or coverage.get("pending_snapshots")
                or not all(f"compose.{name}.yml" in coverage.get("files", ()) for name in snapshots.report)):
            raise ValueError("The Zerobyte export did not confirm every reviewed Komodo snapshot.")
        snapshots.commit()
        for item in snapshots.report.values():
            if item["status"] == "approved":
                item.update(status="updated", approved_sha256=item["source_sha256"])
    return {**result, **review}


def sync(database, device, public_key, known_hosts, *, apply, approve_snapshots=()):
    settings = configuration()
    if not settings:
        return {"device": device["name"], "status": "skipped", "reason": "Zerobyte is not configured."}
    key = ssh.load_public_key(Path(public_key).expanduser())
    with (
        device_lock(database, device),
        ssh.agent_identity(key) as identity,
        ssh.connect(device, known_hosts, key=identity) as client,
    ):
        return sync_connected(device, client, apply=apply, settings=settings, database=database,
                              identity=identity, known_hosts=known_hosts, inspect_backups=True,
                              approve_snapshots=approve_snapshots)


def sync_if_available(device, client, *, database=None, identity=None, known_hosts=None):
    try:
        return sync_connected(device, client, apply=True, settings=configuration(), database=database,
                              identity=identity, known_hosts=known_hosts)
    except (OSError, ValueError) as error:
        return {"device": device["name"], "status": "unavailable", "reason": str(error)}
