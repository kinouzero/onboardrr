"""Install optional platform stacks from the bundled Compose templates."""

import hashlib
import json
import re
from pathlib import Path

import yaml

from . import ssh
from .compose_templates import load_template
from .deployment_images import (
    deployment_observations,
    resolve_deployment_images,
    target_architecture,
)
from .http_json import HttpTransportError
from .inventory import NAS_PROFILE, PROFILE, PROFILES, SERVER_PROFILE
from .kuma import kuma_tcp_values
from .recovery_reviews import protect_reviewed_projects
from .storage import device_lock

OPENBAO_SERVICES = ("openbao", "openbao-postgres")
PLATFORM_STACKS = {
    "openbao": OPENBAO_SERVICES,
    "authentik": ("authentik-postgres", "authentik-server", "authentik-worker"),
    "komodo": ("komodo", "komodo-ferretdb", "komodo-postgres"),
    "pangolin": ("pangolin", "pangolin-gerbil", "pangolin-postgres", "pangolin-traefik"),
}
PLATFORM_PROFILES = {
    "openbao": (PROFILE, SERVER_PROFILE),
    "authentik": PROFILES,
    "komodo": PROFILES,
    "pangolin": PROFILES,
}
REQUIRED_VARIABLE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?\?[^}]*)?\}")


def stack_template(stack):
    if stack not in PLATFORM_STACKS:
        raise ValueError("Select OpenBao, Authentik, Komodo, or Pangolin.")
    project = "secrets" if stack == "openbao" else stack
    model = load_template(stack)
    if model.get("name") != project or not set(PLATFORM_STACKS[stack]) <= model["services"].keys():
        raise ValueError(f"Compose template {stack}.yml must keep its project name and required services.")
    return model


class ComposeDumper(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, indentless=False)

    def ignore_aliases(self, data):
        return True

    def represent_mapping(self, tag, mapping, flow_style=None):
        node = super().represent_mapping(tag, mapping, flow_style)
        for key, value in node.value:
            if key.value == "healthcheck" and isinstance(value, yaml.MappingNode):
                for field, test in value.value:
                    if field.value == "test" and isinstance(test, yaml.SequenceNode):
                        test.flow_style = True
        return node


def platform_compose(model, *, preserve_restart=False):
    services = {}
    for name, source in sorted(model["services"].items()):
        service = dict(source)
        environment = service.get("environment")
        if isinstance(environment, dict):
            service["environment"] = dict(sorted(environment.items()))
        elif isinstance(environment, list):
            service["environment"] = sorted(environment, key=lambda item: item.partition("=")[0])
        if "network_mode" not in service:
            service.setdefault("networks", ["default"])
        if not preserve_restart or "restart" not in service:
            service["restart"] = "always"
        services[name] = dict(sorted(service.items()))

    sections = []
    for key, value in model.items():
        if key == "services":
            blocks = [yaml.dump({name: service}, Dumper=ComposeDumper, sort_keys=False, width=4096).rstrip()
                      for name, service in services.items()]
            sections.append("services:\n" + "\n\n".join(
                "\n".join("  " + line for line in block.splitlines()) for block in blocks
            ))
        else:
            sections.append(yaml.dump({key: value}, Dumper=ComposeDumper, sort_keys=False, width=4096).rstrip())
    return "\n\n".join(sections) + "\n"


PANGOLIN_PORT_ALIASES = {
    "80": "PANGOLIN_HTTP_PORT",
    "443": "PANGOLIN_HTTPS_PORT",
    "21820/udp": "PANGOLIN_EXTRA_UDP_PORT",
    "51820/udp": "PANGOLIN_WIREGUARD_PORT",
}


def pangolin_published_ports(gerbil):
    ports = []
    for item in gerbil.get("ports", []):
        if isinstance(item, str):
            published, _, target = item.partition(":")
            if published.isdecimal() and (alias := PANGOLIN_PORT_ALIASES.get(target)):
                item = f"${{{alias}:-{published}}}:{target}"
        ports.append(item)
    gerbil["ports"] = ports


def stack_payload(model, stack, name, apply):
    services = model["services"]
    if stack == "pangolin" and (gerbil := services.get("pangolin-gerbil")):
        pangolin_published_ports(gerbil)
    probe_ports = {
        "komodo": {"komodo": {"9120": "KOMODO_PORT"}},
        "pangolin": {"pangolin-gerbil": {"3003": "GERBIL_PORT"}},
    }
    for service, ports in probe_ports.get(stack, {}).items():
        test = services.get(service, {}).get("healthcheck", {}).get("test")
        if isinstance(test, list):
            for index, argument in enumerate(test):
                if isinstance(argument, str):
                    for port, alias in ports.items():
                        argument = re.sub(rf"(127\.0\.0\.1[:/]|localhost:){port}(?![0-9])",
                                          rf"\g<1>${{{alias}}}", argument)
                    test[index] = argument
    for service in services.values():
        labels = service.get("labels", {})
        if "kuma.__docker" in labels:
            labels["kuma.__docker"] = '"${HOSTNAME}", "${HOST_IP}"'
    compose = yaml.safe_dump(model, sort_keys=False) if stack == "openbao" else platform_compose(model)
    request = {"name": name, "stack": stack, "compose": compose,
               "required": sorted(set(REQUIRED_VARIABLE.findall(compose))), "apply": apply}
    if stack == "komodo":
        from .linux import PROVISIONING

        request["watcher"] = (PROVISIONING / "roles/linux/files/watch-komodo-core.sh").read_text()
    return request


