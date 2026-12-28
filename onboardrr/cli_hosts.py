"""SSH onboarding, device preparation, network, and local storage commands."""

import getpass
import json
import os
import sys
from contextlib import ExitStack

from .cli_access import komodo_client, ssh_module, sudo_password
from .compose_agent import configured_compose_agent
from .http_json import HttpStatusError
from .inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, normalize_host
from .linux import prepare_linux
from .primary_storage import storage_endpoint
from .progress import request_input
from .results import command_failed
from .runs import RunStore
from .secrets import configured_openbao
from .stack_ip_refresh import dependent_stacks, refresh_komodo_host_ip
from .stacks import host_ip_variable
from .storage_ip_sync import sync_storage_ip
from .usb_storage import configure as configure_usb_storage
from .wifi import WIFI_SECRETS, configure_wifi, disable_wifi, sync_host_network


def initial_password(args):
    password = request_input("ssh-password")
    if password is not None:
        return password
    if args.password_stdin:
        password = sys.stdin.readline(4097).rstrip("\r\n")
        if len(password) > 4096:
            raise ValueError("The initial SSH password is too long.")
    else:
        if not sys.stdin.isatty():
            raise ValueError("Use a terminal or --password-stdin to supply the initial SSH password.")
        password = getpass.getpass("Initial SSH password: ")
    if not password:
        raise ValueError("An initial SSH password is required.")
    return password


def bootstrap_key(args, inventory, database):
    ssh = ssh_module()
    device = inventory.get(args.device)
    public_key = ssh.load_public_key(args.public_key.expanduser())
    known_hosts = args.known_hosts.expanduser()
    password = initial_password(args)
    with ssh.connect(device, known_hosts, password=password) as client:
        if args.prepare_nas:
            if device["profile"] != NAS_PROFILE:
                raise ValueError("Only a QNAP device can prepare Entware during SSH bootstrap.")
            from . import nas

            nas.prepare_bootstrap(client, device, args.sudo_input.supplied or password, public_key)
        run = ssh.enroll(client, device, known_hosts, public_key, RunStore(database), complete=False)
    return {"device": device["name"], "key_verified": True, "run_id": run["id"]}


def preflight(args, inventory, database):
    ssh = ssh_module()
    device = inventory.get(args.device)
    if args.ssh_only and not args.use_key:
        raise ValueError("Use --use-key with --ssh-only to verify an enrolled SSH key.")
    if not args.ssh_only:
        storage = storage_endpoint(database)
        hosts = {name: normalize_host(host) if host else None for name, host in (
            ("goku", args.goku_host or (storage.mount_host if storage.user else None)),
            ("komodo", args.komodo_host), ("pangolin", args.pangolin_host)
        )}
    public_key = ssh.load_public_key(args.public_key.expanduser()) if args.public_key else None
    known_hosts = args.known_hosts.expanduser()
    with ExitStack() as stack:
        if args.use_key:
            if public_key is None:
                raise ValueError("Provide --public-key when using --use-key.")
            key = stack.enter_context(ssh.agent_identity(public_key))
            password = None if args.ssh_only else sudo_password(args)
            client = stack.enter_context(ssh.connect(device, known_hosts, key=key))
        else:
            password = initial_password(args)
            client = stack.enter_context(ssh.connect(device, known_hosts, password=password))
        if args.ssh_only:
            if args.apply_key:
                return ssh.enroll(client, device, known_hosts, public_key, RunStore(database), reuse_key=True)
            if ssh.command(client, "true")[0] != 0:
                raise ValueError("The key-only SSH session could not execute a verification command.")
            return {"device": device["name"], "key_verified": True}
        nas_profile = device["profile"] == NAS_PROFILE
        if nas_profile:
            from . import nas

            preview = nas.inspect(client, device, password, public_key)
        else:
            preview = ssh.inspect(client, device, hosts, password, public_key)
        if not args.apply_key:
            return preview
        print(json.dumps(preview, indent=2), file=sys.stderr)
        if preview["blockers"] or public_key is None:
            raise ValueError("Resolve the preflight blockers before key enrollment.")
        if nas_profile and not args.use_key and preview["facts"]["python"] != "yes":
            raise ValueError("Install Entware Python or enroll the key on QTS and use --use-key.")
        return ssh.enroll(
            client, device, known_hosts, public_key, RunStore(database),
            reuse_key=nas_profile and args.use_key,
        )


