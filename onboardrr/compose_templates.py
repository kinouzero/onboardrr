"""Read the editable Compose manifests bundled with provisioning."""

import json
import os
import re
from copy import deepcopy
from pathlib import Path

import yaml

from .linux import PROVISIONING

COMPOSE_TEMPLATES = PROVISIONING / "templates/compose"
VARIABLE = re.compile(r"(?<!\$)\$\{([A-Z][A-Z0-9_]*)\}")
DOCKER_PROXY_SOURCE = "${ONBOARDRR_DOCKER_PROXY_CODE}"


class DuplicateTemplateKey(ValueError):
    """A template contains the same explicit key twice."""


class TemplateLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Reject duplicate explicit keys before PyYAML resolves Compose merge overrides."""

    def __init__(self, stream):
        super().__init__(stream)
        self._flattened = set()

    def flatten_mapping(self, node):
        # PyYAML also calls this for inline merges. Shared anchors must only
        # be checked before their inherited keys are expanded in place.
        if node in self._flattened:
            return
        self._flattened.add(node)
        seen = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode):
                raise yaml.YAMLError
            if key.tag == "tag:yaml.org,2002:merge":
                name = (key.tag,)
            elif key.tag == "tag:yaml.org,2002:value":
                name = key.value
            else:
                name = self.construct_object(key)
            if name in seen:
                raise DuplicateTemplateKey(f"Duplicate Compose template key on line {key.start_mark.line + 1}.")
            seen.add(name)
        super().flatten_mapping(node)


def template_directory():
    override = os.environ.get("ONBOARDRR_COMPOSE_TEMPLATES_DIR")
    return Path(override).expanduser().resolve() if override else COMPOSE_TEMPLATES


def read_template(name):
    path = template_directory() / f"{name}.yml"
    try:
        return path.read_text()
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Could not read Compose template {path}.") from error


def load_template(name):
    content = read_template(name)
    try:
        model = yaml.load(content, Loader=TemplateLoader)
    except DuplicateTemplateKey:
        raise
    except (yaml.YAMLError, ValueError, TypeError, LookupError, OverflowError, RecursionError):
        # Constructors for invalid tagged scalars can include the value in their exception.
        raise ValueError(f"Invalid YAML in Compose template {name}.yml.") from None
    services = model.get("services") if isinstance(model, dict) else None
    if (not isinstance(services, dict) or not services
            or any(not isinstance(key, str) or not isinstance(spec, dict) for key, spec in services.items())):
        raise ValueError(f"Compose template {name}.yml must define services.")
    # YAML merges share nested objects. Each service needs its own copy for role-specific edits.
    model["services"] = {key: deepcopy(spec) for key, spec in services.items()}
    if name == "baseline":
        source = None
        for service in ("beszel-proxy", "docker-api"):
            proxy = model["services"].get(service)
            command = proxy.get("command") if isinstance(proxy, dict) else None
            if not isinstance(command, list) or DOCKER_PROXY_SOURCE not in command:
                continue
            if source is None:
                try:
                    source = (COMPOSE_TEMPLATES / "docker_monitor_proxy.py").read_text()
                except (OSError, UnicodeError) as error:
                    raise ValueError("Could not read the bundled Docker monitoring filter.") from error
                if not source.strip():
                    raise ValueError("The bundled Docker monitoring filter is empty.")
            proxy["command"] = [source if item == DOCKER_PROXY_SOURCE else item for item in command]
    return model


def resolve_values(value, variables):
    if isinstance(value, str):
        exact = VARIABLE.fullmatch(value)
        if exact and exact[1] in variables:
            return variables[exact[1]]
        return VARIABLE.sub(lambda match: str(variables.get(match[1], match[0])), value)
    if isinstance(value, list):
        return [resolve_values(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: resolve_values(item, variables) for key, item in value.items()}
    return value


def periphery_source():
    baseline = load_template("baseline")
    if (not isinstance(baseline.get("volumes"), dict)
            or not baseline["services"].get("komodo-agent", {}).get("image")):
        raise ValueError("Compose template baseline.yml must define volumes and the komodo-agent image.")
    baseline["volumes"].pop("beszel_socket", None)
    return baseline


def periphery_template():
    baseline = periphery_source()
    return {"name": "komodo", "networks": {"default": {"external": True, "name": "${HOSTNAME}"}},
            "services": {"komodo-agent": baseline["services"]["komodo-agent"]},
            "volumes": baseline["volumes"]}


def core_periphery_template(version):
    baseline = periphery_source()
    core = baseline.get("x-onboardrr-core-periphery")
    if not isinstance(core, dict) or not core:
        raise ValueError("Compose template baseline.yml must define x-onboardrr-core-periphery for Komodo Core.")
    base = baseline["services"]["komodo-agent"]
    image = resolve_values(base["image"], {"KOMODO_VERSION": version})
    service = {**base, **core, "image": image}
    return {"services": {"komodo-agent": service}, "volumes": baseline["volumes"]}


def openbao_agent_template():
    baseline = load_template("baseline")
    agents = ("openbao-agent-compose", "openbao-agent-komodo")
    if not all(baseline["services"].get(name, {}).get("image") for name in agents):
        raise ValueError("Compose template baseline.yml must define both OpenBao agents and their images.")
    return {"name": "secrets", "services": {name: baseline["services"][name] for name in agents}}


def nas_openbao_template(device, url, address):
    model = resolve_values(openbao_agent_template(), {"HOSTNAME": device, "URL_BAO": url.replace("$", "$$")})
    label = ", ".join(json.dumps(item) for item in (device, address))
    for service in model["services"].values():
        labels = service.setdefault("labels", {})
        if not isinstance(labels, dict) or any(not isinstance(key, str) for key in labels):
            raise ValueError("Use label mappings for OpenBao agents in baseline.yml.")
        labels["kuma.__docker"] = label
    return model
