"""Profile-specific terminal actions, checklists and CLI argument construction."""

import shlex
from dataclasses import dataclass

from . import automatic
from .inventory import NAS_PROFILE, PROFILE, PROFILES, SERVER_PROFILE


@dataclass(frozen=True)
class Action:
    label: str
    command: tuple[str, ...]
    apply: str = ""
    needs_key: bool = False
    profiles: tuple[str, ...] = PROFILES
    options: str = ""
    field: str = ""


LINUX = (PROFILE, SERVER_PROFILE)
INSTALL_GROUPS = {"docker": ("docker", "docker-auth")}
GUIDED_OPTIONS = {
    "auto-install": ("--select",),
    "baseline": ("--kind", "--agents-only"),
    "install-stack": ("--topology",),
    "monitoring": ("--component",),
    "prepare": ("--component",),
    "reconcile": ("--only", "--through"),
    "wifi": ("--sync", "--disable"),
}


def install_components(key, device):
    if key in automatic.PLATFORM_PRESETS:
        enrollment = automatic.DEPLOYMENTS.get(device["name"])
        if enrollment:
            return (key,) if (key, device["profile"]) == enrollment else ()
        if key == "platform-quorum":
            return (key,) if device["profile"] == NAS_PROFILE else ()
        return (key,) if device["profile"] in automatic.TOPOLOGY_PROFILES else ()
    return (component for component in INSTALL_GROUPS.get(key, (key,))
            if device["profile"] in automatic.INSTALL[component][1])


def auto_checklist(command, device):
    defaults = set(automatic.defaults(command, device))
    for key, label in automatic.choices(command, device).items():
        if command == "auto-install":
            if key == "platform-sync":
                for preset, (preset_label, _) in automatic.PLATFORM_PRESETS.items():
                    if install_components(preset, device):
                        yield preset_label, preset, False
                continue
            if (key == "docker-auth"
                    or (key in automatic.TOPOLOGIES and key != "failover-quorum")):
                continue
            yield label, key, any(component in defaults for component in install_components(key, device))
        else:
            yield label, key, key in defaults


