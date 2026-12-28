"""Register local Glances agents and maintain existing Komodo enrollments."""

import http.client
import json
import os
import re
import subprocess
from pathlib import Path
from time import monotonic, sleep

import yaml

from .http_json import HttpStatusError
from .image_versions import labels_dict
from .inventory import HOST_LABEL
from .linux import trusted_ssh_target
from .monitoring import variable_bindings
from .runtime import system_environment
from .secrets import configured_openbao, stored_host_ipv4
from .stacks import (
    ASSIGNMENT,
    MONGO_ID,
    host_ip_variable,
    validate_lan_address,
    wait_update,
)
from .storage import connect, provisioning_lock

AGENT = "glances-agent"
OWNER = "onboardrr.glances.device"
HUB_SERVICES = ["glances", "glances-gateway"]
SOURCE_FIELDS = ("file_contents", "environment")

AGENT_PROBE = """export PATH="$HOME/.config/onboardrr/bin:/opt/bin:$PATH"
if [ -f "$HOME/.docker/compose/compose.baseline.yml" ]; then echo baseline; else echo other; fi
docker --host unix:///var/run/docker.sock ps --all --format '{{.Names}}|{{.State}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project.config_files"}}'"""


def agent_project(device, address, known_hosts, public_key):
    """Distinguish a local agent, a Komodo project and an incomplete baseline."""
    host, options = trusted_ssh_target(device, known_hosts or Path.home() / ".ssh/known_hosts", address)
    if public_key:
        options.extend(["-o", "IdentitiesOnly=yes", "-i", str(public_key)])
    try:
        result = subprocess.run(
            ["ssh", *options, "-o", "ConnectTimeout=6", "-p", str(device["ssh_port"]),
             "-l", device["ssh_user"], "--", host, AGENT_PROBE],
            capture_output=True, text=True, timeout=22, check=True, env=system_environment(),
        )
        marker, *rows = result.stdout.splitlines()
        if marker not in ("baseline", "other"):
            raise ValueError
        baseline = marker == "baseline"
        found = None
        for row in rows:
            name, state, project, service, files = row.split("|")
            baseline |= project == "baseline"
            if AGENT not in (name, service):
                continue
            if found or not project or name != AGENT or service != AGENT:
                raise ValueError
            if project == "baseline" and (marker != "baseline" or state != "running"
                                           or not files.endswith("/.docker/compose/compose.baseline.yml") or "," in files):
                raise ValueError
            found = project
        return baseline, found
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("Check SSH access, Docker and the Glances agent's Compose project before retrying.") from error


def glances_port(bao):
    if bao is None:
        raise ValueError("Configure OpenBao for Glances.")
    try:
        value, = bao.read("glances/PORT", "value")
    except HttpStatusError as error:
        if error.status == 403:
            raise ValueError("Grant the Onboardrr OpenBao policy read access to services/glances/PORT.") from error
        raise
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= (port := int(value)) <= 65535:
        raise ValueError("Set a valid Glances port in OpenBao.")
    return port


def read_registration(database, device_id):
    with connect(database) as connection:
        row = connection.execute("SELECT registration FROM glances_enrollments WHERE device_id = ?", (device_id,)).fetchone()
    return json.loads(row["registration"]) if row else None


def save_registration(database, device_id, record):
    with connect(database, write=True) as connection:
        if record is None:
            connection.execute("DELETE FROM glances_enrollments WHERE device_id = ?", (device_id,))
        else:
            connection.execute(
                """INSERT INTO glances_enrollments VALUES (?, ?) ON CONFLICT(device_id)
                   DO UPDATE SET registration = excluded.registration""", (device_id, json.dumps(record)),
            )


