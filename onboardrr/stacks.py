"""Resolve host values and track legacy Komodo stack operations."""

import re
from ipaddress import IPv4Address, IPv4Network
from time import monotonic, sleep

from .http_json import HttpStatusError
from .inventory import HOST_LABEL
from .komodo import MONGO_ID
from .pangolin_network import destination_ipv4

BASELINE = ("docker", "monitoring", "network")
STEP = "komodo-stacks"
LAN_NETWORKS = tuple(IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
REFERENCE = re.compile(r"\[\[\s*([A-Za-z_][A-Za-z0-9_]*)\s*\]\]")
COMPOSE_REFERENCE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}")
ASSIGNMENT = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$", re.MULTILINE)

def validate_lan_address(value):
    try:
        if not isinstance(value, str):
            raise TypeError
        host = IPv4Address(value)
    except (ValueError, TypeError):
        raise ValueError("The device address must be a literal LAN IPv4 address.") from None
    if not any(host in network for network in LAN_NETWORKS):
        raise ValueError("The Docker API must be bound to a private LAN IPv4 address.")


def stored_host_value(bao, name, field):
    if not HOST_LABEL.fullmatch(name):
        raise ValueError("The device name must be a DNS label.")
    try:
        value, = bao.read(f"{name}/{field}", "value")
    except HttpStatusError as error:
        if error.status != 404:
            raise
        return None
    return value


def stored_hostname(bao, name):
    hostname = stored_host_value(bao, name, "HOSTNAME")
    if hostname is not None and hostname != name:
        raise ValueError(f"OpenBao hosts/{name}/HOSTNAME must match the device's inventory name.")
    return hostname


def ensure_host_value(bao, name, field, value):
    if field == "IP":
        validate_lan_address(value)
    current = stored_hostname(bao, name) if field == "HOSTNAME" else stored_host_value(bao, name, field)
    if current is None:
        try:
            bao.create(f"{name}/{field}", {"value": value})
        except HttpStatusError as error:
            if error.status not in (400, 409) or stored_host_value(bao, name, field) != value:
                raise
    elif current != value:
        raise ValueError(f"OpenBao hosts/{name}/{field} changed during baseline preparation.")


def host_ip_variable(name):
    return name.upper().replace("-", "_") + "_IP"


def baseline_address(device, bao, variables, secrets):
    name = device["name"]
    key = host_ip_variable(name)
    saved = stored_host_value(bao, name, "IP")
    if saved is None:
        saved = stored_host_value(bao, name, "HOST_IP")
    current = variables.get(key)
    if saved is None and key in secrets:
        raise ValueError(f"Set OpenBao hosts/{name}/IP to validate the configured Komodo secret {key}.")
    if saved is not None and current is not None and saved != current:
        raise ValueError(f"Komodo variable {key} differs from the stored OpenBao address for {name}.")
    address = saved if saved is not None else current
    if address is None:
        try:
            address = destination_ipv4(device, None)
        except ValueError:
            raise ValueError(f"The device must resolve to one LAN IPv4 address or have OpenBao hosts/{name}/IP.") from None
    validate_lan_address(address)
    return address


def accepted_update_id(update):
    identity = update.get("_id") if isinstance(update, dict) else None
    identifier = identity.get("$oid") if isinstance(identity, dict) else None
    if (not isinstance(identifier, str) or not MONGO_ID.fullmatch(identifier)
            or not isinstance(update.get("status"), str) or not update["status"]
            or update.get("success") is not True):
        return None
    return identifier


def wait_update(api, update, deadline):
    update_id = accepted_update_id(update)
    if update_id is None:
        raise ValueError("Komodo did not accept the stack operation.")
    while update["status"] != "Complete":
        if monotonic() >= deadline:
            raise ValueError("Komodo did not complete the stack operation before the deadline.")
        sleep(2)
        update = api._request("/read", "GetUpdate", {"id": update_id})
        if accepted_update_id(update) != update_id:
            raise ValueError("Komodo did not confirm the requested stack operation successfully.")