ACTIONS = {
    "auto-install": Action("Automatic installation", ("auto-install",), "--apply", field="Pangolin organization"),
    "auto-uninstall": Action("Automatic uninstallation", ("auto-uninstall",), "--apply", field="Pangolin organization"),
    "current": Action("Latest run", ("run", "show")),
    "history": Action("Provisioning history", ("run", "list")),
    "open": Action("Start or resume provisioning", ("run", "open")),
    "preflight": Action(automatic.INSTALL["ssh"][0], ("preflight",), "--apply-key", True),
    "bootstrap": Action("Install SSH key", ("bootstrap-key",), needs_key=True),
    **{("prepare" if key == "system" else key): Action(
        automatic.INSTALL[key][0], ("prepare",), "--apply", profiles=automatic.INSTALL[key][1],
    ) for key in automatic.PREPARE_COMPONENTS if key != "docker"},
    "docker": Action(automatic.INSTALL["docker"][0], ("auto-install",), "--apply"),
    **{key: Action(automatic.INSTALL[key][0], ("install-stack", stack), "--apply", True, automatic.INSTALL[key][1])
       for key, stack in automatic.PLATFORM_INSTALL.items()},
    **{role: Action(label, ("install-stack", stack, "--topology", role), "--apply", True,
                    automatic.topology_profiles(role), options="--stage-only, --adopt or --offline-recovery")
       for role, (stack, label, _) in automatic.TOPOLOGIES.items()},
    "register": Action(automatic.INSTALL["komodo"][0], ("komodo", "register"), "--apply"),
    "stage": Action("Stage Periphery files on Goku", ("periphery",)),
    "reconcile": Action("Check Goku files", ("reconcile",), "--apply", True),
    "verify-mounts": Action("Check local Docker storage", ("reconcile",), "--apply", True),
    "periphery-start": Action(automatic.INSTALL["periphery"][0], ("periphery-recover",), "--apply", True),
    **{key: Action(automatic.INSTALL[key][0], ("baseline",), "--apply", needs_key=True)
       for key in automatic.BASELINE_COMPONENTS},
    "pangolin": Action(automatic.INSTALL["pangolin"][0], ("pangolin-enroll",), "--apply",
                       options="--ssh-target … or --url …", field="Pangolin organization"),
    "routes": Action("Sync Pangolin routes", ("pangolin-network",), "--apply",
                     options="--ssh-target … or --url …", field="Pangolin organization"),
    "verify": Action("Verify provisioning", ("verify",), "--apply", True, PROFILES,
                     "--ssh-target …"),
    "monitoring": Action("Add to monitoring tools", ("monitoring",), "--apply", options="--ipv4 …"),
    **{key: Action(automatic.INSTALL[key][0], ("monitoring",), "--apply",
                   options="--ipv4 … or --remove") for key in automatic.MONITORING},
    "termix": Action(automatic.INSTALL["termix"][0], ("termix",), "--apply", options="--address … or --remove"),
    "compose": Action("Update Compose files via WUD", ("compose-update",), "--apply", True, PROFILES,
                      "--wud-url …"),
    "portabase-sync": Action("Sync databases with Portabase", ("portabase-sync",), "--apply", True,
                             options="--project UUID"),
    "zerobyte-sync": Action("Sync critical files with Zerobyte", ("zerobyte-sync",), "--apply", True,
                            options="--approve-snapshot PROJECT=SHA256"),
    "zerobyte-restore": Action("Restore critical files in isolation", ("zerobyte-restore",), "--apply",
                               options="--snapshot ID or --archive PATH, --destination DIRECTORY"),
    "platform-sync": Action("Check enrolled services and PostgreSQL 18", ("platform-sync",), "--apply", True,
                             options="--restore-dir DIRECTORY or --activate-pg18 HOST"),
    "retire-agent-credentials": Action("Revoke OpenBao agent credentials", ("retire-agent-credentials",), "--apply", True),
    "localize-storage": Action("Move Komodo storage to local disk", ("localize-storage",), "--apply", True),
    "storage-nas": Action("Select the primary storage NAS", ("set-storage-nas",), "--apply",
                          profiles=(NAS_PROFILE,)),
    "router-dns": Action("Router DHCP DNS", ("router-dns",), "--apply", field="IPv4 DNS servers, comma-separated"),
    "router-pair": Action("Pair the operator router", ("router-pair",)),
    "wifi": Action(automatic.INSTALL["wifi"][0], ("wifi",), "--apply", profiles=(PROFILE,),
                   options="--interface …"),
    "wifi-disable": Action("Disable Wi-Fi", ("wifi",), "--apply", profiles=(PROFILE,)),
    "wifi-sync": Action("Sync host IP and stacks", ("wifi",), "--apply", profiles=(PROFILE,), options="--interface …"),
    "usb-storage": Action(automatic.INSTALL["usb-storage"][0], ("usb-storage",), "--apply", True, (PROFILE,)),
    "unmount-usb": Action("Unmount USB storage", ("usb-storage",), "--apply", True, (PROFILE,)),
    "format-usb": Action("Format USB storage", ("usb-storage",), "--apply", True, (PROFILE,)),
    "retire": Action("Decommission host", ("retire",), "--apply",
                     options="--organization … --ssh-target …"),
    "unregister": Action("Remove from Komodo", ("komodo", "unregister"), "--apply", profiles=LINUX),
    "unregister-passkey": Action("Remove from Komodo and delete the passkey", ("komodo", "unregister"), "--apply",
                                profiles=LINUX),
    "free": Action("Custom Onboardrr command", ()),
}
ROUTER_ACTIONS = {"router-dns", "router-pair"}
DEVICELESS = {"free", *ROUTER_ACTIONS}
CONFIRM = {"bootstrap", "stage", "free", "router-pair"}
AUTO_ACTIONS = {"auto-install", "auto-uninstall"}
PREPARATION_ACTIONS = {
    ("prepare" if key == "system" else key): key for key in automatic.PREPARE_COMPONENTS if key != "docker"
}
USB_ACTIONS = {"usb-storage", "unmount-usb", "format-usb"}
SUDO_ACTIONS = {*PREPARATION_ACTIONS, *INSTALL_GROUPS, "wifi", "wifi-disable", *USB_ACTIONS,
                *automatic.LEGACY_MONITORING, *AUTO_ACTIONS, *automatic.PLATFORM_INSTALL, *automatic.TOPOLOGIES}
