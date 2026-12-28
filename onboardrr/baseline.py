"""Assemble and deploy the common local Compose project."""

import hashlib
import json
import os
import re
from pathlib import Path

import yaml

from . import ssh
from .compose_templates import core_periphery_template, load_template
from .deployment_images import resolve_deployment_images, target_architecture
from .glances import glances_port
from .http_json import HttpStatusError, JsonService
from .image_versions import labels_dict
from .inventory import NAS_PROFILE
from .kuma import kuma_tcp_values
from .pangolin import newt_record, read_newt_record
from .platform_stacks import REQUIRED_VARIABLE, ComposeDumper, stack_payload
from .runs import RunStore
from .secrets import configured_newt_openbao, configured_openbao, stored_host_ipv4
from .stacks import STEP, ensure_host_value, validate_lan_address
from .storage import device_lock
from .validation import require_type

SERVICES = {
    "docker": ("docker-api",),
    "monitoring": ("beszel-agent", "beszel-proxy", "glances-agent", "node-exporter"),
    "network": ("newt",),
}
COMPONENTS = {"docker": "docker-proxy", "monitoring": "monitoring-agents", "network": "newt"}
AGENTS = {"komodo-agent", "openbao-agent-compose", "openbao-agent-komodo"}
PRESERVE_SERVICES = "x-onboardrr-preserve-services"


def group_services(device, kind):
    """Keep the central Glances server as the only listener on its host."""
    services = SERVICES[kind]
    hub = (os.environ.get("ONBOARDRR_MONITORING_HOST") or "zero.local").strip().casefold().rstrip(".")
    name = device["name"]
    if kind == "monitoring" and hub in {name, f"{name}.local", device.get("host", "").casefold().rstrip(".")}:
        return tuple(service for service in services if service != "glances-agent")
    return services


def compose_model(contents):
    try:
        model = yaml.safe_load(contents) if contents else {"services": {}}
    except yaml.YAMLError:
        raise ValueError("An existing local Compose manifest contains invalid YAML.") from None
    if (not isinstance(model, dict) or not isinstance(model.get("services"), dict)
            or any(not isinstance(key, str) or not isinstance(spec, dict) for key, spec in model["services"].items())
            or any(not isinstance(model.get(key, {}), dict) for key in ("configs", "networks", "volumes"))):
        raise ValueError("Review the existing local Compose manifest.")
    return model


def preserved_services(model):
    """Only existing managed services can opt out of generic template replacement."""
    names = model.get(PRESERVE_SERVICES, [])
    allowed = AGENTS | {name for group in SERVICES.values() for name in group}
    if (not isinstance(names, list)
            or any(not isinstance(name, str) or name not in allowed or name not in model["services"] for name in names)
            or len(set(names)) != len(names)):
        raise ValueError(f"Review {PRESERVE_SERVICES} in the local baseline.")
    return set(names)


def drop_preservation(model, removed):
    names = [name for name in model.get(PRESERVE_SERVICES, ()) if name not in removed]
    if names:
        model[PRESERVE_SERVICES] = names
    else:
        model.pop(PRESERVE_SERVICES, None)


def shared_beszel_socket(model):
    """Zero's Docker filter provides its own dedicated Beszel socket."""
    for mount in model["services"]["beszel-agent"].get("volumes", []):
        if (isinstance(mount, dict) and mount.get("type") == "volume"
                and mount.get("source") == "zero-docker-beszel-api"
                and mount.get("target") == "/run/docker-monitor"):
            return True
        if isinstance(mount, str) and mount.split(":")[:2] == ["zero-docker-beszel-api", "/run/docker-monitor"]:
            return True
    return False


def service_configs(model, services):
    """Keep the configuration belonging to the selected service definitions."""
    message = "Review the Compose configs referenced by the baseline services."
    configs = require_type(model.get("configs", {}), dict, message)
    refs = set()
    for service in services:
        for config in require_type(model["services"][service].get("configs", []), list, message):
            name = config.get("source") if isinstance(config, dict) else config
            if not isinstance(name, str) or name not in configs:
                raise ValueError(message)
            refs.add(name)
    return {key: value for key, value in configs.items() if key in refs}


