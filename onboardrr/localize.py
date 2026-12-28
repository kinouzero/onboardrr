"""Plan and apply local storage for installed Komodo services."""

import hashlib
import json
from pathlib import Path

import yaml

from . import ssh
from .inventory import NAS_PROFILE
from .storage import device_lock
from .validation import require_type


def valid_service_volumes(service):
    if not isinstance(service, dict) or not isinstance(entries := service.get("volumes", []), list):
        return False
    return all(
        isinstance(entry, str) or (
            isinstance(entry, dict) and isinstance(entry.get("source", ""), str)
            and isinstance(entry.get("target"), str)
        )
        for entry in entries
    )


def mount_endpoints(entry):
    if isinstance(entry, dict):
        return entry.get("source"), entry["target"]
    parts = entry.split(":", 2)
    return parts[0], parts[1] if len(parts) > 1 else None


def replace_mounts(contents, services):
    invalid = "Use a valid Compose manifest for storage migration."
    try:
        model = require_type(yaml.safe_load(contents), dict, invalid)
    except yaml.YAMLError:
        raise ValueError(invalid) from None
    definitions = require_type(model.get("services"), dict, invalid)
    declared = require_type(model.get("volumes", {}), dict, invalid)
    if not all(map(valid_service_volumes, definitions.values())):
        raise ValueError("Review the Compose service volume lists before migrating storage.")
    volumes = model["volumes"] = dict(declared)
    for name, migration in services.items():
        service = require_type(definitions.get(name), dict, f"The Compose manifest does not define {name}.")
        target = migration["destination"]
        targets = {target}
        if name == "komodo-agent":
            targets.add("${KOMODO_PERIPHERY_ROOT_DIRECTORY}")
        # YAML aliases may share the entire service or just its mount list.
        entries = list(service.get("volumes", []))
        candidates = [i for i, mount in enumerate(entries) if mount_endpoints(mount)[1] in targets]
        if len(candidates) != 1:
            raise ValueError(f"Review the Compose storage mount for {name}.")
        index, = candidates
        previous_source, _ = mount_endpoints(entries[index])
        key = "local_periphery_data" if name == "komodo-agent" else "local_komodo_keys"
        if key in volumes and volumes[key] != {"external": True, "name": migration["volume"]}:
            raise ValueError(f"Review the existing {key} volume declaration.")
        volumes[key] = {"external": True, "name": migration["volume"]}
        entries[index] = {"type": "volume", "source": key, "target": target, "volume": {"nocopy": True}}
        definitions[name] = {**service, "volumes": entries}
        if previous_source in volumes and previous_source != key:
            for definition in definitions.values():
                if any(mount_endpoints(item)[0] == previous_source for item in definition.get("volumes", [])):
                    break
            else:
                del volumes[previous_source]
    return yaml.safe_dump(model, sort_keys=False, width=4096)


def localize_storage(database, device, public_key, known_hosts, *, apply=False):
    name = device["name"]
    key = ssh.load_public_key(Path(public_key).expanduser())
    with (
        device_lock(database, device),
        ssh.agent_identity(key) as identity,
        ssh.connect(device, known_hosts, key=identity) as client,
    ):
        def remote(payload):
            response = json.loads(ssh.script(
                client, "localize.py", json.dumps({"device": name, **payload}).encode(),
                timeout=1200 if apply else 120, entware=device["profile"] == NAS_PROFILE,
            ))
            if response.get("error"):
                raise ValueError(response["error"])
            return response

        snapshot = remote({"read": True})
        if not snapshot:
            return {"device": name, "status": "already-local"}
        changes = {}
        for path, state in snapshot.items():
            original = state["manifest"]
            changes[path] = {"digest": hashlib.sha256(original.encode()).hexdigest(),
                             "compose": replace_mounts(original, state["services"])}
        return {"device": name, **remote({"changes": changes, "apply": apply})}
