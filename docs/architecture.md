# Onboardrr architecture

Onboardrr runs on the operator's computer. The terminal interface and CLI
use the same commands to prepare hosts over SSH, deploy Docker Compose
projects on those hosts, and register them with central services. The
controller can exit after provisioning. Docker and the installed agents
continue running on each host.

## Where state lives

| Location | Responsibility |
| --- | --- |
| Controller | The [Textual interface](../onboardrr/tui.py) runs CLI commands and displays progress and results. The [command dispatcher](../onboardrr/__main__.py) calls provisioning and integration modules. |
| Controller SQLite database | Device identities, SSH endpoints, profiles, primary NAS selection, provisioning history, and resource ownership. The default file is `$XDG_STATE_HOME/onboardrr/inventory.sqlite3`, falling back to `~/.local/state/onboardrr/inventory.sqlite3`. |
| Target host | The operator's `~/.docker/compose/` contains the active manifests. Docker manages containers and named volumes. Private settings, agent credentials, and rendered configuration live under the target account's `~/.config/`. |
| OpenBao | KV v2 records supply host and service settings, integration credentials, and project secrets. Each host's configured agents render the values needed at runtime. |
| Central services | Komodo tracks servers and Periphery connectivity. Pangolin manages sites and private routes. Monitoring, Termix, Portabase, and Zerobyte maintain their own registrations. |

The distinction matters during recovery. Restoring the controller database
recovers the inventory and history. Recovering a host also requires its
persistent data, credentials, and any local keys needed to resume its identity.

The [terminal action catalog](../onboardrr/tui_actions.py) defines the
profile-specific actions, component lists, and CLI arguments. The main
interface filters that catalog for both navigation and command search.
[Dialogs](../onboardrr/tui_dialogs.py) collect user input, while the
[result parser](../onboardrr/tui_results.py) interprets structured command
reports independently of the visible log buffer.

## Target profiles

Start with an installed OS, an SSH account, and a verified host key. The
[Linux role](../provisioning/roles/linux/tasks/main.yml) validates the OS,
architecture, and systemd before applying changes. Linux preparation and
Wi-Fi use Ansible on the controller. Other operations use SSH to run
[target-side helpers](../onboardrr/remote) or call service APIs.

| Inventory profile | Platform | Preparation |
| --- | --- | --- |
| `raspberry-pi` | Debian-family Trixie on ARM64 | Linux and Docker preparation, Bluetooth, optional Wi-Fi and USB storage. |
| `server` | Debian 13, Ubuntu 24.04, or Linux Mint 22.x on ARM64 or x86-64 | Linux and Docker preparation, Bluetooth, optional NVIDIA, VNC, and additional shares. |
| `nas` | QNAP QTS or QuTS hero with Container Station | Native checks, Entware and opkg, Python, and Docker CLI access to the existing Container Station engine. |

The inventory name identifies a device independently of its SSH address.
`set-host` updates the endpoint while retaining the run history. Moving
between a NAS and a Linux profile changes the checkpoint sequence. If
history exists, `set-profile` closes any unfinished run and opens one for
the new profile.

## Installation flow

The [automatic workflow](../onboardrr/automatic.py) selects defaults from
the profile, host name, and configured integrations. The host named `zero`
has a reduced default selection for the primary server. Platform roles are
explicit choices. A secondary server follows the same local deployment
path as a Raspberry Pi.

1. **Check the selection.** The wizard and `auto-install` preview validate
   prerequisites locally. Use `preflight` for checks against a real host.
   `bootstrap-key` uses the initial login to install the operator's public
   key and verifies a fresh key-only session. The matching private key
   stays in the operator's SSH agent.
2. **Prepare the host.** Apply the selected system, storage, Docker,
   authentication, and agent components. On a Pi, Wi-Fi setup can start
   over Ethernet after key enrollment. A verified IP change can update
   OpenBao and refresh affected stacks while the inventory keeps its SSH name.
3. **Connect Komodo.** Register or reuse the server, check local Docker
   readiness, and check Periphery. Automatic setup starts the agent only
   when Docker confirms there is no running Periphery container. A failed
   check or a name conflict stops setup for review. Its data volume is
   `<host>_periphery_data`. Komodo Core keeps its keys in
   `<host>_komodo_keys` on hosts running Core.
4. **Deploy the local baseline.** Create the Pangolin site before starting
   Newt. Onboardrr combines selected services with prepared agents in
   `~/.docker/compose/compose.baseline.yml`. Once Newt is online, reconcile
   the private `<host>.pang` route and peer assignments.