def stack_config(stack):
    config = stack.get("config")
    if not isinstance(config, dict) or any(
        config.get(key) is not None and not isinstance(config[key], str) for key in SOURCE_FIELDS
    ):
        raise ValueError("Komodo returned an invalid Glances stack configuration.")
    if (not config.get("project_name") or any(config.get(key) for key in (
        "repo", "linked_repo", "files_on_host", "swarm_id", "destroy_before_deploy",
        "run_build", "skip_secret_interp", "file_paths", "additional_env_files",
    )) or any(value and (not isinstance(value, dict) or any(value.values()))
              for value in (config.get("pre_deploy"), config.get("post_deploy")))):
        raise ValueError("Glances requires an inline Komodo Compose stack without deployment hooks.")
    return {key: config.get(key) or "" for key in SOURCE_FIELDS}


def stack_id(row):
    identifier = row.get("_id") if isinstance(row, dict) else None
    value = identifier.get("$oid") if isinstance(identifier, dict) else None
    if not isinstance(value, str) or not MONGO_ID.fullmatch(value):
        raise ValueError("Komodo did not return a valid Glances stack ID.")
    return value


def same_stack_scope(row, expected):
    return (row.get("name") == expected["name"] and not row.get("template")
            and all(row["config"].get(key) == expected["config"].get(key) for key in ("server_id", "project_name")))


def confirm_stack(row, expected, changes):
    saved = stack_config(row)
    if (not same_stack_scope(row, expected)
            or saved["file_contents"].rstrip() != changes["file_contents"].rstrip()
            or saved["environment"] != changes["environment"]):
        raise ValueError("Komodo did not confirm the Glances stack configuration.")


def mapping(node, key):
    if not isinstance(node, yaml.MappingNode):
        return None
    return next((value for name, value in node.value if name.value == key), None)


