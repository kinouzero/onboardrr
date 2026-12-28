"""Commands for Komodo, Periphery, Compose stacks, and deployment checks."""

import os
from pathlib import Path

from .cli_access import komodo_client, pangolin_client, ssh_module, sudo_password
from .host_retirement import retire_host
from .inventory import NAS_PROFILE, normalize_host
from .komodo import (
    adopt_legacy_periphery,
    legacy_periphery,
    periphery_address,
    register_device,
)
from .monitoring import configured_monitoring
from .outbound import recover_outbound
from .pangolin_network import destination_ipv4
from .periphery import render_files, stage_files, stage_goku_files
from .primary_storage import storage_endpoint
from .reconcile import reconcile
from .results import command_failed
from .retirement import retire_komodo_registration, retirement_plan
from .runs import RunStore
from .secrets import configured_openbao, deployment_openbao, token_file
from .stack_update import manage_compose_files, update_stack
from .stacks import BASELINE
from .verification import verify_run


def baseline_command(args, inventory, database):
    from .baseline import deploy_baseline

    device = inventory.get(args.device)
    selected = args.kind or (() if args.remove or args.agents_only else BASELINE)
    if "periphery" in selected:
        if not args.remove or len(selected) != 1:
            raise ValueError("Select periphery alone with --remove.")
        return remove_periphery_command(args, device, database)
    kinds = tuple(kind for kind in BASELINE if kind in selected)
    if args.agents_only and args.remove:
        raise ValueError("Select --kind for component removal or --remove alone for the complete baseline.")
    return deploy_baseline(database, device, kinds, args.public_key, args.known_hosts,
                           apply=args.apply, remove=args.remove, require_agents=selected == BASELINE and not args.kind)


def remove_periphery_command(args, device, database):
    from .baseline import deploy_baseline
    from .retirement import ensure_stacks_detached
    from .runs import ResourceKind

    actions = retirement_plan(database, device["name"])["actions"]
    if args.apply:
        ensure_stacks_detached(komodo_client(), device["name"], actions)
    result = deploy_baseline(database, device, ("periphery",), args.public_key, args.known_hosts,
                             apply=args.apply, remove=True)
    if not result.get("legacy_periphery") or device["profile"] == NAS_PROFILE:
        return result
    if not any(row["kind"] == ResourceKind.KOMODO_SERVER and row["action"] == "remove" for row in actions):
        raise ValueError("The run does not record an owned legacy Periphery deployment.")
    legacy = retire_host(database, device, komodo_client() if args.apply else None,
                         args.known_hosts.expanduser(), args.public_key.expanduser(),
                         cifs_source=None, nfs_source=None, stop_periphery=True, apply=args.apply,
                         password=sudo_password(args) if args.apply else None)
    status = legacy.get("periphery_status") if args.apply else "preview"
    if legacy.get("blockers") or (args.apply and status not in {"absent", "stopped"}):
        return {**legacy, "status": "blocked", "project": "legacy",
                "blockers": legacy.get("blockers") or ["Could not verify the legacy Periphery shutdown."]}
    if status == "stopped":
        legacy["warnings"] = ["Legacy Periphery stopped. Its container and data were preserved."]
    return {**legacy, "status": status, "project": "legacy"}