def merge_agents(model, sources):
    for project, contents in sources.items():
        source = compose_model(contents)
        for service, definition in source["services"].items():
            if service not in AGENTS:
                continue
            definition = dict(definition)
            if definition.get("network_mode") == "bridge":
                definition.pop("network_mode")
            if service in model["services"] and model["services"][service] != definition:
                raise ValueError(f"Review the duplicate {service} definitions before moving the agent to baseline.")
            for network in definition.get("networks", ()):
                if network != "default" and network in source.get("networks", {}):
                    entry = source["networks"][network]
                    saved = model.setdefault("networks", {}).setdefault(network, entry)
                    if saved != entry:
                        raise ValueError("The agents specify conflicting Docker networks.")
            for mount in definition.get("volumes", []):
                if not isinstance(mount, dict) or mount.get("type") != "volume":
                    continue
                key = mount.get("source")
                if not isinstance(key, str) or key not in source.get("volumes", {}):
                    raise ValueError(f"Review the undeclared volume used by {service}.")
                volume = source["volumes"][key]
                if volume is not None and not isinstance(volume, dict):
                    raise ValueError(f"Review the volume definition used by {service}.")
                if project == "komodo":
                    # Preserve the physical Periphery volume when the project name changes.
                    volume = volume or {}
                    if volume.get("driver", "local") != "local" or volume.get("driver_opts"):
                        raise ValueError("Move the installed Periphery data to local storage with localize-storage.")
                    volume = {"external": True, "name": volume.get("name", f"{project}_{key}")}
                if model.setdefault("volumes", {}).setdefault(key, volume) != volume:
                    raise ValueError("The agents specify conflicting Docker volumes.")
            model["services"][service] = definition


def baseline_values(device, services):
    service_bao = configured_openbao(mount="services")
    if service_bao is None and ({"beszel-agent", "glances-agent", "node-exporter", "newt"} & services):
        raise ValueError("Configure OpenBao to supply the baseline monitoring and Newt values.")

    def value(path, default=None):
        try:
            return service_bao.read(path, "value")[0]
        except HttpStatusError as error:
            if error.status == 404 and default is not None:
                return default
            raise

    values = {}
    if "beszel-agent" in services:
        values["BESZEL_AGENT_KEY"] = value("beszel/AGENT_KEY")
        values["BESZEL_AGENT_PORT"] = str(value("beszel/AGENT_PORT", 45876))
    if "glances-agent" in services:
        values["GLANCES_PORT"] = str(glances_port(service_bao))
    if "node-exporter" in services:
        values["NODE_EXPORTER_PORT"] = str(value("node-exporter/PORT", 9100))
    if "newt" in services:
        bao = configured_newt_openbao()
        path, keys = newt_record(bao, device["name"])
        fields, _ = read_newt_record(bao, path, keys)
        for variable, field in zip(("NEWT_ID", "NEWT_SECRET"), keys):
            values[variable] = fields.get(field)
        endpoint = os.environ.get("ONBOARDRR_PANGOLIN_URL") or value("pangolin/URL")
        if endpoint:
            JsonService("Pangolin", endpoint)
        values["PANGOLIN_ENDPOINT"] = endpoint
    for key, item in values.items():
        if not isinstance(item, str) or not item or any(ord(character) < 32 for character in item):
            raise ValueError(f"Configure a valid {key} in OpenBao before deploying the baseline.")
        if key.endswith("_PORT") and (not item.isascii() or not item.isdecimal() or not 1 <= int(item) <= 65535):
            raise ValueError(f"Configure a valid {key} in OpenBao.")
    return values


def docker_proxy_clients():
    addresses = {}
    for name in ("zero", "goku"):
        address = stored_host_ipv4(name)
        try:
            validate_lan_address(address)
        except ValueError as error:
            raise ValueError(f"Configure a literal LAN IPv4 address in OpenBao hosts/{name}/IP.") from error
        addresses[name] = address
    return {
        "AUTOKUMA_DOCKER_CLIENT_IPS": addresses["goku"],
        "KUMA_DOCKER_ALLOWED_IPS": ",".join(dict.fromkeys(addresses.values())),
    }