SSH_TRUST_ACTIONS = SUDO_ACTIONS | {"wifi-sync"}
SECTIONS = {
    "dashboard": ("Home", ()),
    "guide": ("Continue", ("open", "preflight", "bootstrap", "wifi", "prepare", "usb-storage", "docker", "bluetooth",
                          "nvidia", "vnc", "openbao-server", "openbao-agent",
                          *(key for key in automatic.PLATFORM_INSTALL if key != "openbao-server"),
                          *automatic.TOPOLOGIES, "register", "verify-mounts",
                          "periphery-start", "pangolin", *automatic.BASELINE_COMPONENTS, "routes",
                          "verify", *automatic.MONITORING, "termix", "current")),
    "automatic": ("Auto", ("auto-install", "auto-uninstall")),
    "maintenance": ("Maintenance", ("compose", "platform-sync", "portabase-sync", "zerobyte-sync", "zerobyte-restore",
                                    "retire-agent-credentials",
                                    "localize-storage", "storage-nas", "router-dns", "router-pair", "usb-storage", "unmount-usb", "format-usb",
                                    *automatic.MONITORING, "termix", "routes", "wifi", "wifi-disable", "wifi-sync",
                                    "unregister", "unregister-passkey")),
    "history": ("History", ("current", "history", "open")),
    "advanced": ("CLI", ("free",)),
}
COMPACT_SECTION_LABELS = {"guide": "Next", "maintenance": "Maint.", "history": "Runs"}
GUIDE = {
    "ssh": ("Check SSH access", "preflight", "Check the SSH key, then select Verify SSH."),
    "komodo-registration": ("Register the host in Komodo", "register",
                            "Preview to fetch the Komodo version, then apply the registration."),
    "goku-files": ("Check local Docker storage", "verify-mounts",
                   "Verify Docker and Compose on the host before starting Periphery."),
    "linux": ("Check local Docker storage", "verify-mounts",
              "Verify Docker and Compose on the host before starting Periphery."),
    "periphery": ("Start and verify Periphery", "periphery-start",
                  "Check the SSH key and local Docker storage, then apply to connect the agent."),
    "komodo-stacks": ("Deploy the local baseline", "docker-proxy",
                      "Stacks deploy individually. Preview the next stack to prepare."),
    "pangolin": ("Check the Pangolin site", "routes",
                 "Check that Newt is connected, then apply to sync the private routes."),
    "nas-prepare": ("Prepare Docker and Compose on the NAS", "docker",
                     "Prepare QTS and Entware separately if needed, then check Container Station access."),
    "verify": ("Finish verification", "verify",
               "Check the host and its services. Select Apply to record completion."),
}
FIELDS = {
    "usb-mount-point": ("--mount-point", "Mount point · defaults to ~/ssd on the Raspberry Pi"),
    "version": ("--expected-version", "Komodo version · retrieved by preview"),
    "ipv4": ("--ipv4", "Host IPv4 address"),
    "storage-ipv4": ("--ipv4", "NAS IPv4 address · optional"),
    "cifs-source": ("--cifs-source", "SMB source · e.g. //goku/compose"),
    "nfs-source": ("--nfs-source", "NFS source · e.g. goku:/export"),
    "nfs-export": ("--nfs-export", "NFS export path on Goku"),
    "fallback-public-key": ("--fallback-public-key", "Fallback SSH public key path"),
    "goku-compose-root": ("--goku-compose-root", "Locally mounted Compose share path"),
    "goku-data-root": ("--goku-data-root", "Locally mounted data share path"),
}
ACTION_FIELDS = {
    "usb-storage": ("usb-mount-point",),
    "format-usb": ("usb-mount-point",),
    "register": ("version",),
    "stage": ("ipv4", "nfs-export"),
    "storage-nas": ("storage-ipv4",),
    "reconcile": ("cifs-source", "nfs-source"),
}
ACTION_HINTS = {
    "auto-install": "Select the components to install. Provisioning resumes at the first incomplete step.",
    "auto-uninstall": "Select the components to remove. Data purging and SSH key revocation are optional.",
    "bootstrap": "Install the key with the initial SSH password, then return to the SSH check.",
    "stage": "Stage the Compose file and prepare the data directory and dedicated NFS export on Goku.",
    "docker": "Install Docker and Compose and configure Docker Hub authentication.",
    "zerobyte-restore": "Restore into a new private folder on this computer. No services will start.",
    "platform-sync": "Check the enrolled layout. Only confirm a database start after verifying isolation and authority.",
    "zerobyte-sync": "Preview changes before approving a new Komodo checksum in Options.",
    "prepare": "Check system prerequisites, then apply the configuration.",
    "monitoring": "Check registration in Beszel, WUD, Prometheus, and Dozzle.",
    "glances": "Deploy the agent with Komodo and register the host on the Glances hub.",
    "compose": "Select the files. Preview shows the WUD versions. Apply saves and deploys the updates.",
    "storage-nas": "Select a NAS from the inventory. Preview resolves its address before updating OpenBao.",
    "router-dns": "Review the detected servers or enter addresses in the order you want DHCP to advertise them.",
    "router-pair": "Approve Onboardrr on the router display, then enable its settings permission in Freebox OS.",
    "wifi": "Choose a band, then apply over Ethernet.",
    "wifi-disable": "Verify SSH over Ethernet, then disable Wi-Fi and sync the wired address to OpenBao.",
    "wifi-sync": "Detect the current address and sync OpenBao and Komodo without changing Wi-Fi or Ethernet settings.",
    "usb-storage": "Select a USB volume and configure automount. Some USB bridges require a reboot first.",
    "unmount-usb": "Select a USB volume to unmount. Its boot configuration stays in place.",
    "format-usb": "Select a volume. Onboardrr unmounts it, erases its data, then mounts it as ext4.",
    "retire": "Preview the recorded resources before confirming removal.",
    "retire-agent-credentials": "Stop both OpenBao agents first. Preview checks their managed SecretIDs over SSH and OpenBao.",
    "unregister": "Remove the Komodo registration and keep the Periphery passkey in OpenBao.",
    "unregister-passkey": "Remove the Komodo registration and delete all versions of its Periphery passkey.",
    "free": "Enter a subcommand without the onboardrr prefix.",
}