def merge_openbao(model, current):
    if not current:
        return model
    try:
        existing = yaml.safe_load(current)
        services = existing["services"]
        if existing["name"] != "secrets" or not isinstance(services, dict) or not services:
            raise ValueError
        names = set(services)
        if names <= {"openbao-agent-compose", "openbao-agent-komodo"}:
            for name, service in model["services"].items():
                services.setdefault(name, service)
            for key, value in model.items():
                if key in ("name", "services"):
                    continue
                if key in existing:
                    if not isinstance(existing[key], dict) or not isinstance(value, dict):
                        raise ValueError
                    if any(name in existing[key] and existing[key][name] != item for name, item in value.items()):
                        raise ValueError
                    existing[key].update(value)
                else:
                    existing[key] = value
        elif not set(OPENBAO_SERVICES) <= names:
            raise ValueError
    except (KeyError, TypeError, ValueError, yaml.YAMLError) as error:
        raise ValueError("Review the existing compose.openbao.yml before adding OpenBao Server.") from error
    return existing


def keep_ferretdb_state(model):
    mounts = model["services"]["komodo-ferretdb"].get("volumes", [])
    previous = "${HOME}/.config/docker/komodo/db/ferretdb:/state"
    if previous in mounts:
        return
    if "ferretdb_state:/state" not in mounts:
        raise ValueError("Check the custom FerretDB mount against the existing local state.")
    mounts[mounts.index("ferretdb_state:/state")] = previous
    model["volumes"].pop("ferretdb_state")


def install_stack(database, device, stack, public_key, known_hosts, *, apply, prepare_agent):
    if device["profile"] not in PLATFORM_PROFILES.get(stack, ()):
        raise ValueError(f"Installing {stack} is unavailable for the {device['profile']} profile.")
    protect_reviewed_projects(device, [{"name": stack}])
    model = stack_template(stack)
    key = ssh.load_public_key(Path(public_key).expanduser())
    nas = device["profile"] == NAS_PROFILE
    backend = None
    if stack == "komodo":
        payload = json.dumps({"name": device["name"], "stack": stack, "probe": True}).encode()
        with ssh.agent_identity(key) as identity, ssh.connect(device, known_hosts, key=identity) as client:
            probe = json.loads(ssh.script(client, "platform_stack.py", payload, entware=nas))
        if probe.get("error"):
            raise ValueError(probe["error"])
        if probe.get("blockers"):
            return {"device": device["name"], "stack": stack, "blockers": probe["blockers"]}
        backend = probe["backend"]
        if probe.get("ferretdb_bind"):
            keep_ferretdb_state(model)
    # Preparation takes its own device lock before the Compose transaction.
    if apply and stack != "openbao":
        prepare_agent()
    with (
        device_lock(database, device),
        ssh.agent_identity(key) as identity,
        ssh.connect(device, known_hosts, key=identity) as client,
    ):
        def run(payload):
            result = json.loads(ssh.script(client, "platform_stack.py", json.dumps(payload).encode(),
                                           timeout=900, entware=device["profile"] == NAS_PROFILE))
            if result.get("error"):
                raise ValueError(result["error"])
            return result

        kuma_tcp = kuma_tcp_values(device)
        if stack == "openbao":
            current = run({"name": device["name"], "stack": stack, "read": True}).get("compose", "")
            merged = merge_openbao(model, current)
            images = {}
            if merged["services"]["openbao"] is model["services"]["openbao"]:
                try:
                    observations = deployment_observations()
                except HttpTransportError:
                    # The secret store may be offline while bootstrapping its own server.
                    observations = []
                images = resolve_deployment_images(model, target_architecture(client), device["name"],
                                                  observations=observations)
            model = merged
            request = stack_payload(model, stack, device["name"], apply)
            request["kuma_tcp"] = kuma_tcp
            request["previous_digest"] = hashlib.sha256(current.encode()).hexdigest()
            return {**run(request), "services": list(model["services"]), "image_updates": images}
        images = resolve_deployment_images(model, target_architecture(client), device["name"])
        request = stack_payload(model, stack, device["name"], apply)
        request["kuma_tcp"] = kuma_tcp
        if backend:
            request["backend"] = backend
            request["ferretdb_bind"] = probe.get("ferretdb_bind", False)
        result = {**run(request), "image_updates": images}
        if stack == "komodo":
            # Local Periphery must follow the Core image version.
            image = model["services"]["komodo"]["image"]
            version = image.rsplit(":", 1)[-1]
            if re.fullmatch(r"\d+\.\d+\.\d+", version):
                result["periphery_version"] = version
        return result
