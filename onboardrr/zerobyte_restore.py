"""Stage a single device's Zerobyte archive on the controller, without touching live data."""

import hashlib
import http.client
import os
import re
import shutil
import stat
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

from . import zerobyte as zb
from .http_json import HttpStatusError, HttpTransportError
from .inventory import NAS_PROFILE, SSH_USER, default_database, normalize_name
from .recovery_archive import unpack

MAX_BYTES = 512 * 1024 * 1024


def _schedule(api, device, settings):
    """Resolve the same dedicated or whole-directory source used by registration, without SSH."""
    host, user = device["name"], device["ssh_user"]
    if not SSH_USER.fullmatch(user):
        raise ValueError("Check the inventory SSH user before restoring.")
    home = PurePosixPath("/share/homes" if device["profile"] == NAS_PROFILE else "/home") / user
    export = {"path": str(home / ".config/docker/zerobyte-sources" / host)}
    volumes = api.request("GET", "volumes")
    jobs = api.request("GET", "backups")
    name = f"critical-{host}"
    source = zb.device_source(device, settings, export)
    dedicated = zb.one(jobs, name)
    # As in registration, a matching host schedule takes precedence over a hub copy.
    address = None
    job = dedicated
    if not job:
        if any((row.get("config") or {}).get("backend") == "sftp" for row in volumes):
            address = zb.stored_host_ipv4(host)
        job = zb.existing_schedule(volumes, jobs, export, device, source, address=address)
    if not source and settings.get("local_host") and (dedicated or not job):
        source = zb.device_source({**device, "name": settings["local_host"]}, settings, export)
        job = dedicated or zb.existing_schedule(volumes, jobs, export, device, source, address=address)
    if not job:
        raise ValueError("No matching Zerobyte schedule. Use --archive with a privately recovered critical.tar.")
    volume = _linked_resource(volumes, job.get("volumeId"), "volume")
    if dedicated:
        if not source or volume != zb.one(volumes, name):
            raise ValueError("Review the dedicated Zerobyte schedule and its source volume.")
        zb.check_volume(volume, source, name)
        return dedicated, volume, source["path"]
    path = source["path"] if volume["config"]["backend"] == "directory" else export["path"]
    return job, volume, path


def _linked_resource(rows, identifier, kind):
    # JSON booleans and floating-point values can compare equal to integer IDs in Python.
    matches = [row for row in rows if row.get("id") == identifier]
    valid_id = (type(identifier) is int and identifier > 0
                or kind == "repository" and isinstance(identifier, str) and bool(identifier.strip()))
    if not valid_id or len(matches) != 1 or type(matches[0]["id"]) is not type(identifier):
        raise ValueError(f"Check the {kind} associated with the selected Zerobyte schedule.")
    return matches[0]


def _select_snapshot(rows, wanted):
    if wanted is not None:
        rows = [row for row in rows if row["short_id"] == wanted]
    if not rows or len({row["short_id"] for row in rows}) != len(rows):
        raise ValueError("Select an available, unambiguous snapshot of this device's schedule.")
    deadline = (time.time() + 300) * 1000
    if any(type(r.get("time")) is not int or not 0 < r["time"] <= deadline for r in rows):
        raise ValueError("Zerobyte returned an invalid snapshot time.")
    selected = max(rows, key=lambda row: row["time"])
    if any(row is not selected and row["time"] == selected["time"] for row in rows):
        raise ValueError("Several snapshots share the latest timestamp. Select one with --snapshot ID.")
    return selected


def _snapshot(device, wanted):
    settings = zb.configuration()
    if not settings:
        raise ValueError("Configure Zerobyte in OpenBao or use --archive for offline recovery.")
    api = zb.Zerobyte(settings.get("url"), settings.get("api_key"))
    job, volume, path = _schedule(api, device, settings)
    repository = _linked_resource(api.request("GET", "repositories"), job.get("repositoryId"), "repository")
    if repository.get("type") != "s3":
        raise ValueError("Check the S3 repository linked to the Zerobyte schedule.")
    rows = zb.schedule_snapshots(api, repository, job, volume, exclusive=False)
    selected = _select_snapshot(rows, wanted)
    resource = f"repositories/{zb.short_id(repository)}/snapshots/{selected['short_id']}"
    relative = zb.backup_path(path).relative_to(zb.backup_path(volume["config"]["path"]))
    archive = str(zb.backup_path(zb.snapshot_mount(volume)) / relative / "critical.tar")
    query = urlencode({"path": archive, "limit": 2})
    listing = api.request("GET", f"{resource}/files?{query}", object_response=True)
    snapshot, files = listing.get("snapshot"), listing.get("files")
    if (not isinstance(snapshot, dict) or snapshot.get("short_id") != selected["short_id"]
            or snapshot.get("paths") != selected["paths"] or not isinstance(files, list)):
        raise ValueError("Zerobyte returned an inconsistent snapshot listing.")
    sizes = [item.get("size") for item in files if isinstance(item, dict)
             and item.get("type") == "file" and item.get("path") == archive]
    if len(sizes) != 1:
        raise ValueError("This snapshot does not contain a unique critical.tar for the selected device.")
    query = urlencode({"path": archive, "kind": "file"})
    return api, f"/api/v1/{resource}/dump?{query}", {
        "snapshot": selected["short_id"], "snapshot_created_at": selected["time"] // 1000, "bytes": sizes[0],
    }