def has_option(flags, *options):
    """Match long options and their argparse abbreviations in the advanced field."""
    return any(option.startswith(flag) for flag in flags if flag.startswith("--") and flag != "--" for option in options)


def command_args(key, device, options, *, apply=False, argument="", public_key="", known_hosts="", run_id=""):
    action = ACTIONS[key]
    extra = shlex.split(options)
    flags = [token.partition("=")[0] for token in extra if token.startswith("--") and token != "--"]
    if has_option(flags, "--password-stdin", "--sudo-password-fd"):
        raise ValueError("Enter the password in the form or at the masked terminal prompt.")
    if key == "free":
        if not extra or extra[0] == "tui" or (extra[0].startswith("-") and extra[0] not in {"-h", "--help"}):
            raise ValueError("Enter an Onboardrr subcommand such as list or verify --help.")
        return extra
    if key in ROUTER_ACTIONS:
        if extra:
            raise ValueError("Use the router maintenance form to change DNS settings.")
        arguments = list(action.command)
        if key == "router-pair":
            return arguments
        if argument:
            arguments.extend(("--servers", argument))
        if apply:
            if not argument:
                raise ValueError("Enter the IPv4 DNS servers before applying.")
            arguments.append("--apply")
        return arguments
    if not device or device["profile"] not in action.profiles:
        raise ValueError("Select a compatible host.")
    if has_option(flags, "--apply", "--apply-key"):
        raise ValueError("Select Apply to make changes.")
    if key not in AUTO_ACTIONS and has_option(flags, *GUIDED_OPTIONS.get(action.command[0], ())):
        raise ValueError("Choose the step in the interface instead of overriding it in Options.")
    if key == "current":
        if not run_id:
            raise ValueError("No runs are recorded for this host.")
        return [*action.command, run_id]
    if action.field and not argument and key not in AUTO_ACTIONS:
        raise ValueError(f"Fill in the {action.field} field.")
    arguments = [*action.command, device["name"]]
    if key in {"pangolin", "routes"}:
        arguments.insert(1, argument)
    if key == "pangolin":
        arguments.append("--site-only")
    if key == "routes":
        arguments.append("--checkpoint")
    if key in INSTALL_GROUPS:
        for component in install_components(key, device):
            arguments.extend(("--select", component))
    if key in PREPARATION_ACTIONS:
        arguments.extend(("--component", PREPARATION_ACTIONS[key]))
        if key == "openbao-agent" and apply:
            arguments.append("--ensure-openbao-agent")
    if key in automatic.MONITORING:
        arguments.extend(("--component", key))
    if key in automatic.BASELINE_COMPONENTS:
        arguments.extend(("--kind", automatic.BASELINE_COMPONENTS[key]))
    if key == "reconcile":
        arguments.extend(("--only", "goku-files"))
    if key == "verify-mounts":
        arguments.extend(("--through", "linux"))
    if key == "verify":
        arguments.append("--skip-monitoring")
    if key == "bootstrap" and device["profile"] == NAS_PROFILE:
        arguments.append("--prepare-nas")
    if key == "compose" and not {"--list-files", "--file"}.intersection(flags):
        raise ValueError("Select at least one Compose file.")
    if key == "compose" and has_option(flags, "--deploy"):
        raise ValueError("Select Apply and deploy.")
    if key in USB_ACTIONS and has_option(flags, "--format", "--unmount"):
        raise ValueError("Use the dedicated USB format or unmount action.")
    if key == "format-usb":
        arguments.append("--format")
    if key == "unmount-usb":
        arguments.append("--unmount")
    if key == "wifi-disable":
        arguments.append("--disable")
    if key == "wifi-sync":
        arguments.append("--sync")
    if key in AUTO_ACTIONS:
        if argument and "--organization" not in flags:
            arguments.extend(("--organization", argument))
        if public_key:
            arguments.extend(("--public-key", public_key))
    if key == "unregister" and has_option(flags, "--delete-passkey"):
        raise ValueError("Select the dedicated action to delete the Komodo passkey.")
    if key == "unregister-passkey":
        arguments.append("--delete-passkey")
    if key == "periphery-start":
        arguments.append("--bootstrap")
    nas_ssh = device["profile"] == NAS_PROFILE and (
        key in PREPARATION_ACTIONS or key in INSTALL_GROUPS or key in automatic.LEGACY_MONITORING or key == "register"
    )
    needs_key = action.needs_key or (nas_ssh and key not in automatic.MONITORING)
    if needs_key and not public_key:
        raise ValueError("Select an SSH public key or enter its path.")
    if public_key and (needs_key or nas_ssh):
        arguments.extend(("--public-key", public_key))
    if known_hosts and (needs_key or key in SSH_TRUST_ACTIONS):
        arguments.extend(("--known-hosts", known_hosts))
    if key == "preflight":
        arguments.extend(("--use-key", "--ssh-only"))
    if apply and key == "register" and "--expected-version" not in flags:
        raise ValueError("Preview the registration to fetch the Komodo version.")
    if key == "stage" and has_option(flags, "--output-directory", "--goku-compose-root", "--reference-directory"):
        raise ValueError("Periphery files are staged on the Goku share over SSH.")
    if apply:
        if not action.apply:
            raise ValueError("This command does not support Apply.")
        arguments.append(action.apply)
        if key == "compose":
            arguments.append("--deploy")
    return [*arguments, *extra]