def local_periphery_volume(model, name):
    agent = model["services"]["komodo-agent"]
    environment = agent.get("environment") if isinstance(agent, dict) else None
    volumes = model.get("volumes")
    if (not isinstance(environment, dict) or not environment.get("PERIPHERY_ROOT_DIRECTORY")
            or not isinstance(volumes, dict) or not isinstance(agent.get("volumes"), list)):
        return False
    root = environment["PERIPHERY_ROOT_DIRECTORY"]
    # A second bind at the data destination can hide the managed volume.
    if any(isinstance(mount, str) and (mount == root or mount.endswith(f":{root}") or f":{root}:" in mount)
           for mount in agent["volumes"]):
        return False
    entries = [mount for mount in agent["volumes"] if isinstance(mount, dict) and mount.get("target") == root]
    entry = entries[0] if len(entries) == 1 else {}
    if entry.get("type") != "volume" or not isinstance(entry.get("source"), str):
        return False
    volume = volumes.get(entry["source"])
    return (isinstance(volume, dict) and volume.get("name") in (f"{name}_periphery_data", "${HOSTNAME}_periphery_data")
            and volume.get("driver", "local") == "local" and not volume.get("driver_opts"))


def harden_periphery(service):
    # Imported agents keep their image, data volume, identity and connection mode.
    # A host procfs bind exposes host processes and can block runtime sysctl setup.
    def host_proc(mount):
        if isinstance(mount, str):
            return mount.split(":")[:2] == ["/proc", "/proc"]
        return (isinstance(mount, dict) and mount.get("type") == "bind"
                and mount.get("source") == mount.get("target") == "/proc")

    service["volumes"] = [mount for mount in service["volumes"] if not host_proc(mount)]
    for index, mount in enumerate(service["volumes"]):
        if isinstance(mount, str):
            match = re.fullmatch(r"(.+):(/var/run/docker\.sock|/config/keys|/etc/localtime)(?::([^:]+))?", mount)
            if not match:
                continue
            source, target, mode = match.groups()
            if target == "/var/run/docker.sock":
                if mode not in (None, "ro", "rw"):
                    raise ValueError("Review the existing Periphery Docker socket mount options.")
                service["volumes"][index] = {
                    "type": "bind", "source": source, "target": target,
                    "read_only": True, "bind": {"create_host_path": False},
                }
            else:
                options = [item for item in (mode or "").split(",") if item not in ("", "rw", "ro")]
                service["volumes"][index] = f"{source}:{target}:" + ",".join(["ro", *options])
        elif isinstance(mount, dict) and mount.get("type") == "bind" and mount.get("target") in {
            "/var/run/docker.sock", "/proc", "/config/keys", "/etc/localtime",
        }:
            bind = require_type(mount.setdefault("bind", {}), dict, "Review the existing Periphery bind mounts.")
            mount["read_only"] = True
            bind["create_host_path"] = False
    for field, option in (("cap_drop", "NET_RAW"), ("security_opt", "no-new-privileges:true")):
        options = require_type(service.setdefault(field, []), list, f"Review the existing Periphery {field} settings.")
        if option not in options:
            options.append(option)


def remove_periphery(remote, name, apply):
    snapshot = remote(periphery=True, read=True)
    if snapshot.get("blockers"):
        return snapshot
    sources = {}
    for project, contents in snapshot["manifests"].items():
        model = compose_model(contents)
        if "komodo-agent" in model["services"]:
            sources[project] = model
    if not sources and not snapshot["container"]:
        return {"device": name, "services": [], "status": "absent"}
    if len(sources) != 1 or (snapshot["container"] and snapshot["project"] not in sources):
        raise ValueError("The installed Periphery agent does not match a single local Compose manifest.")
    project, model = sources.popitem()
    if model.get("name") != project or not local_periphery_volume(model, name):
        raise ValueError("Review the existing Periphery Compose project and service.")
    if project == "baseline" and "komodo-agent" in preserved_services(model):
        drop_preservation(model, {"komodo-agent"})
    agent = model["services"].pop("komodo-agent")
    env = agent["environment"]
    if (agent.get("container_name") != "komodo-agent"
            or not str(agent.get("image", "")).startswith("ghcr.io/moghtech/komodo-periphery:")
            or not (env.get("PERIPHERY_CONNECT_AS") in (name, "${HOSTNAME}")
                    or (project == "baseline" and "PERIPHERY_CONNECT_AS" not in env and env.get("PERIPHERY_PASSKEYS")))):
        raise ValueError("The Periphery Compose service does not match this host.")
    result = {"device": name, "project": project, "services": ["komodo-agent"]}
    if not apply:
        return {**result, "status": "preview"}
    contents = None
    if model["services"]:
        # A removal must not add restart policies or networks to other services.
        contents = yaml.dump(model, Dumper=ComposeDumper, sort_keys=False, width=4096)
    return remote(periphery=True, apply=True, project=project, compose=contents,
                  container=snapshot["container"], digests=snapshot["digests"])


