"""Run selected onboarding and retirement commands in dependency order."""

import logging
import os
import sys
from functools import partial
from pathlib import Path
from time import monotonic, sleep

from .inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from .pangolin_network import destination_ipv4
from .platform_layout import DEPLOYMENTS, layout
from .platform_retirement import retirement_choices
from .platform_stacks import PLATFORM_PROFILES
from .platform_topologies import TOPOLOGIES, TOPOLOGY_PROFILES, topology_profiles
from .primary_storage import storage_endpoint
from .progress import emit
from .results import command_failed, surface_warnings
from .retirement import retirement_plan
from .runs import STEPS, Ownership, ResourceKind
from .storage import provisioning_lock

LOGGER = logging.getLogger(__name__)


LINUX = (PROFILE, SERVER_PROFILE)
ALL_PROFILES = (*LINUX, NAS_PROFILE)
LEGACY_MONITORING = ("wud", "beszel", "prometheus", "dozzle")
MONITORING = (*LEGACY_MONITORING, "glances")
BASELINE_COMPONENTS = {"docker-proxy": "docker", "monitoring-agents": "monitoring", "newt": "network"}
MONITORING_OPTIONS = {name: (label, ALL_PROFILES) for name, label in (
    ("wud", "Configure WUD"), ("beszel", "Beszel agent"),
    ("prometheus", "Configure Prometheus"), ("dozzle", "Configure Dozzle"),
    ("glances", "Glances agent and registration"),
)}
PREPARE_COMPONENTS = ("system", "docker", "bluetooth", "docker-auth", "nvidia", "vnc", "openbao-agent")
PLATFORM_INSTALL = {"openbao-server": "openbao", "authentik-server": "authentik", "komodo-server": "komodo",
                    "pangolin-server": "pangolin"}
PLATFORM_REPLICA = ("openbao-raft", "openbao-snapshot", "authentik-logical-replica-pg18",
                    "authentik-logical-standby-pg18", "komodo-recovery-receive", "pangolin-replica-pg18",
                    "pangolin-standby", "platform-handoff")
PLATFORM_PRESETS = {
    "platform-primary": ("Critical services · PG18 primary",
                         ("openbao-raft", "authentik-quorum", "authentik-logical-primary-pg18",
                          "authentik-logical-publisher", "authentik-writer", "komodo-server",
                          "komodo-recovery-publish", "pangolin-primary-pg18", "failover-quorum")),
    "platform-replica": ("Critical services · PG18 replica", PLATFORM_REPLICA),
    "platform-recovery": ("Critical services · PG18 replica with Komodo standby",
                          (*PLATFORM_REPLICA, "komodo-standby", "failover-quorum")),
    "platform-quorum": ("Critical services · NAS quorum", ("failover-quorum",)),
}
INSTALL = {
    "ssh": ("Configure SSH", ALL_PROFILES),
    "wifi": ("Enable Wi-Fi", (PROFILE,)),
    "system": ("Configure the system", ALL_PROFILES),
    "usb-storage": ("Mount USB storage", (PROFILE,)),
    "docker": ("Install Docker", ALL_PROFILES),
    "platform-sync": ("Reconcile enrolled critical services", ALL_PROFILES),
    "openbao-server": ("Install OpenBao Server", PLATFORM_PROFILES["openbao"]),
    "openbao-raft": (TOPOLOGIES["openbao-raft"][1], TOPOLOGY_PROFILES),
    "bluetooth": ("Enable Bluetooth", LINUX),
    "docker-auth": ("Authenticate with Docker Hub", ALL_PROFILES),
    "nvidia": ("NVIDIA drivers", (SERVER_PROFILE,)),
    "vnc": ("VNC remote desktop", (SERVER_PROFILE,)),
    "openbao-agent": ("OpenBao agent", ALL_PROFILES),
    **{component: (f"Install {label}", PLATFORM_PROFILES[PLATFORM_INSTALL[component]])
       for component, label in (("authentik-server", "Authentik"), ("komodo-server", "Komodo Core"),
                                ("pangolin-server", "Pangolin"))},
    **{role: (label, topology_profiles(role)) for role, (_, label, _) in TOPOLOGIES.items()
       if role != "openbao-raft"},
    "komodo": ("Configure Komodo", ALL_PROFILES),
    "periphery": ("Periphery agent", ALL_PROFILES),
    "pangolin": ("Configure Pangolin", ALL_PROFILES),
    "docker-proxy": ("Docker proxy", ALL_PROFILES),
    "monitoring-agents": ("Monitoring agents", ALL_PROFILES),
    "newt": ("Newt agent", ALL_PROFILES),
    "pangolin-routes": ("Private Pangolin routes", ALL_PROFILES),
    "verify": ("Verify deployment", ALL_PROFILES),
    **MONITORING_OPTIONS,
    "termix": ("Configure Termix", ALL_PROFILES),
}
CRITICAL_RETIREMENT = retirement_choices()
UNINSTALL = {
    **{key: (f"Retire · {label}", profiles) for key, (label, profiles) in CRITICAL_RETIREMENT.items()},
    **{key: (label, ALL_PROFILES) for key, label in (
        ("wud", "WUD"), ("beszel", "Beszel"), ("prometheus", "Prometheus"), ("dozzle", "Dozzle"),
        ("glances", "Glances agent and registration"),
    )},
    "termix": ("SSH host in Termix", ALL_PROFILES),
    "zerobyte": ("Disconnect from Zerobyte", ALL_PROFILES),
    "zerobyte-purge": ("Delete Zerobyte archives", ALL_PROFILES),
    **{key: INSTALL[key] for key in reversed(BASELINE_COMPONENTS)},
    "periphery": ("Periphery agent", ALL_PROFILES),
    "goku-mounts": ("Goku mounts and SMB credentials", LINUX),
    "docker-network": ("Local Docker network", LINUX),
    "shell-aliases": ("Shell aliases", LINUX),
    "pangolin": ("Pangolin site and routes", LINUX),
    "komodo": ("Komodo registration", LINUX),
    "credentials": ("Komodo variables and Newt credentials", LINUX),
    "passkey": ("Periphery passkey and its OpenBao history", LINUX),
    "export": ("Goku NFS export", LINUX),
    "files": ("Goku deployment files", LINUX),
    "purge": ("Purge Goku directories", LINUX),
    "ssh": ("SSH key with fallback access", ALL_PROFILES),
}
INSTALL_ALIASES = {
    "services": ("pangolin", *BASELINE_COMPONENTS, "pangolin-routes", "verify"),
    "workloads": tuple(BASELINE_COMPONENTS),
    "monitoring": MONITORING,
    **{key: components for key, (_, components) in PLATFORM_PRESETS.items()},
}
UNINSTALL_ALIASES = {
    "workloads": tuple(BASELINE_COMPONENTS),
    "host": ("periphery", "goku-mounts", "docker-network", "shell-aliases"),
    "monitoring": MONITORING,
}