class ComposeDumper(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


class HealthcheckCommand(list):
    pass


ComposeDumper.add_representer(HealthcheckCommand, lambda dumper, value: dumper.represent_sequence(
    "tag:yaml.org,2002:seq", value, flow_style=True,
))


def dump_yaml(value):
    return yaml.dump(value, Dumper=ComposeDumper, sort_keys=True, width=140)


def line_start(source, mark):
    return len(source) if mark.index == len(source) else mark.index - mark.column


def patch_entries(source, section, entries):
    """Edit a top-level YAML mapping while preserving unrelated source."""
    expected = yaml.safe_load(source)
    current = expected.setdefault(section, {})
    for name, value in entries.items():
        root = yaml.compose(source)
        parent = mapping(root, section)
        if parent is None:
            if value is not None:
                source = dump_yaml({section: {name: value}}) + "\n" + source
                current[name] = value
            continue
        if not isinstance(parent, yaml.MappingNode) or parent.flow_style:
            raise ValueError(f"Use block mapping syntax for Compose {section}.")
        keys = parent.value
        matches = [(index, key) for index, (key, _) in enumerate(keys) if key.value == name]
        if len(matches) > 1:
            raise ValueError(f"Compose {section} contains more than one {name} entry.")
        row = matches[0][0] if matches else next((i for i, (key, _) in enumerate(keys) if key.value > name), len(keys))
        if value is None and not matches:
            continue
        if value is None:
            current.pop(name)
        else:
            current[name] = value
        if not current:
            section_key = next(key for key, _ in root.value if key.value == section)
            start_mark = section_key.start_mark
            end_mark = parent.end_mark
        else:
            start_mark = keys[row][0].start_mark if row < len(keys) else parent.end_mark
            next_row = row + bool(matches)
            end_mark = keys[next_row][0].start_mark if next_row < len(keys) else parent.end_mark
        insertion = ""
        if value is not None:
            prefix = " " * keys[0][0].start_mark.column
            insertion = "\n".join(prefix + line if line else "" for line in dump_yaml({name: value}).splitlines()) + "\n\n"
        start, end = line_start(source, start_mark), line_start(source, end_mark)
        if matches:
            trailing = source[start:end].splitlines(keepends=True)
            while len(trailing) > 1 and (not trailing[-1].strip() or trailing[-1].lstrip().startswith("#")):
                end -= len(trailing.pop())
        if start and source[start - 1] != "\n" and insertion:
            insertion = "\n" + insertion
        source = source[:start] + insertion + source[end:]
    if not current:
        expected.pop(section)
    if yaml.safe_load(source) != expected:
        raise ValueError(f"Could not safely edit the Compose {section} mapping.")
    return source


def agent_template(komodo, owner):
    template = komodo._request("/read", "GetStack", {"stack": "stack-monitoring"})
    model = yaml.safe_load(stack_config(template)["file_contents"])
    service = model["services"][AGENT]
    config = model["configs"][AGENT]
    if service.get("container_name") != AGENT or service.get("network_mode") != "host" or "content" not in config:
        raise ValueError("Review the Glances agent in the Komodo stack-monitoring template.")
    service["labels"] = {**labels_dict(service.get("labels")), OWNER: owner}
    command = service["healthcheck"]["test"]
    if isinstance(command, list):
        service["healthcheck"]["test"] = HealthcheckCommand(command)
    elif not isinstance(command, str) or not command.strip():
        raise ValueError("Review the Glances agent healthcheck in the Komodo stack-monitoring template.")
    return service, config


def hub_source(config, name, slot=None, *, remove=False):
    source = config["file_contents"]
    model = yaml.safe_load(source)
    blocks = model["configs"]
    central = blocks["glances-central"]["content"]
    gateway = blocks["glances-gateway"]["content"]
    key = host_ip_variable(name)
    target = "${" + key + "}"
    entries = re.findall(r"(?m)^server_(\d+)_(\w+)\s*=\s*(\S+)\s*$", central)
    existing = [int(index) for index, field, value in entries if field == "alias" and value == name]
    address_slots = [int(index) for index, field, value in entries if field == "name" and value == target]
    routes = re.findall(rf"(?ms)^[ \t]*location /hosts/{re.escape(name)}/ \{{\n.*?^[ \t]*\}}", gateway)
    used = {int(index) for index, _, _ in entries}
    if len(existing) > 1 or len(routes) > 1 or address_slots != existing:
        raise ValueError("The Glances hub has conflicting entries for this host.")
    if slot is None:
        slot = existing[0] if existing else next((index for index in range(1, 256) if index not in used), None)
    if slot is None:
        raise ValueError("The Glances server list is full.")
    fields = {"alias": name, "name": target, "port": "${GLANCES_PORT}", "protocol": "rest"}
    actual = [(field, value) for index, field, value in entries if int(index) == slot]
    route = f"location /hosts/{name}/ {{\n        proxy_pass http://{target}:${{GLANCES_PORT}}/;\n    }}"
    if existing and (existing != [slot] or len(actual) != len(fields) or dict(actual) != fields):
        raise ValueError("The existing Glances server entry differs from the expected configuration.")
    if routes and routes[0].strip() != route:
        raise ValueError("The existing Glances gateway route differs from the expected configuration.")
    if (actual and not existing and not remove) or bool(existing) != bool(routes):
        raise ValueError("The Glances server entry and gateway route conflict.")
    if remove and existing:
        central = re.sub(rf"(?m)^server_{slot}_[a-z]+[ \t]*=.*\n?", "", central)
        gateway = gateway.replace(routes[0], "", 1)
    elif not remove and not existing:
        if not re.search(r"(?m)^\[serverlist\]\s*$", central) or not gateway.rstrip().endswith("}"):
            raise ValueError("The Glances hub is missing its server list or gateway configuration.")
        central = re.sub(r"(?m)^\[serverlist\][ \t]*$", "[serverlist]\n" + "\n".join(
            f"server_{slot}_{field} = {value}" for field, value in fields.items()), central, count=1)
        gateway = gateway.rstrip()[:-1].rstrip() + "\n\n    " + route + "\n}\n"
    if remove != bool(existing):
        updated = source
    else:
        # Edit only the two existing content scalars, leaving other configs and services untouched.
        root = mapping(yaml.compose(source), "configs")
        edits = []
        for config_name, content in (("glances-central", central), ("glances-gateway", gateway)):
            item = mapping(root, config_name)
            node = mapping(item, "content")
            if not isinstance(node, yaml.ScalarNode) or not node.value:
                raise ValueError(f"Define {config_name} content directly in the Glances hub stack.")
            key_node = next(k for k, _ in item.value if k.value == "content")
            line_indent = " " * (key_node.start_mark.column + 2)
            block = "|\n" + "".join(line_indent + line + "\n" for line in content.rstrip("\n").splitlines())
            edits.append((node.start_mark.index, node.end_mark.index, block))
            blocks[config_name]["content"] = content.rstrip("\n") + "\n"
        updated = source
        for start, end, block in sorted(edits, reverse=True):
            updated = updated[:start] + block + updated[end:]
        if yaml.safe_load(updated) != model:
            raise ValueError("Could not safely edit the Glances hub configuration.")
    return updated, slot, bool(existing)


def remove_binding(environment, source, key):
    if re.search(rf"\$\{{?{re.escape(key)}\b", source):
        return environment
    return re.sub(rf"(?m)^{re.escape(key)}[ \t]*=[ \t]*\[\[{re.escape(key)}\]\][ \t]*\n?", "", environment)


def require_aliases(komodo, required, *, wait=False):
    deadline = monotonic() + (90 if wait else 0)
    while True:
        missing = required - set(komodo._request("/read", "ListSecrets", {}))
        if not missing:
            return
        if monotonic() >= deadline:
            raise ValueError("Publish the following OpenBao aliases to Komodo: " + ", ".join(sorted(missing)) + ".")
        sleep(3)


def health_json(address, port, path, *, missing=False):
    connection = http.client.HTTPConnection(address, port, timeout=4)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if missing and response.status == 404:
            return None
        if response.status != 200:
            raise ValueError("The Glances endpoint is not ready.")
        content = response.read(262145)
        if len(content) > 262144:
            raise ValueError("The Glances response exceeds the expected size.")
        payload = json.loads(content)
        if missing and payload is None:
            raise ValueError("Only a missing Glances route confirms detachment.")
        return payload
    finally:
        connection.close()


def await_hub(address, port, name, expected_address=None):
    deadline = monotonic() + 60
    while monotonic() < deadline:
        try:
            rows = health_json(address, port, "/api/4/serverslist")
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) and isinstance(row.get("alias"), str) for row in rows
            ):
                raise ValueError("Glances returned an invalid server list.")
            # Ensure the installed gateway routes to the same host as the server list.
            status = health_json(address, port, f"/hosts/{name}/api/4/status", missing=True)
            matches = [row for row in rows if row.get("alias") == name]
            if expected_address is None and not matches and status is None:
                return
            if (expected_address and len(matches) == 1 and matches[0].get("ip") == expected_address
                    and matches[0].get("status") == "ONLINE" and isinstance(status, dict) and status.get("version")):
                return
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            pass
        sleep(2)
    raise ValueError("The Glances hub has not applied the registration. Retry the operation.")