def komodo_command(args, inventory, database):
    if args.komodo_command == "baseline":
        return baseline_command(args, inventory, database)
    komodo = komodo_client(args.url)
    if args.komodo_command == "inspect":
        return komodo.reference(args.reference)

    device = inventory.get(args.device)
    if args.komodo_command == "unregister":
        bao = None
        if args.delete_passkey:
            url = os.environ.get("ONBOARDRR_BAO_URL")
            path = os.environ.get("ONBOARDRR_BAO_PERIPHERY_RETIRE_TOKEN_FILE")
            if not url or not path:
                raise ValueError("Configure the OpenBao Periphery retirement token file before deleting a passkey.")
            bao = deployment_openbao(url, token_file(Path(path).expanduser()))
        return retire_komodo_registration(database, device, komodo, apply=args.apply, bao=bao)
    host = normalize_host(args.periphery_host) if args.periphery_host else device["host"]
    address = periphery_address(host, args.periphery_port)
    if args.expect_legacy and not (args.apply and args.public_key and not args.periphery_host):
        raise ValueError("Apply legacy adoption with a trusted SSH key and the inventory endpoint.")
    if args.public_key and not args.periphery_host:
        known_hosts, key = args.known_hosts.expanduser(), args.public_key.expanduser()
        bao = configured_openbao()
        if args.apply:
            legacy = adopt_legacy_periphery(komodo, device, args.expected_version, args.periphery_port, known_hosts,
                                             key, bao, RunStore(database))
            if legacy is not None:
                return legacy
            if args.expect_legacy:
                raise ValueError("Komodo no longer advertises the verified HTTPS Periphery endpoint.")
        else:
            version = komodo.version()
            legacy = legacy_periphery(komodo, device, args.periphery_port, known_hosts, key, bao)
            if legacy is not None:
                return {"core_version": version, "device": device["name"], **legacy}
    if args.apply:
        return register_device(
            komodo, device, address, args.expected_version, os.environ.get("ONBOARDRR_PERIPHERY_PASSKEY", ""),
            RunStore(database), openbao=configured_openbao(),
        )

    version = komodo.version()
    existing = komodo.existing_server(device["name"], address)
    return {
        "core_version": version,
        "device": device["name"],
        "address": address,
        "action": "reuse" if existing else "create",
    }


def periphery_command(args, inventory, database):
    device = inventory.get(args.device)
    address = destination_ipv4(device, args.ipv4)
    if args.goku_compose_root or args.output_directory:
        if not args.reference_directory:
            raise ValueError("Provide --reference-directory when using a controller-side path.")
        reference = args.reference_directory.expanduser()
        if args.goku_compose_root:
            return stage_files(device, address, reference, args.goku_compose_root.expanduser(),
                               RunStore(database), nfs_export=args.nfs_export)
        return render_files(device, address, reference, args.output_directory.expanduser(),
                            nfs_export=args.nfs_export)
    if args.reference_directory:
        raise ValueError("Use a controller-side destination with --reference-directory.")
    host = storage_endpoint(database, override=args.goku_host)
    nfs_export = None if device["profile"] == NAS_PROFILE and device["name"] == host.name else (
        args.nfs_export or f"/onboardrr-{device['name']}"
    )
    return stage_goku_files(device, address, host, RunStore(database), nfs_export=nfs_export)


def platform_sync_command(args, inventory, database):
    from .platform_layout import sync_layout

    return sync_layout(database, inventory.get(args.device), args.public_key, args.known_hosts,
                       apply=args.apply, activate=args.activate_pg18, restored=args.restore_dir,
                       komodo_client=komodo_client)


def install_platform_stack(args, inventory, database, dispatch):
    from .platform_stacks import install_stack

    device = inventory.get(args.device)

    def prepare_agent():
        arguments = ["--database", str(database), "prepare", args.device, "--component", "openbao-agent",
                     "--known-hosts", str(args.known_hosts), "--ensure-openbao-agent", "--apply",
                     "--render-project", args.topology or args.stack]
        if device["profile"] == NAS_PROFILE:
            arguments.extend(("--public-key", str(args.public_key)))
        if args.ask_become_pass:
            arguments.append("--ask-become-pass")
        if args.stack == "komodo" and not args.topology:
            arguments.append("--require-komodo-agent")
        report = dispatch(arguments)
        if command_failed("prepare", report, apply=True):
            raise ValueError(" ".join(report.get("blockers") or ["The required OpenBao Agent could not be prepared."]))

    if args.topology:
        from .platform_topologies import install_topology

        return install_topology(database, device, args.stack, args.topology, args.public_key,
                                args.known_hosts.expanduser(), apply=args.apply, adopt=args.adopt,
                                stage_only=args.stage_only, offline_recovery=args.offline_recovery,
                                prepare_agent=prepare_agent if os.environ.get("ONBOARDRR_BAO_URL") else None,
                                komodo_client=komodo_client if os.environ.get("ONBOARDRR_KOMODO_URL") else None,
                                password_provider=lambda: sudo_password(args))
    if args.adopt or args.stage_only or args.offline_recovery:
        raise ValueError("Select a platform topology before using --adopt, --stage-only or --offline-recovery.")
    result = install_stack(database, device, args.stack, args.public_key, args.known_hosts.expanduser(),
                           apply=args.apply, prepare_agent=prepare_agent)
    if args.stack == "komodo" and args.apply and result.get("status") == "running":
        from .baseline import deploy_baseline

        baseline = deploy_baseline(database, device, (), args.public_key, args.known_hosts, apply=True,
                                   core_version=result.get("periphery_version"))
        result.update(baseline=baseline)
        if command_failed("baseline", baseline, apply=True):
            result["blockers"] = baseline.get("blockers") or ["The local baseline could not be verified."]
    return result