def choices(command, device):
    options = INSTALL if command == "auto-install" else UNINSTALL
    return {key: label for key, (label, profiles) in options.items()
            if device["profile"] in profiles and (key != "glances" or device.get("name") != "zero")}


def defaults(command, device):
    selected = set()
    primary = device["name"] == "zero"
    nas = device["profile"] == NAS_PROFILE
    if os.environ.get("ONBOARDRR_TERMIX_URL"):
        selected.add("termix")
    if command == "auto-uninstall":
        selected.update(LEGACY_MONITORING)
        if not primary:
            selected.add("glances")
        if os.environ.get("ONBOARDRR_BAO_URL"):
            selected.add("zerobyte")
        if not (nas or primary):
            selected.update((*BASELINE_COMPONENTS, "pangolin", "komodo", "credentials", *UNINSTALL_ALIASES["host"]))
    else:
        selected.update(("ssh", "system", "docker"))
        if not nas:
            selected.add("bluetooth")
        if not primary:
            selected.update(("komodo", "periphery", *INSTALL_ALIASES["services"]))
        if os.environ.get("ONBOARDRR_BAO_AGENT_TOKEN_FILE") or os.environ.get("ONBOARDRR_BAO_URL"):
            selected.add("openbao-agent")
        if os.environ.get("ONBOARDRR_BAO_URL"):
            selected.add("docker-auth")
        if not primary and os.environ.get("ONBOARDRR_MONITORING_HOST"):
            selected.update(LEGACY_MONITORING)
    return tuple(key for key in choices(command, device) if key in selected)


def add_parsers(commands):
    for name, options in (("auto-install", INSTALL), ("auto-uninstall", UNINSTALL)):
        aliases = INSTALL_ALIASES if name == "auto-install" else UNINSTALL_ALIASES
        parser = commands.add_parser(name, help="Preview or run the selected profile-specific operations.")
        parser.add_argument("device", metavar="DEVICE")
        parser.add_argument("--select", choices=(*options, *aliases), action="append",
                            help="Select a component or preset. Repeat for additional selections.")
        parser.add_argument("--public-key", help="Enrolled operator SSH public key.")
        parser.add_argument("--known-hosts", default=str(Path.home() / ".ssh" / "known_hosts"))
        parser.add_argument("--organization", default="zero")
        parser.add_argument("--ask-become-pass", action="store_true", help="Prompt for sudo when required.")
        parser.add_argument("--apply", action="store_true", help="Run the selected operations.")
        if name == "auto-install":
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument("--restore-dir", type=Path, help="Stage verified local platform files without activation.")
            mode.add_argument("--activate-pg18", metavar="HOST", help="Confirm authority for the enrolled PG18 databases.")
            parser.add_argument("--wifi-band", choices=("2G", "5G"))
            parser.add_argument("--usb-device", help="Stable USB volume path from usb-storage preview.")
            parser.add_argument("--mount-point", help="USB mount point on the Raspberry Pi. Defaults to the operator's ~/ssd.")
        else:
            parser.add_argument("--cifs-source")
            parser.add_argument("--nfs-source")
            parser.add_argument("--fallback-public-key")
            parser.add_argument("--goku-compose-root")
            parser.add_argument("--goku-data-root")