def prepare_command(args, inventory, database):
    device = inventory.get(args.device)
    component = args.component
    if not args.apply and (args.ensure_openbao_agent or args.require_komodo_agent or args.render_project):
        raise ValueError("Use --apply to create or change OpenBao Agent credentials and projects.")

    if args.system_only and component == "goku-mounts":
        raise ValueError("Periphery storage requires an NFS source.")
    optional_mounts = {
        "dev": args.dev_source, "downloads": args.downloads_source, "plex": args.plex_source,
    }
    server_options = {
        "inotify_instances": args.inotify_instances,
        "swappiness": args.swappiness,
        "nvidia": args.nvidia or (component == "nvidia") or None,
        "nvidia_driver_package": args.nvidia_driver_package,
        "vnc": args.vnc or (component == "vnc") or None,
    }
    if device["profile"] != SERVER_PROFILE and (
        any(optional_mounts.values()) or any(value is not None for value in server_options.values())
    ):
        raise ValueError("Additional SMB mounts, kernel tuning, NVIDIA, and VNC require the server profile.")
    if device["profile"] == NAS_PROFILE:
        result = prepare_nas_profile(args, device, database)
    else:
        result = prepare_linux_profile(args, device, database, optional_mounts, server_options)
    if args.apply and component and not command_failed("prepare", result, apply=True):
        runs = RunStore(database)
        run = runs.latest(device["name"])
        if run:
            runs.complete_component(run["id"], component)
    return result


def docker_auth(args):
    from .registry import docker_hub_credentials

    return docker_hub_credentials() if args.apply and args.component in (None, "docker-auth") else None


def prepare_nas_profile(args, device, database):
    component = args.component
    if component not in (None, "system", "docker", "docker-auth", "openbao-agent", "goku-mounts"):
        raise ValueError("This preparation step requires a Linux profile.")
    if args.allow_reboot or args.system_only or (component != "goku-mounts" and (args.cifs_source or args.nfs_source)):
        raise ValueError("Linux mount, system-only, and reboot options do not apply to NAS preparation.")
    if args.public_key is None:
        raise ValueError("Provide --public-key for the NAS account's enrolled SSH key.")
    ssh_module()
    from . import nas

    if component == "goku-mounts":
        endpoint = storage_endpoint(database)
        cifs, nfs = endpoint.mount_sources(device["name"], args.cifs_source, args.nfs_source)
        return nas.prepare_storage(
            database, device, args.known_hosts.expanduser(), args.public_key.expanduser(), endpoint, cifs, nfs,
            apply=args.apply, password_provider=lambda: sudo_password(args),
        )
    if component == "openbao-agent":
        return nas.prepare_openbao(
            database, device, args.known_hosts.expanduser(), args.public_key.expanduser(),
            apply=args.apply, ensure=args.ensure_openbao_agent,
            require_core=args.require_komodo_agent, render_project=args.render_project,
        )
    return nas.prepare(
        database, device, args.known_hosts.expanduser(), args.public_key.expanduser(),
        sudo_password(args), args.apply,
        docker_auth=docker_auth(args),
        **({"component": component} if component else {}),
    )


def prepare_linux_profile(args, device, database, optional_mounts, server_options):
    component = args.component
    if args.public_key:
        raise ValueError("--public-key is only needed for NAS preparation. Linux uses the SSH agent.")

    system_only = args.system_only or component not in (None, "goku-mounts")
    if component is None and not (args.nfs_source or args.cifs_source or any(optional_mounts.values())):
        system_only = True
    bao = None
    endpoint = None
    if system_only:
        if args.cifs_source or args.nfs_source or any(optional_mounts.values()):
            raise ValueError("Use mount sources with full preparation.")
    else:
        endpoint = storage_endpoint(database)
        if endpoint.user and (component == "goku-mounts" or args.nfs_source):
            args.cifs_source, args.nfs_source = endpoint.mount_sources(device["name"], args.cifs_source, args.nfs_source)
        if component == "goku-mounts" and not args.nfs_source and not any(optional_mounts.values()):
            raise ValueError("Provide an explicit legacy NFS source or an optional SMB share.")
        if any(optional_mounts.values()):
            bao = configured_openbao()
            if bao is None:
                raise ValueError("Configure OpenBao to supply credentials for the optional SMB shares.")
    agent = None
    if not args.skip_openbao_agent and component in (None, "openbao-agent"):
        agent = configured_compose_agent(device["name"], ensure=args.ensure_openbao_agent,
                                         require_core=args.require_komodo_agent, render_project=args.render_project)
    if args.apply and component == "openbao-agent" and agent is None:
        raise ValueError("Configure the OpenBao Compose Agent or use --ensure-openbao-agent to install it.")
    return prepare_linux(
        device, args.known_hosts.expanduser(), args.cifs_source, args.nfs_source, bao,
        check=not args.apply, allow_reboot=args.allow_reboot, become_password=sudo_password(args),
        system_only=system_only, optional_mounts=optional_mounts, compose_agent=agent,
        docker_auth=docker_auth(args),
        **({"component": component} if component else {}), **server_options,
        **({"storage_name": endpoint.name} if endpoint and endpoint.user else {}),
    )