def agent_ready(address, port):
    try:
        status = health_json(address, port, "/api/4/status")
        return isinstance(status, dict) and bool(status.get("version"))
    except (OSError, ValueError, http.client.HTTPException):
        return False


def await_agent(address, port):
    deadline = monotonic() + 60
    while not agent_ready(address, port):
        if monotonic() >= deadline:
            raise ValueError("The Glances agent is unreachable on its OpenBao LAN address. Retry after it starts.")
        sleep(2)


class Enrollment:
    def __init__(self, komodo, database, device):
        self.komodo, self.database, self.device = komodo, database, device
        self.name, self.owner = device["name"], device["id"]
        if not HOST_LABEL.fullmatch(self.name):
            raise ValueError("Use a DNS label for the Glances host name.")

    def call(self, action, params, route="/read"):
        return self.komodo._request(route, action, params)

    def stack(self, identifier):
        row = self.call("GetStack", {"stack": identifier})
        actual = stack_id(row)
        if MONGO_ID.fullmatch(identifier) and actual != identifier:
            raise ValueError("The Komodo stack identity changed during the Glances operation.")
        config = row.get("config")
        if not isinstance(config, dict) or not config.get("server_id"):
            raise ValueError("Komodo returned an invalid Glances stack configuration.")
        return row

    def save(self, record):
        save_registration(self.database, self.owner, record)

    def verify_stack(self, row, original):
        latest = self.stack(row["_id"]["$oid"])
        if stack_config(latest) != original or not same_stack_scope(latest, row):
            raise ValueError("The Komodo stack changed concurrently. Retry Glances enrollment.")

    def write(self, row, original, changes):
        identifier = row["_id"]["$oid"]
        self.verify_stack(row, original)
        patch = {key: value for key, value in changes.items() if original[key] != value}
        if not patch:
            return
        updated = self.call("UpdateStack", {"id": identifier, "config": patch}, "/write")
        if stack_id(updated) != identifier:
            raise ValueError("The Komodo stack identity changed during the Glances operation.")
        confirm_stack(updated, row, changes)

    def execute(self, action, identifier, services, **options):
        result = self.call(action, {"stack": identifier, "services": services, **options}, "/execute")
        wait_update(self.komodo, result, monotonic() + 180)

    def run(self, *, apply=False, remove=False, ipv4=None, known_hosts=None, public_key=None):
        record = read_registration(self.database, self.owner)
        if remove and not record:
            return {"status": "absent", "device": self.name}
        hub_name = os.environ.get("ONBOARDRR_MONITORING_STACK", "zero-monitoring")
        hub = self.stack(hub_name)
        hub_id, hub_config = hub["_id"]["$oid"], stack_config(hub)
        servers = self.call("ListServers", {"limit": 0})
        targets = [row for row in servers if row["name"] == self.name]
        hubs = [row for row in servers if row["id"] == hub["config"]["server_id"]]
        if len(hubs) != 1 or hubs[0]["name"] == self.name:
            raise ValueError("Select a secondary Glances host, not the Glances hub.")
        if (len(targets) != 1 or targets[0]["info"].get("state") != "Ok"
                or hubs[0]["info"].get("state") != "Ok"):
            raise ValueError("Connect the target and the Glances hub to Komodo before continuing.")
        server_id = targets[0]["id"]
        if record and (record["hub"] != hub_id or record["server"] != server_id or record["name"] != self.name):
            raise ValueError("The Glances enrollment no longer matches its recorded resources.")
        key = host_ip_variable(self.name)
        hub_address = stored_host_ipv4(hubs[0]["name"])
        validate_lan_address(hub_address)
        port = glances_port(configured_openbao(mount="services"))
        address = record["address"] if remove else stored_host_ipv4(self.name)
        validate_lan_address(address)
        if (ipv4 and ipv4 != address) or (not remove and record and record["address"] != address):
            raise ValueError("The Glances address differs from the recorded OpenBao host address.")
        route = {"device": self.name, "address": address}
        stack_name = f"{self.name}-monitoring"
        # A local receipt owns only the hub changes. The agent can already be
        # gone when the caller disconnects a host from central monitoring.
        if remove and not record["agent"]:
            baseline, project = False, None
            local = record.get("local_agent", False)
        else:
            baseline, project = agent_project(self.device, address, known_hosts, public_key)
            local = project == "baseline"
        scopes = [] if local else self.call("ListStacks", {"limit": 0})
        candidates = [item for item in scopes if item["name"] == stack_name]
        if len(candidates) > 1:
            raise ValueError("More than one Komodo stack matches the Glances target.")
        target = self.stack(candidates[0]["id"]) if candidates else None
        target_id = target["_id"]["$oid"] if target else None
        if target and (target.get("name") != stack_name or target["config"].get("server_id") != server_id
                       or target.get("template")):
            raise ValueError("The target monitoring stack belongs to a different Komodo server.")
        if record and record.get("stack") and target_id and record["stack"] != target_id:
            raise ValueError("The recorded Glances stack was replaced.")
        target_config = stack_config(target) if target else None
        target_model = yaml.safe_load(target_config["file_contents"]) if target else {"services": {}}
        if (not isinstance(target_model, dict) or not isinstance(target_model.get("services"), dict)
                or not all(isinstance(service, dict) for service in target_model["services"].values())):
            raise ValueError("Review the Compose services in the target Glances stack configuration.")
        old_agent = target_model["services"].get(AGENT)
        if not local and project and (old_agent is None or project != target["config"]["project_name"]):
            raise ValueError("The running Glances agent does not match the target monitoring stack.")
        if not remove and not local and ((baseline and old_agent is None) or (record and record.get("local_agent"))):
            raise ValueError("Start the Glances agent in the local monitoring baseline before registering it.")
        owned_agent = bool(record and record["agent"] and old_agent
                           and labels_dict(old_agent.get("labels")).get(OWNER) == self.owner)
        if old_agent and not owned_agent and record and record["agent"]:
            raise ValueError("The recorded Glances agent is no longer owned by Onboardrr.")
        create_agent = not local and old_agent is None
        if not remove and record and not record["agent"] and create_agent:
            raise ValueError("The reused Glances agent is missing. Review its monitoring stack before retrying.")

        if remove and not record["central"]:
            source, slot, registered = hub_config["file_contents"], record["slot"], False
        else:
            source, slot, registered = hub_source(hub_config, self.name, record["slot"] if record else None, remove=remove)
        if remove:
            if not apply:
                return {**route, "status": "preview", "remove_agent": owned_agent, "remove_registration": record["central"]}
            if record["central"]:
                environment = hub_config["environment"]
                if record["binding"]:
                    environment = remove_binding(environment, source, key)
                if source != hub_config["file_contents"] or environment != hub_config["environment"] or record["pending"]:
                    record["pending"] = True
                    self.save(record)
                    self.write(hub, hub_config, {"file_contents": source, "environment": environment})
                    self.execute("DeployStack", hub_id, HUB_SERVICES)
                await_hub(hub_address, port, self.name)
                record["pending"] = False
                self.save(record)
            if owned_agent:
                self.verify_stack(target, target_config)
                self.execute("DestroyStack", target_id, [AGENT], remove_orphans=False)
                if record["created_stack"] and set(target_model["services"]) == {AGENT}:
                    self.verify_stack(target, target_config)
                    deleted = self.call("DeleteStack", {"id": target_id}, "/write")
                    if stack_id(deleted) != target_id:
                        raise ValueError("Komodo did not confirm Glances stack removal.")
                else:
                    source = patch_entries(target_config["file_contents"], "services", {AGENT: None})
                    references = yaml.safe_load(source).get("services", {})
                    if record["agent_config"] and not any(
                        item == AGENT or isinstance(item, dict) and item.get("source") == AGENT
                        for spec in references.values() for item in spec.get("configs", ())
                    ):
                        source = patch_entries(source, "configs", {AGENT: None})
                    environment = target_config["environment"]
                    if record["agent_binding"]:
                        environment = remove_binding(environment, source, "GLANCES_PORT")
                    self.write(target, target_config, {"file_contents": source, "environment": environment})
            self.save(None)
            return {**route, "status": "removed"}

        hostname_key = key.removesuffix("_IP") + "_HOSTNAME"
        required = {key, "GLANCES_PORT"}
        if not local:
            required.update((hostname_key, "DOCKER_API_PORT", "TZ"))
        require_aliases(self.komodo, required, wait=apply)
        hub_bindings = variable_bindings(hub_config["environment"], key)
        agent_binding = agent_config = False
        if create_agent:
            service, config = agent_template(self.komodo, self.owner)
            if target is None:
                if any(item.get("info", {}).get("server_id") == server_id
                       and self.stack(item["id"])["config"].get("project_name") == "monitoring" for item in scopes):
                    raise ValueError("The target's Compose monitoring project is already managed by another Komodo stack.")
                source_agent = dump_yaml({"configs": {AGENT: config},
                                          "networks": {"default": {"external": True, "name": "${HOSTNAME}"}},
                                          "services": {AGENT: service}})
                bindings = {"HOSTNAME": hostname_key, "HOST_IP": key, "DOCKER_API_PORT": "DOCKER_API_PORT",
                            "GLANCES_PORT": "GLANCES_PORT", "TZ": "TZ"}
                agent_env = "".join(f"{field}=[[{alias}]]\n" for field, alias in sorted(bindings.items()))
            else:
                agent_env = variable_bindings(target_config["environment"], "GLANCES_PORT")
                agent_binding = agent_env != target_config["environment"]
                agent_config = AGENT not in target_model.get("configs", {})
                for field, expected in (("HOSTNAME", hostname_key), ("HOST_IP", key), ("DOCKER_API_PORT", "DOCKER_API_PORT"), ("TZ", "TZ")):
                    if ASSIGNMENT.findall(agent_env).count((field, f"[[{expected}]]")) != 1:
                        raise ValueError(f"Bind {field} to the target host's existing OpenBao alias.")
                source_agent = target_config["file_contents"]
                if agent_config:
                    source_agent = patch_entries(source_agent, "configs", {AGENT: config})
                elif target_model["configs"][AGENT] != config:
                    raise ValueError("The target monitoring stack already contains a different Glances config.")
                source_agent = patch_entries(source_agent, "services", {AGENT: service})
        if record is None:
            record = {"name": self.name, "server": server_id, "hub": hub_id, "address": address, "slot": slot,
                      "central": not registered, "binding": hub_bindings != hub_config["environment"],
                      "agent": create_agent, "created_stack": create_agent and target is None, "stack": target_id,
                      "pending": False, "agent_config": agent_config, "agent_binding": agent_binding}
        if not apply:
            return {**route, "status": "preview", "create_agent": create_agent, "register": not registered}
        relinquish_agent = local and record["agent"]
        if local:
            record.update(local_agent=True, agent=False, created_stack=False, stack=None,
                          agent_config=False, agent_binding=False)
        if not (record["central"] or record["agent"] or record["pending"]) and hub_bindings == hub_config["environment"]:
            await_hub(hub_address, port, self.name, address)
            if relinquish_agent:
                self.save(None)
            return {**route, "status": "enrolled", "checks": {"glances": True}}
        self.save(record)
        if create_agent:
            agent_changes = {"file_contents": source_agent, "environment": agent_env}
            if target is None:
                spec = {"name": stack_name, "config": {
                    **agent_changes, "project_name": "monitoring", "server_id": server_id,
                }}
                created = self.call("CreateStack", spec, "/write")
                target_id = stack_id(created)
                confirm_stack(created, spec, agent_changes)
            else:
                self.write(target, target_config, agent_changes)
        record["stack"] = target_id
        self.save(record)
        if record["agent"] and (old_agent is None or not agent_ready(address, port)):
            self.execute("DeployStack", target_id, [AGENT])
        await_agent(address, port)
        if not registered or hub_bindings != hub_config["environment"] or record["pending"]:
            record["pending"] = True
            self.save(record)
            self.write(hub, hub_config, {"file_contents": source, "environment": hub_bindings})
            self.execute("DeployStack", hub_id, HUB_SERVICES)
        await_hub(hub_address, port, self.name, address)
        record["pending"] = False
        self.save(record if record["central"] or record["agent"] else None)
        return {**route, "status": "enrolled", "checks": {"glances": True}}


def reconcile_glances(komodo, database, device, **options):
    with provisioning_lock(database, "monitoring-hub"):
        try:
            return Enrollment(komodo, database, device).run(**options)
        except (KeyError, TypeError, yaml.YAMLError) as error:
            raise ValueError("Review the Komodo Glances template and stack definitions.") from error
