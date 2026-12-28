"""Disconnect a host from Zerobyte and optionally purge its dedicated archives."""

import json
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from time import monotonic, sleep

from . import ssh
from .inventory import NAS_PROFILE, Inventory
from .storage import device_lock
from .zerobyte import (
    Zerobyte,
    backup_path,
    check_volume,
    configuration,
    device_source,
    one,
    schedule_snapshots,
    short_id,
)


def retirement_plan(api, device, settings, export):
    name = f"critical-{device['name']}"
    volumes = api.request("GET", "volumes")
    jobs = api.request("GET", "backups")
    volume, job = one(volumes, name), one(jobs, name)
    source = device_source(device, settings, export)
    paths = {backup_path(export["path"])}
    if settings.get("local_host"):
        hub_source = device_source({**device, "name": settings["local_host"]}, settings, export)
        paths.add(backup_path(hub_source["path"]))
        source = source or hub_source
    if job or volume:
        if not volume or not source or (job and job.get("volumeId") != volume.get("id")):
            raise ValueError(f"Review the existing Zerobyte resources named {name}.")
        check_volume(volume, source, name)
        if any(row.get("volumeId") == volume["id"] and row != job for row in jobs):
            raise ValueError(f"Another Zerobyte schedule uses the dedicated volume {name}.")
    parent_ids = set()
    for candidate in volumes:
        if candidate == volume or candidate.get("sourceKind") != "managed":
            continue
        config = candidate.get("config") or {}
        if config.get("backend") == "sftp" and config.get("host") not in {
            device["host"], export.get("ipv4"), (source or {}).get("host"),
        }:
            continue
        if config.get("backend") not in {"sftp", "directory"} or not config.get("path"):
            continue
        parent = PurePosixPath("/") if config["path"] == "/" else backup_path(config["path"])
        if any(parent == path or parent in path.parents for path in paths):
            parent_ids.add(candidate.get("id"))
    shared = [row for row in jobs if row.get("volumeId") in parent_ids]
    return volume, job, shared


def dedicated_snapshots(api, repository, job, volume):
    resource = f"repositories/{short_id(repository)}/snapshots"

    def list_ids():
        return [row["short_id"] for row in schedule_snapshots(api, repository, job, volume)]

    return resource, list_ids


def disable_schedule(api, job):
    updated = api.request("PATCH", f"backups/{short_id(job)}", {"enabled": False})
    if updated.get("enabled") is not False:
        raise ValueError("Zerobyte did not disable the dedicated schedule.")
    if updated.get("lastBackupStatus") == "in_progress":
        raise ValueError("Wait for the dedicated Zerobyte backup to finish.")


def stop_schedule(api, job, volume, *, apply, purge):
    if not job:
        return {"snapshots": 0}
    if job.get("lastBackupStatus") == "in_progress":
        raise ValueError("Wait for the dedicated Zerobyte backup to finish.")
    if not purge:
        if apply and job["enabled"]:
            disable_schedule(api, job)
        return {"snapshots": "retained"}
    repositories = api.request("GET", "repositories")
    repository = next((row for row in repositories if row.get("id") == job.get("repositoryId")), None)
    if repository is None:
        raise ValueError("The dedicated Zerobyte repository is unavailable.")
    resource, list_ids = dedicated_snapshots(api, repository, job, volume)
    ids = list_ids()
    if not apply:
        return {"snapshots": len(ids)}
    if job["enabled"]:
        disable_schedule(api, job)
    if ids:
        api.request("DELETE", resource, {"snapshotIds": ids})
        deadline = monotonic() + 25
        while list_ids():
            if monotonic() >= deadline:
                return {"snapshots": "purge-pending"}
            sleep(2)
    return {"snapshots": "removed"}


def retire(database, device, public_key, known_hosts, *, apply, purge):
    from .secrets import stored_host_ipv4

    name = device["name"]
    settings = configuration()
    if not settings:
        if purge:
            raise ValueError("Configure Zerobyte before requesting archive deletion.")
        return {"device": name, "status": "skipped"}
    api = Zerobyte(settings.get("url"), settings.get("api_key"))
    key = ssh.load_public_key(Path(public_key).expanduser())

    with device_lock(database, device), ssh.agent_identity(key) as identity, ExitStack() as stack:
        source = stack.enter_context(ssh.connect(device, known_hosts, key=identity))
        hub_name = settings.get("local_host")
        hub = Inventory(database).get(hub_name) if hub_name and hub_name != name else None
        central = stack.enter_context(ssh.connect(hub, known_hosts, key=identity)) if hub else None

        def remote(client, host, role, run):
            payload = json.dumps({"device": name, "role": role, "apply": run, "purge": purge}).encode()
            response = json.loads(ssh.script(client, "zerobyte_retire.py", payload, timeout=95,
                                             entware=host["profile"] == NAS_PROFILE))
            if response.get("error"):
                raise ValueError(response["error"])
            return response

        source_probe = remote(source, device, "source", False)
        central_probe = remote(central, hub, "hub", False) if central else {}
        export = {"path": source_probe["path"], "ipv4": stored_host_ipv4(name)}
        volume, job, shared = retirement_plan(api, device, settings, export)
        result = {"device": name, "status": "preview", "dedicated_schedule": job["name"] if job else None,
                  "shared_schedules": [row["name"] for row in shared],
                  "archive_copies": source_probe["archives"] + central_probe.get("archives", 0)}
        if shared and purge:
            result["warnings"] = ["Historical copies in shared Zerobyte snapshots follow the shared retention policy."]
        if not apply:
            return {**result, **stop_schedule(api, job, volume, apply=False, purge=purge)}
        if any(row.get("lastBackupStatus") == "in_progress" for row in shared):
            raise ValueError("Wait for the shared Zerobyte backup to finish.")
        state = stop_schedule(api, job, volume, apply=True, purge=purge)
        if state["snapshots"] == "purge-pending":
            return {**result, **state, "status": "incomplete",
                    "blockers": ["Zerobyte is still deleting the dedicated snapshots. Retry to verify completion."]}
        if public := central_probe.get("public_key"):
            payload = json.dumps({"device": name, "public_key": public, "remove": True}).encode()
            ssh.script(source, "install_key.py", payload, entware=device["profile"] == NAS_PROFILE)
        if central:
            remote(central, hub, "hub", True)
        remote(source, device, "source", True)
        if purge and job:
            api.request("DELETE", f"backups/{short_id(job)}")
        if purge and volume:
            api.request("DELETE", f"volumes/{short_id(volume)}")
        return {**result, **state, "status": "retired"}