def deploy_baseline(database, device, kinds, public_key, known_hosts, *, apply, remove=False, require_agents=False,
                    core_version=None):
    name = device["name"]
    if "periphery" in kinds and (not remove or len(kinds) != 1):
        raise ValueError("Select Periphery by itself with --remove.")
    targets = {service for kind in kinds if kind != "periphery" for service in group_services(device, kind)}
    if remove and not kinds:
        targets = AGENTS | {service for group in SERVICES.values() for service in group}
    nas = device["profile"] == NAS_PROFILE
    key = ssh.load_public_key(Path(public_key).expanduser())
    runs = RunStore(database)
    with device_lock(database, device), ssh.agent_identity(key) as identity:
        with ssh.connect(device, known_hosts, key=identity) as client:
            def remote(**fields):
                payload = json.dumps({"name": name, "stack": "baseline", **fields}).encode()
                response = json.loads(ssh.script(client, "platform_stack.py", payload, timeout=900, entware=nas,
                                                 max_output=4 * 1024 * 1024))
                if response.get("error"):
                    raise ValueError(response["error"])
                return response

            if "periphery" in kinds:
                return remove_periphery(remote, name, apply)
            snapshot = remote(read=True)
            existing = compose_model(snapshot["compose"])
            preserved = preserved_services(existing)
            if remove:
                drop_preservation(existing, targets)
                for service in targets:
                    existing["services"].pop(service, None)
                if "beszel-proxy" in targets:
                    existing.get("volumes", {}).pop("beszel_socket", None)
                if "glances-agent" in targets and "configs" in existing:
                    if "glances-agent" not in service_configs(existing, existing["services"]):
                        existing["configs"].pop("glances-agent", None)
                    if not existing["configs"]:
                        del existing["configs"]
                contents = (yaml.dump(existing, Dumper=ComposeDumper, sort_keys=False, width=4096)
                            if existing["services"] else None)
                return remote(remove=sorted(targets), compose=contents, apply=apply,
                              previous_digest=hashlib.sha256(snapshot["compose"].encode()).hexdigest())
            if name == "zero" and "beszel-agent" in preserved and shared_beszel_socket(existing):
                targets.discard("beszel-proxy")
            generated = targets - preserved
            model = load_template("baseline")
            if model.get("name") != "baseline" or not generated <= model["services"].keys():
                raise ValueError("The baseline template must retain its project name and required services.")
            desired = targets | existing["services"].keys()
            configs = service_configs(existing, existing["services"].keys() - generated)
            for key, config in service_configs(model, generated).items():
                if configs.setdefault(key, config) != config:
                    raise ValueError("The selected and retained services specify conflicting Compose configs.")
            if configs:
                model["configs"] = configs
            else:
                model.pop("configs", None)
            # Import the installed agent's actual storage before validating it. A new
            # Core agent brings its own volume definition from core_periphery_template.
            model.get("volumes", {}).pop("periphery_data", None)
            if "beszel-proxy" not in desired:
                model.get("volumes", {}).pop("beszel_socket", None)
            model["services"] = {key: spec for key, spec in model["services"].items() if key in generated}
            for service in existing["services"].keys() - generated - AGENTS:
                model["services"][service] = existing["services"][service]
            for extension in ("x-onboardrr-core-periphery", "x-onboardrr-core-volumes"):
                model.pop(extension, None)
            merge_agents(model, {"baseline": snapshot["compose"], **snapshot["agents"]})
            if preserved:
                # Imported projects can use external sockets, TLS and separate networks.
                # Never replace them with template defaults during a partial update.
                for section in ("volumes", "networks"):
                    if section in existing:
                        model.setdefault(section, {}).update(existing[section])
                model = {**existing, **model}
                for service in preserved:
                    model["services"][service] = existing["services"][service]
            if core_version and "komodo-agent" not in preserved:
                agent = core_periphery_template(core_version)
                current = model["services"].get("komodo-agent")
                if current is None:
                    model["services"].update(agent["services"])
                    model.setdefault("volumes", {}).update(agent["volumes"])
                elif "PERIPHERY_PASSKEYS" in current.get("environment", {}):
                    current["image"] = agent["services"]["komodo-agent"]["image"]
            if require_agents:
                missing_agents = sorted({"komodo-agent", "openbao-agent-compose"} - model["services"].keys())
                if missing_agents:
                    return {"device": name, "status": "blocked", "blockers": [
                        "Prepare these agents before deploying the complete baseline: " + ", ".join(missing_agents) + ".",
                    ]}
            selected = (targets | AGENTS) & model["services"].keys()
            if not selected:
                return {"device": name, "status": "skipped", "reason": "no-local-agents"}
            if "komodo-agent" in model["services"] and not local_periphery_volume(model, name):
                return {"device": name, "status": "blocked", "blockers": [
                    "Move the installed Periphery data to local storage with localize-storage before deploying baseline.",
                ]}
            if "komodo-agent" in model["services"] and "komodo-agent" not in preserved:
                harden_periphery(model["services"]["komodo-agent"])
            if conflicts := sorted(selected.intersection(snapshot.get("conflicts", ()))):
                return {"device": name, "status": "blocked", "blockers": [
                    "Retire the previous deployment of these services before applying baseline: " + ", ".join(conflicts) + ".",
                ]}
            managed = selected - preserved
            dynamic = {service: spec for service, spec in model["services"].items()
                       if service in managed and service != "komodo-agent"}
            updates = resolve_deployment_images({"services": dynamic}, target_architecture(client), name) if dynamic else {}
            for key in model["services"].keys() - preserved:
                service = model["services"][key]
                service["labels"] = {**labels_dict(service.get("labels")), "docker.stack": "baseline", "komodo.skip": ""}
            transport = {}
            if not preserved or "docker-api" in generated:
                address = stored_host_ipv4(name)
                transport = kuma_tcp_values({**device, "host": address} if address else device)
                validate_lan_address(transport["HOST_IP"])
            if preserved:
                # stack_payload normalizes Kuma labels, networks and restart policies.
                # A rerun must preserve those choices and the existing image pins.
                contents = (snapshot["compose"] if model == existing else
                            yaml.dump(model, Dumper=ComposeDumper, sort_keys=False, width=4096))
                request = {"compose": contents, "required": sorted(set(REQUIRED_VARIABLE.findall(contents))), "apply": apply}
            else:
                request = stack_payload(model, "baseline", name, apply)
                request.pop("stack")
                request.pop("name")
            request["kuma_tcp"] = transport
            request["baseline_values"] = {**transport, **(baseline_values(device, managed) if managed else {})}
            if "docker-api" in managed and "KUMA_DOCKER_ALLOWED_IPS" in request["required"]:
                request["baseline_values"].update(docker_proxy_clients())
            request["source_changes"] = {}
            for project, contents in snapshot["agents"].items():
                source = compose_model(contents)
                moved = source["services"].keys() & AGENTS & selected
                if not moved:
                    continue
                for service in moved:
                    source["services"].pop(service)
                request["source_changes"][project] = {
                    "digest": hashlib.sha256(contents.encode()).hexdigest(),
                    "compose": yaml.safe_dump(source, sort_keys=False) if source["services"] else None,
                }
            request["baseline_selected"] = sorted(selected)
            request["previous_digest"] = hashlib.sha256(snapshot["compose"].encode()).hexdigest()
            if apply and transport and (hosts := configured_openbao(mount="hosts")) is not None:
                ensure_host_value(hosts, name, "HOSTNAME", name)
                ensure_host_value(hosts, name, "IP", transport["HOST_IP"])
            result = remote(**request)
            if apply and result.get("status") == "running":
                from .zerobyte import sync_if_available

                result["zerobyte"] = sync_if_available(device, client, database=database,
                                                       identity=identity, known_hosts=known_hosts)
        if apply and result.get("status") == "running":
            run = runs.latest(name)
            if run:
                for kind in kinds:
                    runs.complete_component(run["id"], COMPONENTS[kind])
                if run["next_step"] == STEP and all(runs.component_completed(run["id"], key) for key in COMPONENTS.values()):
                    runs.complete_step(run["id"], STEP)
        return {**result, "image_updates": updates}


def sync_baseline_ipv4(device, known_hosts, address):
    from .linux import run_ssh_probe

    validate_lan_address(address)
    result = run_ssh_probe(device, known_hosts, "platform_stack.py", address=address, timeout=900,
                           payload={"name": device["name"], "stack": "baseline", "sync_ip": address})
    if result.get("error"):
        raise ValueError(result["error"])
    return result