5. **Verify and register integrations.** Check Docker, Compose, Periphery,
   the expected services, and Pangolin. Automatic installation then applies
   the selected central monitoring and Termix registrations.

See [automatic installation and retirement](integrations.md#run-installation-or-retirement-automatically)
for component choices, prerequisites, and command examples.

### Local services and storage

The [baseline template](../provisioning/templates/compose/baseline.yml)
defines three selectable groups within one Compose project. The `docker`
group runs the LAN monitoring filter. The `monitoring` group runs Beszel,
its private socket filter, and Node Exporter. Secondary hosts also run
`glances-agent` in this group. The monitoring hub keeps the central Glances
server and gateway in Komodo. The `network` group runs Newt.
The project can also host Periphery, OpenBao Agent for Compose, and
the dedicated OpenBao Agent for Komodo Core. Read [Docker access](docker-access.md)
for the two filters' permissions and Periphery's administrative access.

After migration, [preserved baseline services](integrations.md#deploy-the-local-baseline)
keep their host-specific definitions, image pins, and volume references.
On Zero, the Docker filter already provides Beszel's private socket through
`zero-docker-beszel-api`, so the baseline skips the separate Beszel proxy.

The standard baseline and critical Docker volumes use local storage.
[Primary NAS selection](integrations.md#choose-the-primary-storage-nas)
sets the storage endpoint for workflows that still use NAS resources.
Goku staging, SMB mounts, and NFS exports remain available for older
deployments. Existing Periphery data can be [migrated to local storage](integrations.md#migrate-installed-komodo-storage-to-local-docker).

### Platform services and secrets

[Platform installation](integrations.md#install-a-platform-stack) creates
separate host-local projects for Authentik, Komodo Core with FerretDB
and DocumentDB, Pangolin, and OpenBao Server. All profiles can host the
first three. OpenBao Server requires a Pi or Linux server. The server and
its PostgreSQL database start from private bootstrap files so the vault
can start before agents authenticate. Initialization and unsealing must
be complete before those agents can read KV records.

[OpenBao Agent](integrations.md#use-openbao-agent-with-docker-compose-and-komodo-core)
renders local Compose environment files and, on Core hosts, Komodo
configuration. The controller's OpenBao token stays on the controller.
[Replicated roles](integrations.md#deploy-replicated-platform-services)
on Pi and Linux server hosts add dedicated projects for replication,
quorum, and recovery. A supported NAS can also act as a
[failover quorum voter](integrations.md#critical-service-failover-quorum).
A staged standby can have a complete configuration while its services
remain stopped.

For enrolled deployments, [the layout controller](../onboardrr/platform_layout.py)
maps each host to its local and Komodo-managed projects. Remote checks
compare manifests to the device's recovery catalog, verify container
state and preserve existing SQL relays. Database activation, [file
recovery](zerobyte-restore.md) and [retirement](platform-retirement.md)
are separate operations with independent checks.

## Checkpoints and recovery

The [run store](../onboardrr/runs.py) allows one unfinished run per device.
It records the first incomplete step, failure details, completed components,
and observations of created, reused, or modified resources. A modified
resource has a backup identifier. Credentials and raw command output stay
outside the run records.

The checkpoint names preserve existing inventories. On the local path,
`reconcile` advances `goku-files` without creating a share and checks
Docker at `linux`. The `komodo-stacks` checkpoint tracks completion of
the three local baseline groups. NAS runs add `nas-prepare` after SSH.
Use `run show` to inspect observations and `verify` to check live state.

| Operation | How to resume or recover |
| --- | --- |
| Automatic installation | Rerun the same selection. The controller uses recorded checkpoints and checks remote resources before continuing. |
| [Selected Compose files](compose-recovery.md) | Reapply the same files and deployment mode. A private journal in the host's Compose directory tracks file digests, selected tags, and deployment progress independently of SQLite. |
| [Critical files](zerobyte-coverage.md) | Check the Zerobyte registration result and coverage for every role. Backup warnings can accompany a successful deployment. Keep separate recovery material for excluded inputs. |
| [Database backups](integrations.md#synchronize-databases-with-portabase) | Use `portabase-sync` to reconcile supported database sources with the Portabase agent. Verify backup availability separately. |
| [Retirement](integrations.md#retire-a-linux-device) | Preview the ownership plan. Automatic removal processes the selected registrations, local services, and owned resources. Persistent volumes are retained. Data and archive purges require explicit selections. |
