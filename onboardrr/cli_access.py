"""Shared client configuration and authentication helpers for CLI commands."""

import os

from .http_json import JsonService
from .komodo import Komodo
from .pangolin import Pangolin, SshIntegration
from .secrets import integration_credentials


def ssh_module():
    try:
        from . import ssh
    except ModuleNotFoundError as error:
        raise ValueError("Install the SSH dependencies from requirements.txt.") from error
    return ssh


def sudo_password(args):
    if not args.ask_become_pass:
        return None
    return args.sudo_input()


def komodo_client(url=None):
    origin = url or os.environ.get("ONBOARDRR_KOMODO_URL", "")
    if not origin.strip():
        raise ValueError("Set komodo_url in ~/.config/onboardrr/config.toml or set ONBOARDRR_KOMODO_URL to the Komodo HTTPS address.")
    key, secret = integration_credentials("komodo")
    return Komodo(origin.strip(), key, secret)


def pangolin_client(organization, *, url=None, ssh_target=None):
    if not (url or ssh_target):
        ssh_target = os.environ.get("ONBOARDRR_PANGOLIN_SSH_TARGET")
        url = os.environ.get("ONBOARDRR_PANGOLIN_URL")
    if not (url or ssh_target):
        raise ValueError("Set pangolin_ssh_target or pangolin_url in Onboardrr config.toml, or use --ssh-target or --url.")
    service = SshIntegration(ssh_target) if ssh_target else JsonService("Pangolin", url)
    return Pangolin(service, integration_credentials("pangolin")[0], organization)