class Blocked(ValueError):
    """A selected operation cannot advance safely."""


class Automation:
    def __init__(self, args, device, runs, dispatch, selected, komodo_client):
        self.args, self.device, self.runs, self.dispatch = args, device, runs, dispatch
        self.selected = selected
        self.komodo_client = komodo_client
        self.name = device["name"]
        self.storage = None
        self.cifs = self.nfs = None
        if args.command == "auto-uninstall" and selected.intersection({"goku-mounts", "export", "files", "purge"}):
            self.storage = storage_endpoint(runs.database)
            mount_host = self.storage.mount_host
            self.cifs = args.cifs_source or f"//{mount_host}/compose"
            self.nfs = args.nfs_source or f"{mount_host}:/onboardrr-{self.name}"
        self.key = ["--public-key", args.public_key] if args.public_key else []
        self.trust = ["--known-hosts", args.known_hosts]
        self.sudo = ["--ask-become-pass"] if args.ask_become_pass else []
        self.finished = []
        self.warnings = []
        self.processed = set()
        self.skipped = []
        self.previous_finished = 0
        self.backup = None
        self.periphery_status = None
        self.operation = ""

    def latest(self, *, resources=False):
        run = self.runs.latest(self.name)
        return self.runs.show(run["id"]) if resources and run else run

    def checkpoint(self):
        run = self.latest()
        return run["next_step"] if run else "ssh"

    def start_operation(self, operation):
        self.operation = operation
        emit("step", label=operation, done=False)

    def advance(self, *components):
        pending = [key for key in components if key in self.selected and key not in self.processed]
        if pending:
            if self.previous_finished == len(self.finished):
                self.skipped.extend(pending)
            self.previous_finished = len(self.finished)
            self.processed.update(pending)
            emit("overall", completed=len(self.processed), total=len(self.selected))

    def call(self, operation, *argv, wait_for_containers=False, allow_incomplete=False, validate=None):
        self.start_operation(operation)
        started = monotonic()
        print(f"Onboardrr · {operation}", file=sys.stderr, flush=True)
        report = self.dispatch(["--database", str(self.runs.database), *argv])
        if not isinstance(report, dict):
            raise Blocked(f"{operation} did not return a command report.")
        surface_warnings(report)
        self.warnings.extend(report.get("warnings") or ())
        if isinstance(report.get("zerobyte"), dict):
            self.backup = report["zerobyte"]
        blockers = report.get("blockers") or []
        failed = [key for key, passed in report.get("checks", {}).items() if passed is False]
        if allow_incomplete and report.get("status") == "incomplete":
            return report
        if wait_for_containers and not blockers and failed and all(key.startswith("containers:") for key in failed):
            return False
        if blockers or command_failed(argv[0], report, apply="--apply" in argv or "--apply-key" in argv):
            detail = blockers[0] if blockers else ", ".join(failed) if failed else (
                report.get("reason") or report.get("status") or "See the command output above."
            )
            raise Blocked(f"{operation}: {detail}")
        if validate is not None:
            validate(report)
        if report.get("status") == "skipped":
            LOGGER.info("%s: %s skipped", self.name, operation)
            return report
        self.finished.append(operation)
        emit("step", label=operation, done=True)
        LOGGER.info("%s: %s completed in %.1f s", self.name, operation, monotonic() - started)
        return report

    def ssh(self):
        from . import ssh

        if self.latest() is None:
            self.runs.open(self.name)
        self.start_operation("SSH")
        public_key = ssh.load_public_key(Path(self.args.public_key).expanduser())
        known_hosts = Path(self.args.known_hosts).expanduser()
        try:
            with ssh.agent_identity(public_key) as agent:
                ssh.verify_key(self.device, known_hosts, agent)
        except ssh.SSHAuthenticationError:
            options = []
            if self.device["profile"] == NAS_PROFILE and "system" in self.selected:
                options.append("--prepare-nas")
            self.call("Install SSH key", "bootstrap-key", self.name, *self.key, *self.trust, *options)
        self.call("Verify SSH key", "preflight", self.name, "--ssh-only", "--use-key", "--apply-key", *self.key, *self.trust)

    def prepare(self, component):
        options = [*self.key, "--skip-monitoring"] if self.device["profile"] == NAS_PROFILE else []
        if component == "openbao-agent":
            options.append("--ensure-openbao-agent")
        else:
            options.append("--skip-openbao-agent")
        self.call(INSTALL[component][0], "prepare", self.name, "--apply", "--component", component,
                  *self.trust, *self.sudo, *options)

    def prepare_once(self, component):
        run = self.latest()
        if not run or len(self.selected) == 1:
            self.prepare(component)
            return
        if not self.runs.component_completed(run["id"], component):
            self.prepare(component)
            self.runs.complete_component(run["id"], component)

    def install_topology(self, role):
        stack, label, _ = TOPOLOGIES[role]
        self.call(label, "install-stack", stack, self.name, "--topology", role,
                  "--apply", *self.key, *self.trust, *self.sudo)
        self.advance(role)

    def install(self):
        selected, name, args = self.selected, self.name, self.args
        if self.checkpoint() == "ssh" and "ssh" in selected:
            self.ssh()
        self.advance("ssh")
        checkpoint = self.checkpoint()
        if "wifi" in selected and checkpoint in {"komodo-registration", "goku-files"}:
            if checkpoint == "goku-files" and any(
                item["kind"] == ResourceKind.GOKU_FILE for item in self.latest(resources=True)["resources"]
            ):
                raise Blocked("Configure Wi-Fi before staging Goku, or leave Wi-Fi unselected when resuming.")
            self.call("Configure Wi-Fi", "wifi", name, "--apply", "--band", args.wifi_band, *self.trust, *self.sudo)
        self.advance("wifi")
        if "system" in selected:
            self.prepare_once("system")
            self.advance("system")
        if "usb-storage" in selected:
            mountpoint = ("--mount-point", args.mount_point) if args.mount_point else ()
            self.call(INSTALL["usb-storage"][0], "usb-storage", name, "--apply", "--usb-device", args.usb_device,
                      *mountpoint, *self.key, *self.trust, *self.sudo)
            self.advance("usb-storage")
        agent_prepared_by_stack = not selected.isdisjoint(PLATFORM_INSTALL.keys() - {"openbao-server"})
        for component in PREPARE_COMPONENTS:
            if (
                component in selected and component != "system"
                and (component != "openbao-agent" or not agent_prepared_by_stack)
            ):
                self.prepare_once(component)
                self.advance(component)
            if component == "docker" and "openbao-server" in selected:
                report = self.call(INSTALL["openbao-server"][0], "install-stack", "openbao", name, "--apply",
                                   *self.key, *self.trust)
                self.advance("openbao-server")
                if report.get("next_action") and selected.intersection(
                    {"openbao-agent", "docker-auth", *PLATFORM_INSTALL} - {"openbao-server"},
                ):
                    raise Blocked(report["next_action"])
            if component == "docker" and "openbao-raft" in selected:
                self.install_topology("openbao-raft")
        if "platform-sync" in selected:
            options = []
            if args.restore_dir:
                options = ["--restore-dir", str(args.restore_dir)]
            if args.activate_pg18:
                options = ["--activate-pg18", args.activate_pg18]
            self.call("Verify enrolled services and PG18 databases", "platform-sync", name,
                      *self.key, *self.trust, *options, "--apply")
            self.advance("platform-sync")
        for component, stack in PLATFORM_INSTALL.items():
            if component != "openbao-server" and component in selected:
                self.call(INSTALL[component][0], "install-stack", stack, name, "--apply", *self.key, *self.trust,
                          *self.sudo)
                self.advance("openbao-agent", component)
        for role in TOPOLOGIES:
            if role != "openbao-raft" and role in selected:
                self.install_topology(role)
        if self.checkpoint() == "nas-prepare" and selected.intersection((
            "komodo", "periphery", *INSTALL_ALIASES["services"],
        )):
            raise Blocked("Complete Container Station preparation before provisioning NAS services.")
        if "komodo" in selected:
            self.register_komodo()
            self.advance("komodo")
        self.install_storage_and_periphery()
        if "pangolin" in selected and self.checkpoint() in {"komodo-stacks", "pangolin", "komodo-registration",
                                                           "goku-files", "linux", "periphery"}:
            self.call("Enroll Pangolin site", "pangolin-enroll", args.organization, name, "--site-only", "--apply")
        self.advance("pangolin")
        workloads = [key for key in BASELINE_COMPONENTS if key in selected]
        run = self.latest() if workloads else None
        if workloads and (not run or run["next_step"] in STEPS[:5]):
            raise Blocked("Complete Komodo and Periphery before deploying the baseline stacks.")
        pending = [component for component in workloads if len(selected) == 1 or
                   not self.runs.component_completed(run["id"], component)]
        self.advance(*(component for component in workloads if component not in pending))
        if pending:
            options = [part for component in pending for part in ("--kind", BASELINE_COMPONENTS[component])]
            self.call("Deploy local baseline", "baseline", name, *options, "--apply", *self.key, *self.trust)
        self.advance(*pending)
        if "pangolin-routes" in selected:
            self.install_routes()
            self.advance("pangolin-routes")
        if "verify" in selected:
            step = self.checkpoint()
            if step not in ("verify", None):
                raise Blocked("Complete the baseline stacks and Pangolin routes before final verification.")
            if step or (args.select and "verify" in args.select):
                self.verify_installation()
            self.advance("verify")
        for component in MONITORING:
            if component in selected:
                identity = [*self.key, *self.trust] if component == "glances" else []
                self.call(INSTALL[component][0], "monitoring", name, "--component", component, *identity, "--apply")
                self.advance(component)
        if "termix" in selected:
            self.call("Register SSH host in Termix", "termix", name, "--apply")
            self.advance("termix")

    def register_komodo(self):
        run = self.latest(resources=True)
        checkpoint = run["next_step"]
        reused = any(item["kind"] == ResourceKind.KOMODO_SERVER and item["ownership"] == Ownership.REUSED
                     for item in run["resources"])
        if checkpoint != "komodo-registration" and not (reused and checkpoint in STEPS[2:5]):
            return
        name = self.name
        preview = self.call("Check Komodo registration", "komodo", "register", name, *self.key, *self.trust)
        version = ["--expected-version", preview["core_version"]]
        if preview.get("registration") in {"legacy-inbound", "existing-outbound"}:
            self.call("Adopt existing Periphery", "komodo", "register", name, *self.key, *self.trust,
                      "--apply", "--expect-legacy", *version)
        elif checkpoint == "komodo-registration":
            self.call("Register Komodo server", "komodo", "register", name, "--apply", *version)

    def install_storage_and_periphery(self):
        if "periphery" not in self.selected:
            return
        name = self.name
        common = [*self.trust, *self.key, "--apply"]
        step = self.checkpoint()
        if step in {"goku-files", "linux"}:
            self.call("Check local Docker storage", "reconcile", name, "--through", "linux", *common)
            step = self.checkpoint()
        if step == "periphery":
            current = self.call("Check existing Periphery", "reconcile", name,
                                "--through", "periphery", *self.trust, *self.key, allow_incomplete=True)
            ready = current.get("checks", {}).get("periphery")
            if current.get("blockers"):
                raise Blocked(current["blockers"][0])
            if current.get("status") == "ready" and ready is True:
                self.call("Verify existing Periphery", "reconcile", name, "--through", "periphery", *common)
            elif current.get("status") == "incomplete" and ready is False and current.get("periphery_absent") is True:
                self.call("Start Periphery", "periphery-recover", name, "--bootstrap", *common)
            else:
                raise Blocked("Could not verify the current Periphery agent. Check Docker and Komodo before retrying.")
        elif step in ("komodo-registration", "goku-files", "linux"):
            raise Blocked("Complete Komodo registration and local Docker checks before starting Periphery.")
        self.advance("periphery")

    def install_routes(self):
        step = self.checkpoint()
        if step not in {"komodo-stacks", "pangolin", "verify", None}:
            raise Blocked("Connect Newt before syncing the private Pangolin routes.")
        if step in ("verify", None):
            if len(self.selected) == 1:
                self.call("Sync private Pangolin routes", "pangolin-network", self.args.organization, self.name, "--apply")
            return
        deadline = monotonic() + 90
        while True:
            if step == "komodo-stacks":
                result = self.call("Sync private Pangolin routes", "pangolin-network", self.args.organization,
                                   self.name, "--checkpoint", "--apply", allow_incomplete=True)
                if result.get("status") != "incomplete":
                    return
            else:
                self.call("Sync private Pangolin routes", "pangolin-enroll", self.args.organization, self.name, "--apply")
                if self.checkpoint() != "pangolin":
                    return
            if monotonic() >= deadline:
                raise Blocked("Newt is not connected to Pangolin yet. Resume after it comes online.")
            sleep(5)

    def verify_installation(self):
        deadline = monotonic() + 90
        while self.call("Verify installation", "verify", self.name, "--apply", "--skip-monitoring",
                        "--organization", self.args.organization, *self.key, *self.trust, wait_for_containers=True) is False:
            if monotonic() >= deadline:
                raise Blocked("The installed containers have not become healthy yet.")
            sleep(5)

    def uninstall(self):
        name, selected, args = self.name, self.selected, self.args
        critical = [key for key in CRITICAL_RETIREMENT if key in selected]
        if critical:
            flags = [part for component in critical for part in ("--select", component)]
            self.call("Retire isolated critical services", "retire-platform", name, *flags,
                      *self.key, *self.trust, "--apply")
            self.advance(*critical)
            if selected <= CRITICAL_RETIREMENT.keys():
                return
        plan = retirement_plan(self.runs.database, name)
        owned = {(item["kind"], item["reference"]) for item in plan["actions"] if item["action"] == "remove"}
        owned_kinds = {kind for kind, _ in owned}
        apply = ["--apply"]
        agent = [*self.key, *self.trust]
        central = ["retire", name, *apply]
        if "zerobyte" in selected:
            options = ["--purge-archives"] if "zerobyte-purge" in selected else []
            self.call("Disconnect from Zerobyte", "zerobyte-retire", name, *options, *agent, *apply)
            self.advance("zerobyte", "zerobyte-purge")
        for component in MONITORING:
            if component in selected and ("glances" if component == "glances" else "monitoring") in plan:
                identity = [*self.key, *self.trust] if component == "glances" else []
                self.call(f"Remove {UNINSTALL[component][0]}", "monitoring", name, "--component", component,
                          *identity, "--remove", *apply)
            self.advance(component)
        if "termix" in selected:
            self.call("Remove SSH host from Termix", "termix", name, "--remove", *apply)
            self.advance("termix")
        workloads = [component for component in BASELINE_COMPONENTS if component in selected]
        if workloads:
            options = [part for component in workloads for part in ("--kind", BASELINE_COMPONENTS[component])]
            self.call("Remove local baseline services", "baseline", name, *options, "--remove", *agent, *apply)
        if ResourceKind.KOMODO_STACK in owned_kinds:
            for component, kind in reversed(tuple(BASELINE_COMPONENTS.items())):
                if component in selected:
                    self.call(f"Remove {UNINSTALL[component][0]}", *central,
                              "--skip-monitoring", "--stack-kind", kind,
                              validate=partial(require_removed, kind=ResourceKind.KOMODO_STACK))
                    self.advance(component)

        self.advance(*BASELINE_COMPONENTS)
        host_command = ["retire-host", name, *agent, *self.sudo, *apply]
        if "periphery" in selected:
            result = self.call("Remove Periphery", "baseline", name, "--kind", "periphery", "--remove",
                               *agent, *self.sudo, *apply, validate=require_periphery_retired)
            self.periphery_status = result["status"]
        self.advance("periphery")
        if "goku-mounts" in selected:
            options = []
            if any(kind == ResourceKind.MOUNT and ref.endswith("/.docker/compose") for kind, ref in owned):
                options.extend(("--cifs-source", self.cifs))
            if (ResourceKind.MOUNT, f"/share/docker/komodo/data/{name}") in owned:
                options.extend(("--nfs-source", self.nfs))
            if options:
                self.call("Detach Goku mounts", *host_command, *options)
                self.call("Remove SMB credentials", "retire-smb-credentials", name, *agent, *self.sudo, *apply)
            self.advance("goku-mounts")
        if "docker-network" in selected and any(
            kind == ResourceKind.DOCKER_NETWORK and ref.startswith(name + "/") for kind, ref in owned
        ):
            self.call("Remove Docker network", *host_command, "--remove-network")
        self.advance("docker-network")
        if "shell-aliases" in selected:
            self.call("Remove shell aliases", "retire-shell", name, *agent, *apply)
        self.advance("shell-aliases")
        if "pangolin" in selected and ResourceKind.PANGOLIN_SITE in owned_kinds:
            self.call("Remove Pangolin site and routes", *central, "--skip-stacks", "--skip-monitoring",
                      "--organization", args.organization, "--detach-private-routes", "--delete-owned-private-route",
                      validate=partial(require_removed, kind=ResourceKind.PANGOLIN_SITE))
        self.advance("pangolin")
        if "komodo" in selected and ResourceKind.KOMODO_SERVER in owned_kinds:
            extra = ["--delete-passkey"] if "passkey" in selected else []
            self.call("Remove Komodo registration", "komodo", "unregister", name, *apply, *extra)
        elif "passkey" in selected:
            raise Blocked("The run does not record ownership of the associated Komodo registration.")
        self.advance("komodo", "passkey")
        if "credentials" in selected and owned_kinds & {ResourceKind.KOMODO_VARIABLE, ResourceKind.NEWT_CREDENTIALS}:
            self.call("Remove Komodo and Newt credentials", "retire-credentials", name,
                      "--organization", args.organization, *apply,
                      validate=partial(require_credentials_retired, newt=ResourceKind.NEWT_CREDENTIALS in owned_kinds))
        self.advance("credentials")
        if "export" in selected:
            client = destination_ipv4(self.device, None)
            self.call("Disable Goku NFS export", "retire-export", name, "--goku-ssh", self.storage.host,
                      "--client-ip", client, *agent, *self.sudo, *apply)
            self.advance("export")
        if "files" in selected:
            self.call("Remove Goku deployment files", "retire-goku-files", name,
                      "--goku-compose-root", args.goku_compose_root, *agent, *apply)
            self.advance("files")
        if "purge" in selected:
            self.call("Purge owned Goku data", *central, "--purge", "--organization",
                      args.organization, "--goku-data-root", args.goku_data_root, *agent,
                      validate=partial(require_removed, kind=ResourceKind.GOKU_DIRECTORY,
                                       reference=f"/share/docker/komodo/data/{name}"))
            self.advance("purge")
        if "ssh" in selected:
            self.call("Revoke enrolled SSH key", "retire-ssh", name, "--fallback-public-key",
                      args.fallback_public_key, *agent, *apply)
            self.advance("ssh")