def compose_update_command(args, inventory, database):
    if args.deploy and (not args.file or not args.apply):
        raise ValueError("--deploy requires selected Compose files and --apply.")
    ssh_module()
    device = inventory.get(args.device)
    trust = args.known_hosts.expanduser(), args.public_key.expanduser()
    if args.list_files or args.file:
        if args.project is not None or args.all or args.refresh or args.files_only or (
            args.list_files and (args.file or args.apply)
        ):
            raise ValueError("List or select Compose files separately from the project update options.")
        return manage_compose_files(database, device, *trust, files=args.file, workspace=args.workspace,
                                    apply=args.apply, deploy=args.deploy, wud_url=args.wud_url)
    if args.workspace or args.all == (args.project is not None):
        raise ValueError("Choose a Compose project, select files, or use --all.")
    return update_stack(database, device, args.project, *trust, apply=args.apply,
                        wud_url=args.wud_url, refresh=args.refresh, files_only=args.files_only)


def deployment_storage(database, device, cifs_source, nfs_source, *, goku_host=None, mounted_roots=False):
    if not (cifs_source or nfs_source or goku_host or mounted_roots):
        return None, None, None
    endpoint = storage_endpoint(database, override=goku_host)
    nas = device["profile"] == NAS_PROFILE
    if nas and device["name"] == endpoint.name:
        cifs_source = nfs_source = None
    elif nas or endpoint.user:
        cifs_source, nfs_source = endpoint.mount_sources(device["name"], cifs_source, nfs_source)
    return endpoint, cifs_source, nfs_source


def recover_periphery_command(args, inventory, database):
    device = inventory.get(args.device)
    _, cifs_source, nfs_source = deployment_storage(database, device, args.cifs_source, args.nfs_source)
    return recover_outbound(
        device, RunStore(database), komodo_client(),
        known_hosts=args.known_hosts.expanduser(), public_key=args.public_key.expanduser(),
        cifs_source=cifs_source, nfs_source=nfs_source, expected_version=args.expected_version,
        server_id=args.server_id, apply=args.apply, replace_agent_key=args.replace_agent_key,
        bootstrap=args.bootstrap,
    )


def reconcile_command(args, inventory, database):
    device = inventory.get(args.device)
    mounted_roots = bool(args.goku_compose_root or args.goku_data_root)
    endpoint, cifs_source, nfs_source = deployment_storage(
        database, device, args.cifs_source, args.nfs_source, goku_host=args.goku_host, mounted_roots=mounted_roots,
    )
    komodo = None if (args.only or args.through) in {"goku-files", "linux"} else komodo_client()
    return reconcile(
        device, RunStore(database), komodo,
        compose_root=args.goku_compose_root.expanduser() if args.goku_compose_root else None,
        data_root=args.goku_data_root.expanduser() if args.goku_data_root else None,
        known_hosts=args.known_hosts.expanduser(), public_key=args.public_key.expanduser(),
        cifs_source=cifs_source,
        nfs_source=nfs_source, apply=args.apply, through=args.through, only=args.only,
        goku_host=None if mounted_roots else endpoint, local=endpoint is None,
    )


def verify_command(args, inventory, database):
    device = inventory.get(args.device)
    komodo = komodo_client()
    pangolin = pangolin_client(args.organization, ssh_target=args.ssh_target)
    return verify_run(
        device, RunStore(database), komodo, pangolin, known_hosts=args.known_hosts.expanduser(),
        public_key_path=args.public_key.expanduser(), apply=args.apply,
        monitoring=None if args.skip_monitoring else configured_monitoring(komodo, database),
    )