def _copy(source, target, size):
    digest = hashlib.sha256()
    deadline = time.monotonic() + 300
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        while chunk := source.read1(min(65536, size + 1)):
            if time.monotonic() > deadline or len(chunk) > size:
                raise ValueError("Zerobyte transfer exceeded the time limit or declared archive size.")
            size -= len(chunk)
            digest.update(chunk)
            stream.write(chunk)
    if size:
        raise ValueError("The recovered critical.tar is incomplete.")
    return digest.hexdigest()


def _download(api, url, target, size):
    # Keep the API key on the origin checked by JsonService. Never follow a dump redirect.
    connection = http.client.HTTPSConnection(api.http.host, api.http.port, timeout=30)
    try:
        connection.request("GET", url, headers=api.headers)
        response = connection.getresponse()
        if response.status != 200:
            raise HttpStatusError("Zerobyte", "archive download", response.status)
        if (response.getheader("Content-Type", "").partition(";")[0].strip().lower() != "application/octet-stream"
                or response.getheader("Content-Encoding", "identity") != "identity"):
            raise ValueError("Zerobyte did not return the requested regular file.")
        return _copy(response, target, size)
    except (OSError, http.client.HTTPException):
        raise HttpTransportError("Could not retrieve critical.tar over HTTPS.") from None
    finally:
        connection.close()


@contextmanager
def _offline(path):
    path = Path(path).expanduser().absolute()
    if path.resolve() != path:
        raise ValueError("Use a local archive path without symbolic links.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("Use an owner-only, regular offline archive with no additional links.")
        yield stream, info.st_size


def _parent(destination):
    root = Path(destination).expanduser().absolute() if destination else default_database().parent / "restores"
    if root.resolve() != root:
        raise ValueError("Use a private restore directory without symbolic links.")
    if root.exists():
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use an owner-only directory as the restore destination.")
    return root


def restore(device, *, snapshot=None, destination=None, apply=False, archive=None):
    """Preview metadata or extract into a fresh private directory on this controller."""
    host = normalize_name(device["name"])
    if snapshot is not None and (archive is not None or not re.fullmatch(r"[a-f0-9]{8,64}", snapshot)):
        raise ValueError("Use one Zerobyte snapshot ID or an offline archive.")
    parent = _parent(destination)
    with ExitStack() as opened:
        if archive is None:
            api, url, metadata = _snapshot(device, snapshot)
        else:
            source, size = opened.enter_context(_offline(archive))
            metadata = {"offline": True, "bytes": size}
        size = metadata["bytes"]
        if type(size) is not int or not 0 < size <= MAX_BYTES or size % 512:
            raise ValueError("Expect an uncompressed critical.tar of at most 512 MiB.")
        report = {"device": host, "status": "preview", "scope": "isolated-files", **metadata}
        if not apply:
            return {**report, "destination_parent": str(parent)}
        catalog = zb.recovery_catalog(device)
        if not parent.exists():
            parent.mkdir(mode=0o700, parents=True)
        stage = Path(tempfile.mkdtemp(prefix=f"{host}-", dir=parent))
        target = stage / "critical.tar"
        with ExitStack() as cleanup:
            cleanup.callback(shutil.rmtree, stage)
            digest = (_download(api, url, target, size) if archive is None else _copy(source, target, size))
            details = unpack(target, catalog, metadata.get("snapshot_created_at"))
            target.unlink()
            cleanup.pop_all()
    return {**report, "status": "restored", "destination": str(stage), "archive_sha256": digest, **details}
