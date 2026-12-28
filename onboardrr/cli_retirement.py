"""Preview or retire only the resources selected by the operator."""

import os

from .cli_access import komodo_client, pangolin_client, ssh_module, sudo_password
from .credential_retirement import retire_credentials
from .goku_export import retire_goku_export
from .goku_retirement import COMPOSE_ROOT, DATA_ROOT, purge_goku, retire_goku_files
from .host_retirement import retire_host, retire_shell, retire_smb_credentials
from .monitoring import configured_monitoring
from .primary_storage import storage_endpoint
from .retirement import retire_baseline, retirement_plan
from .secrets import configured_newt_openbao
from .ssh_retirement import retire_key


def retire_platform_command(args, inventory, database):
    from .platform_retirement import retire_platform

    return retire_platform(database, inventory.get(args.device), args.select, args.public_key,
                           args.known_hosts.expanduser(), apply=args.apply,
                           komodo_client=komodo_client if os.environ.get("ONBOARDRR_KOMODO_URL") else None)


def retire_command(args, inventory, database):
    if args.stack_kind and (args.skip_stacks or args.purge or args.organization or args.ssh_target
                           or args.unregister_server or args.include_untracked_monitoring):
        raise ValueError("Retire the selected baseline stack in a separate operation.")
    skip_monitoring = args.skip_monitoring or bool(args.stack_kind)
    if args.include_untracked_monitoring and (not args.apply or args.purge):
        raise ValueError("Use --include-untracked-monitoring with --apply in a separate retirement operation.")
    if args.include_untracked_monitoring and args.skip_monitoring:
        raise ValueError("Select monitoring retirement before including an untracked enrollment.")
    if args.unregister_server and (not args.apply or args.purge):
        raise ValueError("Use --unregister-server with --apply in a separate retirement operation.")
    if args.detach_private_routes and (not args.apply or args.purge or not (args.organization or args.ssh_target)):
        raise ValueError("Use --detach-private-routes with --apply and a Pangolin organization or SSH target.")
    if args.delete_owned_private_route and not args.detach_private_routes:
        raise ValueError("Use --delete-owned-private-route with --detach-private-routes.")
    if not args.apply:
        return retirement_plan(database, args.device, purge=args.purge)
    device = inventory.get(args.device)
    komodo = komodo_client()
    pangolin = None
    if args.organization or args.ssh_target or args.purge:
        pangolin = pangolin_client(args.organization or "zero", ssh_target=args.ssh_target)
    if args.purge:
        roots = {name: path.expanduser() for name, path in (
            (COMPOSE_ROOT, args.goku_compose_root), (DATA_ROOT, args.goku_data_root),
        ) if path is not None}
        if not roots or not args.public_key:
            raise ValueError("Provide a Goku share root and the enrolled --public-key for purge.")
        return purge_goku(
            database, device, komodo, pangolin, roots=roots, known_hosts=args.known_hosts.expanduser(),
            public_key=args.public_key.expanduser(),
        )
    return retire_baseline(database, device, komodo, pangolin=pangolin,
                           unregister_server=args.unregister_server, detach_private_routes=args.detach_private_routes,
                           delete_owned_private_route=args.delete_owned_private_route,
                           monitoring=(None if skip_monitoring else configured_monitoring(
                               komodo, database, retire=True, adopt=args.include_untracked_monitoring,
                           )),
                           adopt_monitoring=args.include_untracked_monitoring,
                           remove_stacks=not args.skip_stacks, remove_monitoring=not skip_monitoring,
                           **({"stack_kind": args.stack_kind} if args.stack_kind else {}))


def retire_host_command(args, inventory, database):
    device = inventory.get(args.device)
    komodo = komodo_client() if args.apply else None
    return retire_host(
        database, device, komodo, args.known_hosts.expanduser(), args.public_key.expanduser(),
        cifs_source=args.cifs_source, nfs_source=args.nfs_source, stop_periphery=args.stop_periphery,
        apply=args.apply, password=sudo_password(args) if args.apply else None, remove_network=args.remove_network,
    )


def retire_shell_command(args, inventory, database):
    return retire_shell(
        database, inventory.get(args.device), args.known_hosts.expanduser(),
        args.public_key.expanduser(), apply=args.apply,
    )


def retire_smb_credentials_command(args, inventory, database):
    return retire_smb_credentials(
        database, inventory.get(args.device), args.known_hosts.expanduser(),
        args.public_key.expanduser(), apply=args.apply, password=sudo_password(args),
    )


def retire_goku_files_command(args, inventory, database):
    komodo = komodo_client() if args.apply else None
    return retire_goku_files(
        database, inventory.get(args.device), komodo, compose_root=args.goku_compose_root.expanduser(),
        known_hosts=args.known_hosts.expanduser(),
        public_key=args.public_key.expanduser() if args.public_key else None, apply=args.apply,
    )


def retire_ssh_command(args, inventory, database):
    ssh_module()
    return retire_key(
        database, inventory.get(args.device), args.known_hosts.expanduser(),
        args.public_key.expanduser(), args.fallback_public_key.expanduser(), apply=args.apply,
    )


def retire_credentials_command(args, inventory, database):
    device = inventory.get(args.device)
    if not args.apply:
        return retire_credentials(database, device, None, None, None)
    komodo = komodo_client()
    pangolin = pangolin_client(args.organization, ssh_target=args.ssh_target)
    bao = configured_newt_openbao()
    return retire_credentials(database, device, komodo, pangolin, bao, apply=True)


def retire_agent_credentials_command(args, inventory, database):
    from .compose_agent import retire_stopped_agents

    return retire_stopped_agents(database, inventory.get(args.device), args.public_key, args.known_hosts,
                                 apply=args.apply)


def retire_export_command(args, inventory, database):
    return retire_goku_export(
        database, inventory.get(args.device), storage_endpoint(database, override=args.goku_ssh), args.client_ip,
        known_hosts=args.known_hosts.expanduser(),
        public_key=args.public_key.expanduser() if args.public_key else None,
        apply=args.apply, password=sudo_password(args) if args.apply else None,
    )