def wifi_command(args, inventory, database=None):
    device = inventory.get(args.device)
    if device["profile"] != PROFILE:
        raise ValueError("The Wi-Fi bootstrap is available for the Raspberry Pi profile.")
    if database is None:
        database = inventory.database
    host_bao = configured_openbao(mount="hosts") if args.apply else None
    redeploy = None
    if host_bao is not None:
        def redeploy(host, address):
            from .baseline import sync_baseline_ipv4

            known_hosts = args.known_hosts.expanduser()
            local = sync_baseline_ipv4(host, known_hosts, address)
            if os.environ.get("ONBOARDRR_KOMODO_URL"):
                local.update(refresh_komodo_host_ip(komodo_client(), inventory, host, known_hosts, address))
            return local
    if args.sync:
        def storage_sync(host, address, *, apply):
            return sync_storage_ip(database, host, args.known_hosts.expanduser(), address, apply=apply)

        result = sync_host_network(device, args.known_hosts.expanduser(), args.interface, apply=args.apply,
                                   host_bao=host_bao, database=database, redeploy=redeploy,
                                   storage_sync=storage_sync)
        if not args.apply and not result.get("blockers") and os.environ.get("ONBOARDRR_KOMODO_URL"):
            api = komodo_client()
            result.update(api.sync_periphery_ip(device["name"], result["ipv4"], apply=False))
            result["komodo_stacks"] = [
                {"name": name, "state": state}
                for _, name, state in dependent_stacks(api, host_ip_variable(device["name"]))
            ]
        return result
    if args.disable:
        return disable_wifi(device, args.known_hosts.expanduser(), apply=args.apply,
                            become_password=sudo_password(args), host_bao=host_bao, database=database,
                            redeploy=redeploy)
    credentials = None
    if args.apply:
        bao = configured_openbao()
        if bao:
            suffix = args.band or device["name"]
            try:
                credentials = bao.read(f"{WIFI_SECRETS}/{suffix}", "ssid", "psk")
            except HttpStatusError as error:
                if error.status == 404 and not args.band:
                    raise ValueError("Choose a shared OpenBao Wi-Fi network with --band 2G or --band 5G.") from None
                raise
        else:
            ssid = request_input("wifi-ssid")
            if ssid is None:
                if not sys.stdin.isatty():
                    raise ValueError("Use a terminal or configure OpenBao to supply the Wi-Fi credentials.")
                print("Wi-Fi SSID: ", end="", file=sys.stderr, flush=True)
                credentials = (input(), getpass.getpass("Wi-Fi passphrase: "))
            else:
                credentials = (ssid, request_input("wifi-passphrase"))
    return configure_wifi(
        device, args.known_hosts.expanduser(), args.interface,
        credentials=credentials, become_password=sudo_password(args), band=args.band,
        host_bao=host_bao, database=database, redeploy=redeploy,
    )


def usb_storage_command(args, inventory, database):
    return configure_usb_storage(
        database, inventory.get(args.device), args.known_hosts.expanduser(), args.public_key.expanduser(),
        usb_device=args.usb_device, mountpoint=args.mount_point, format_volume=args.format,
        unmount=args.unmount, confirm_device=args.confirm_device, apply=args.apply,
        password_provider=lambda: sudo_password(args),
    )


def localize_storage_command(args, inventory, database):
    from .localize import localize_storage

    return localize_storage(database, inventory.get(args.device), args.public_key, args.known_hosts,
                            apply=args.apply)