def require_periphery_retired(result):
    if result.get("project") == "legacy" and result.get("status") == "stopped":
        return
    if result.get("status") not in {"removed", "absent"}:
        raise Blocked("Periphery removal could not be verified.")


def require_credentials_retired(result, *, newt):
    if any(status not in {"removed", "absent"} for status in result["variables"].values()) or (
        newt and result["newt"] not in {"removed", "absent"}
    ):
        raise Blocked("Some credentials still have references or were modified.")


def require_removed(result, kind, *, reference=None):
    for item in result["actions"]:
        if (item["kind"] == kind and (reference is None or item["reference"] == reference)
                and item["action"] == "remove" and item["status"] not in {"removed", "absent"}):
            raise Blocked(f"{item['reference']}: {item.get('reason') or item['status']}")


def check_selection(automation, install):
    args, selected = automation.args, automation.selected
    if not selected or selected - choices(args.command, automation.device).keys():
        raise Blocked("Select at least one component supported by this device profile.")
    if "termix" in selected and not os.environ.get("ONBOARDRR_TERMIX_URL"):
        raise Blocked("Configure termix_url in the controller settings before selecting Termix.")
    if selected.intersection(BASELINE_COMPONENTS) and not (args.public_key or "").strip():
        raise Blocked("Select the operator's SSH public key for the local baseline.")
    if install:
        if args.restore_dir or args.activate_pg18 is not None:
            if selected != {"platform-sync"}:
                raise Blocked("Select only the enrolled critical services preset for restore or activation.")
            if args.activate_pg18 is not None and (args.activate_pg18 != automation.name or automation.name == "goku"):
                raise Blocked("Confirm the exact PostgreSQL 18 host after verifying isolation and authority.")
        key_components = {"ssh", "usb-storage", "komodo", "periphery", "verify", "platform-sync",
                          *PLATFORM_INSTALL, *TOPOLOGIES}
        if (
            selected & key_components
            or (automation.device["profile"] == NAS_PROFILE and selected.intersection(PREPARE_COMPONENTS))
        ) and not args.public_key:
            raise Blocked("Select the operator's SSH public key.")
        if automation.name == "zero" and selected.intersection(("komodo", "periphery", *BASELINE_COMPONENTS)):
            raise Blocked("The primary Komodo server does not use the secondary server deployment.")
        if "komodo-server" in selected and selected & {"komodo", "periphery"}:
            raise Blocked("Select either Komodo Core or the secondary Periphery installation.")
        for group in (
            {"openbao-server", "openbao-raft"},
            {"authentik-server", "authentik-ha", "authentik-quorum"},
            {"komodo-server", "komodo-standby", "komodo-standby-oidc"},
            {"authentik-server", "authentik-logical-primary", "authentik-logical-primary-pg18",
             "authentik-logical-replica", "authentik-logical-replica-pg18"},
            {"authentik-logical-standby", "authentik-logical-standby-pg18"},
            {"pangolin-server", "pangolin-primary", "pangolin-primary-pg18",
             "pangolin-replica", "pangolin-replica-pg18"},
            {"pangolin-primary-pg18", "pangolin-standby"},
            {"pangolin-server", "pangolin-primary", "pangolin-standby"},
        ):
            if len(selected & group) > 1:
                raise Blocked("Select compatible platform deployment roles for this host.")
        if "wifi" in selected and not args.wifi_band:
            raise Blocked("Select the 2G or 5G Wi-Fi band.")
        if "wifi" in selected and not os.environ.get("ONBOARDRR_BAO_URL"):
            raise Blocked("Configure OpenBao before selecting Wi-Fi.")
        if "usb-storage" in selected and not args.usb_device:
            raise Blocked("Select a USB volume using its stable device path from USB storage preview.")
        if ("openbao-server" not in selected and selected.intersection({"openbao-agent", *PLATFORM_INSTALL})
                and not os.environ.get("ONBOARDRR_BAO_URL")):
            raise Blocked("Configure the existing OpenBao controller connection before selecting the agent.")
        if selected.intersection(LEGACY_MONITORING) and not os.environ.get("ONBOARDRR_MONITORING_HOST"):
            raise Blocked("Configure central monitoring first.")
        if "glances" in selected and not os.environ.get("ONBOARDRR_BAO_URL"):
            raise Blocked("Configure OpenBao before selecting Glances.")
        step = automation.checkpoint()
        if step == "ssh" and "ssh" not in selected and selected.difference((*MONITORING, "termix", "usb-storage")):
            raise Blocked("Complete SSH enrollment first or select SSH access.")
    else:
        if selected & {*CRITICAL_RETIREMENT, "periphery", "goku-mounts", "docker-network", "shell-aliases",
                       "export", "files", "purge", "ssh", "zerobyte"} and not args.public_key:
            raise Blocked("Select the operator's SSH public key.")
        if selected.intersection(CRITICAL_RETIREMENT) and "zerobyte-purge" in selected:
            raise Blocked("Keep the recovery archives when retiring critical services. Review any purge separately.")
        if "zerobyte-purge" in selected and "zerobyte" not in selected:
            raise Blocked("Select Zerobyte disconnection to delete its archives.")
        if "passkey" in selected and "komodo" not in selected:
            raise Blocked("Select Komodo retirement to remove its Periphery passkey.")
        if "files" in selected and not args.goku_compose_root:
            raise Blocked("Provide the mounted Goku Compose root.")
        if "purge" in selected and not (args.goku_data_root and "export" in selected):
            raise Blocked("Select NFS export removal and provide the mounted Goku data root for purge.")
        if "ssh" in selected and not args.fallback_public_key:
            raise Blocked("Provide an independent fallback SSH public key.")


