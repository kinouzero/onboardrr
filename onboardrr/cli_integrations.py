"""Commands for access, monitoring, backups, and the operator router."""

import os

from .cli_access import komodo_client, pangolin_client
from .monitoring import configured_monitoring
from .pangolin import enroll_site, enrollment_site, reference_site, validate_site
from .pangolin_network import configure_private_network
from .runs import RunStore
from .secrets import configured_newt_openbao, integration_credentials


def pangolin_command(args, inventory, database):
    return reference_site(
        args.url or os.environ.get("ONBOARDRR_PANGOLIN_URL", ""),
        integration_credentials("pangolin")[0], args.organization, args.site,
    )


def pangolin_enroll_command(args, inventory, database):
    device = inventory.get(args.device)
    api = pangolin_client(args.organization, url=args.url, ssh_target=args.ssh_target)
    if args.command == "pangolin-network":
        if args.checkpoint and args.apply:
            runs = RunStore(database)
            run = runs.latest(device["name"])
            if run and run["next_step"] in ("komodo-stacks", "pangolin"):
                return enroll_site(api, device, runs=runs, bao=configured_newt_openbao(), apply=True, ipv4=args.ipv4,
                                   sync_routes=run["next_step"] == "komodo-stacks")
        site = enrollment_site(api, device["name"], {})
        if site is None:
            raise ValueError("The device does not have a Pangolin site.")
        validate_site(site, device["name"], allow_display_name=True)
        return configure_private_network(api, device, site, database=database, ipv4=args.ipv4, apply=args.apply)
    bao = configured_newt_openbao() if args.apply else None
    return enroll_site(api, device, runs=RunStore(database), bao=bao, apply=args.apply, ipv4=args.ipv4,
                       site_only=args.site_only)


def termix_command(args, inventory, database):
    from .termix import configured_termix, register

    if args.remove and args.address:
        raise ValueError("--address is only used to register a device in Termix.")
    return register(database, inventory.get(args.device), configured_termix(), apply=args.apply,
                    remove=args.remove, address=args.address)


def monitoring_command(args, inventory, database):
    from .monitoring import monitoring_registration

    device = inventory.get(args.device)
    if args.component == "glances":
        from .glances import read_registration, reconcile_glances

        if args.remove and not read_registration(database, device["id"]):
            return {"status": "absent", "device": device["name"]}
        identity = {key: value for key in ("public_key", "known_hosts") if (value := getattr(args, key))}
        return reconcile_glances(komodo_client(), database, device, apply=args.apply,
                                 remove=args.remove, ipv4=args.ipv4, **identity)
    if args.remove:
        record = monitoring_registration(database, device["id"])
        if not record:
            return {"status": "absent"}
        if not args.apply:
            return {"status": "preview", "owned": sorted(
                key for key in record["owned"] if not args.component or key == args.component
                or key.startswith(args.component + "-")
            )}
    enroll = configured_monitoring(komodo_client(), database, retire=args.remove)
    if enroll is None:
        raise ValueError("Set ONBOARDRR_MONITORING_HOST for monitoring enrollment.")
    if args.remove:
        return enroll(device, registration=record, component=args.component)
    return enroll(device, apply=args.apply, ipv4=args.ipv4, component=args.component)


def portabase_sync_command(args, inventory, database):
    from .portabase import sync

    return sync(database, inventory.get(args.device), args.public_key, args.known_hosts,
                apply=args.apply, purge=args.purge_backups, project=args.project)


def zerobyte_sync_command(args, inventory, database):
    from .zerobyte import sync

    approval = {"approve_snapshots": args.approve_snapshot} if args.approve_snapshot else {}
    return sync(database, inventory.get(args.device), args.public_key, args.known_hosts, apply=args.apply, **approval)


def zerobyte_restore_command(args, inventory, database):
    from .zerobyte_restore import restore

    return restore(inventory.get(args.device), snapshot=args.snapshot, destination=args.destination,
                   archive=args.archive, apply=args.apply)


def zerobyte_retire_command(args, inventory, database):
    from .zerobyte_retirement import retire as retire_zerobyte

    return retire_zerobyte(database, inventory.get(args.device), args.public_key, args.known_hosts,
                           apply=args.apply, purge=args.purge_archives)


def router_command(args, inventory, database):
    from .router import maintain

    if args.command == "router-pair":
        return maintain(database, pair=True)
    if args.detect:
        from .dns_discovery import discover_dns

        return discover_dns(database)
    return maintain(database, servers=args.servers, apply=args.apply)
