"""Run the Onboardrr command-line interface."""

import json
import logging
import sqlite3
import sys

from . import automatic, cli_hosts, cli_integrations, cli_retirement
from .cli import build_parser
from .cli_access import komodo_client, pangolin_client, ssh_module, sudo_password
from .cli_deploy import (
    baseline_command,
    compose_update_command,
    install_platform_stack,
    komodo_command,
    periphery_command,
    platform_sync_command,
    reconcile_command,
    recover_periphery_command,
    remove_periphery_command,
    verify_command,
)
from .cli_hosts import (
    bootstrap_key,
    initial_password,
    preflight,
    prepare_command,
    wifi_command,
)
from .cli_integrations import (
    monitoring_command,
    pangolin_enroll_command,
    router_command,
)
from .cli_retirement import (
    retire_command,
    retire_credentials_command,
    retire_host_command,
)
from .inventory import Inventory
from .primary_storage import select_primary_storage
from .progress import terminal_events
from .results import command_failed, surface_warnings
from .runs import RunStore
from .runtime import load_controller_settings
from .sudo_input import SudoInput, read_password

# Keep the existing Python entry points and helper imports available to callers.
__all__ = [
    "build_parser",
    "entrypoint",
    "execute",
    "execute_internal",
    "initial_password",
    "komodo_client",
    "main",
    "pangolin_client",
    "remove_periphery_command",
    "ssh_module",
    "sudo_password",
    "wifi_command",
]


def execute_internal(arguments, *, sudo_input=None, parser=None):
    """Dispatch an internal command without writing or parsing terminal output."""
    parser = parser or build_parser()
    try:
        args = parser.parse_args(arguments)
    except SystemExit as error:
        raise ValueError("Invalid internal command arguments.") from error
    return execute(args, sudo_input=sudo_input, parser=parser)


def interactive_command(database):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("The terminal interface requires an interactive terminal.")
    try:
        from .tui import OnboardrrApp
    except ModuleNotFoundError as error:
        if error.name not in {"textual", "rich"}:
            raise
        raise ValueError("Install the terminal UI dependencies from requirements.txt.") from error
    OnboardrrApp(database).run()


def automatic_command(args, inventory, database, parser):
    def dispatch(arguments):
        if arguments[2] == "retire-export":
            # The export lives on Goku, so never forward the target host's password.
            if args.sudo_input.supplied is not None:
                arguments = [arg for arg in arguments if arg != "--ask-become-pass"]
            return execute_internal(arguments, parser=parser)
        return execute_internal(arguments, sudo_input=args.sudo_input, parser=parser)

    return automatic.run(args, inventory.get(args.device), RunStore(database), dispatch, komodo_client)


def platform_stack_command(args, inventory, database, *, parser=None):
    def dispatch(arguments):
        return execute_internal(arguments, sudo_input=args.sudo_input, parser=parser)

    return install_platform_stack(args, inventory, database, dispatch)


def inventory_command(args, inventory, database):
    if args.command == "run":
        return args.operation(RunStore(database), args.key)
    if args.command == "add":
        return inventory.add(args.name, args.host, args.user, args.port, args.profile)
    if args.command == "set-host":
        return inventory.set_host(args.name, args.host)
    if args.command == "set-profile":
        return inventory.set_profile(args.name, args.profile)
    if args.command == "set-storage-nas":
        return select_primary_storage(inventory, args.device, args.ipv4, apply=args.apply)
    return inventory.list()


def execute(args, *, sudo_input=None, parser=None):
    database = args.database.expanduser()
    inventory = Inventory(database)
    if args.sudo_password_fd is not None:
        sudo_input = SudoInput(read_password(args.sudo_password_fd))
    args.sudo_input = sudo_input or SudoInput()
    if args.command == "tui":
        return interactive_command(database)
    if args.command in ("auto-install", "auto-uninstall"):
        result = automatic_command(args, inventory, database, parser)
    elif args.command == "install-stack":
        result = platform_stack_command(args, inventory, database, parser=parser)
    else:
        handler = command_handlers().get(args.command)
        if handler is None:
            raise ValueError("Unknown Onboardrr command.")
        result = handler(args, inventory, database)
    return surface_warnings(result)


def command_handlers():
    return {
        **dict.fromkeys(("run", "add", "list", "set-host", "set-profile", "set-storage-nas"), inventory_command),
        "bootstrap-key": bootstrap_key,
        "preflight": preflight,
        "prepare": prepare_command,
        "wifi": wifi_command,
        "usb-storage": cli_hosts.usb_storage_command,
        "localize-storage": cli_hosts.localize_storage_command,
        "komodo": komodo_command,
        "periphery": periphery_command,
        "baseline": baseline_command,
        "compose-update": compose_update_command,
        "platform-sync": platform_sync_command,
        "reconcile": reconcile_command,
        "periphery-recover": recover_periphery_command,
        "verify": verify_command,
        "pangolin": cli_integrations.pangolin_command,
        "pangolin-enroll": pangolin_enroll_command,
        "pangolin-network": pangolin_enroll_command,
        "monitoring": monitoring_command,
        "termix": cli_integrations.termix_command,
        "portabase-sync": cli_integrations.portabase_sync_command,
        "zerobyte-sync": cli_integrations.zerobyte_sync_command,
        "zerobyte-restore": cli_integrations.zerobyte_restore_command,
        "retire-platform": cli_retirement.retire_platform_command,
        "zerobyte-retire": cli_integrations.zerobyte_retire_command,
        "router-pair": router_command,
        "router-dns": router_command,
        "retire": retire_command,
        "retire-host": retire_host_command,
        "retire-shell": cli_retirement.retire_shell_command,
        "retire-smb-credentials": cli_retirement.retire_smb_credentials_command,
        "retire-goku-files": cli_retirement.retire_goku_files_command,
        "retire-ssh": cli_retirement.retire_ssh_command,
        "retire-credentials": retire_credentials_command,
        "retire-agent-credentials": cli_retirement.retire_agent_credentials_command,
        "retire-export": cli_retirement.retire_export_command,
    }


def main(argv=None, *, sudo_input=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "router-dns" and args.detect and (args.apply or args.servers is not None):
        parser.error("router-dns --detect cannot be combined with --servers or --apply")
    if args.verbose:
        logging.basicConfig(level=logging.WARNING, format="%(asctime)s · %(message)s", datefmt="%H:%M:%S")
        logging.getLogger("onboardrr").setLevel(logging.INFO)
    try:
        result = execute(args, sudo_input=sudo_input, parser=parser)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"onboardrr: {error}", file=sys.stderr)
        return 1
    if result is None:
        return 0
    print(json.dumps(result, indent=2))
    return int(command_failed(args.command, result, apply=getattr(args, "apply", False)))


def entrypoint(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    try:
        load_controller_settings()
        with terminal_events():
            return main(arguments or ["tui"])
    except (OSError, ValueError) as error:
        print(f"onboardrr: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("onboardrr: interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(entrypoint())