def run(args, device, runs, dispatch, komodo_client):
    with provisioning_lock(runs.database, "primary-storage", shared=True):
        return run_selected(args, device, runs, dispatch, komodo_client)


def run_selected(args, device, runs, dispatch, komodo_client):
    install = args.command == "auto-install"
    requested = args.select if args.select is not None else defaults(args.command, device)
    aliases = INSTALL_ALIASES if install else UNINSTALL_ALIASES
    enrollment = DEPLOYMENTS.get(device["name"]) if install else None
    if enrollment:
        aliases = {**aliases, enrollment[0]: ("platform-sync",)}
    selected = {component for key in requested for component in aliases.get(key, (key,))}
    if device["name"] == "zero" and "glances" not in requested:
        selected.discard("glances")
    if install and {"services", "komodo"} <= set(requested):
        selected.add("periphery")
        if "system" in requested:
            selected.add("docker")
            if device["profile"] in LINUX:
                selected.add("bluetooth")
    selected = frozenset(selected)
    job = Automation(args, device, runs, dispatch, selected, komodo_client)
    report = {"device": device["name"], "selected": [key for key in choices(args.command, device) if key in selected]}
    if install and selected.intersection(TOPOLOGIES):
        report["platform_projects"] = {
            role: [project.format(host=device["name"]) for _, project in TOPOLOGIES[role][2]]
            for role in TOPOLOGIES if role in selected
        }
    if args.apply and selected:
        emit("overall", completed=0, total=len(selected))
    try:
        if install and enrollment and any(k in PLATFORM_PRESETS and k != enrollment[0] for k in requested):
            raise Blocked("Select the critical services preset for this enrolled host.")
        if install and len(set(requested).intersection(PLATFORM_PRESETS)) > 1:
            raise Blocked("Select one critical services preset at a time.")
        if install and "platform-quorum" in requested and device["profile"] != NAS_PROFILE:
            raise Blocked("Select a NAS for the dedicated quorum preset.")
        if install and "platform-sync" in selected:
            report["enrolled_projects"] = layout(device)
            if selected.intersection((*TOPOLOGIES, *PLATFORM_INSTALL)):
                raise Blocked("Review the enrolled projects separately from new platform installations.")
        check_selection(job, install)
        if args.apply:
            with provisioning_lock(runs.database, f"auto-{device['id']}"):
                (job.install if install else job.uninstall)()
    except (OSError, ValueError) as error:
        report.update(status="blocked", operation=job.operation, blockers=[str(error)])
    else:
        report["status"] = "applied" if args.apply else "preview"
    if job.warnings:
        report["warnings"] = list(dict.fromkeys(job.warnings))
    if job.backup:
        report["zerobyte"] = job.backup
    if job.periphery_status:
        report["periphery_status"] = job.periphery_status
        if selected == {"periphery"} and job.periphery_status == "absent" and report["status"] == "applied":
            report["status"] = "absent"
    if job.skipped:
        report["skipped"] = job.skipped
        if report["status"] == "applied" and not job.finished:
            report["status"] = "skipped"
    return {**report, "finished": job.finished, "next_step": job.checkpoint()}
