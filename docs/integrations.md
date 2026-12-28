# Integration setup

## OpenBao KV v2

Use an initialized OpenBao deployment over HTTPS with KV v2 mounts named
`hosts` and `services`. Apply the [controller policy](../provisioning/openbao/onboardrr-read.hcl).
Deliver a scoped, short-lived controller token through a private regular file
owned by the controller account with mode 0600 or 0400.

| Split KV v2 path | Legacy path relative to the deployment mount | Fields |
| --- | --- | --- |
| `hosts/goku/smb` | `deployments/goku` | `smb_username`, `smb_password` |
| `hosts/<device>/periphery` | `deployments/periphery/<device>` | `passkey` |
| `hosts/common/wifi/2G` | `deployments/wifi/2G` | `ssid`, `psk` |
| `hosts/common/wifi/5G` | `deployments/wifi/5G` | `ssid`, `psk` |
| `services/beszel/onboardrr` | `deployments/monitoring` | `beszel_identity`, optional `beszel_agent_key` and `beszel_password` |
| `services/komodo/onboardrr` | `integrations/komodo` | `api_key`, `api_secret` |
| `services/pangolin/onboardrr` | `integrations/pangolin` | `api_token` |
| `services/wud/onboardrr` | `integrations/wud` | `api_token` |

Load the values through the authenticated OpenBao CLI or UI. The CLI can
import the key/value pairs from a protected JSON file using
`bao kv put -mount=hosts goku/smb @/private/path/smb.json`.
Store this file outside the repository or use the UI to avoid a local copy.
Set the non-secret connection parameters and the path to the token:

```sh
export ONBOARDRR_BAO_URL=https://bao.example.org
export ONBOARDRR_BAO_LAYOUT=split
export ONBOARDRR_BAO_TOKEN_FILE=/private/path/bao-token
export ONBOARDRR_KOMODO_URL=https://komodo.example.org
export ONBOARDRR_PANGOLIN_URL=https://pangolin-api.example.org
```

Existing controller installations default to the `legacy` layout. In that
layout, `ONBOARDRR_BAO_MOUNT` selects the single deployment mount and defaults
to `secret`. Use the legacy column when configuring ACLs for that layout.
Enable split mode once the records and scoped policies are in place. Onboardrr
uses the selected layout for reads and writes throughout provisioning.
Before retiring the legacy mount, preserve the KV version history you need,
switch every installed controller and Agent to the split layout, and verify
fresh renders with their existing scoped credentials.

For split provisioning, configure the Komodo Core Agent to publish
`<DEVICE>_HOSTNAME` and `<DEVICE>_IP` from `hosts/<device>/HOSTNAME` and
`hosts/<device>/IP`. Grant the Core Agent read access to those fields and
list access to the host metadata used by its template. Onboardrr creates the
host records and waits for their aliases to appear before deploying stacks.

The controller reads API credentials from the integration records above.
For a terminal session without shell exports, save the controller settings in
`~/.config/onboardrr/config.toml` (or under `$XDG_CONFIG_HOME`):

```toml
openbao_url = "https://bao.example.org"
openbao_layout = "split"
openbao_token_file = "~/.local/state/onboardrr/bao-controller-token"
komodo_url = "https://komodo.example.org"
pangolin_ssh_target = "core.example.org"
komodo_openbao_token_file = "~/.local/state/onboardrr/bao-komodo-newt-token"
newt_openbao_mount = "services"
```

Environment variables take precedence over these settings. Use the Komodo
HTTPS origin, without an API or UI path. Keep the token itself in its private
file.

If already set, `ONBOARDRR_KOMODO_API_KEY` and
`ONBOARDRR_KOMODO_API_SECRET` together, or `ONBOARDRR_PANGOLIN_API_TOKEN`,
override their respective records. Use a read-scoped integration key for
inspection or a key authorized to create servers for Komodo registration.

## Read reference configuration and register a test device

```sh
python3 -m onboardrr komodo inspect naruto
python3 -m onboardrr pangolin ORGANIZATION SITE_IDENTIFIER
python3 -m onboardrr komodo register lab-pi
```

The Komodo inspector reports the Core version, reference server settings, and
visible stack templates. Pangolin reads the referenced site through its
integration API. These commands filter responses to connection and resource
metadata. Use the site's identifier in the organization selected for onboarding.

After the SSH checkpoint succeeds, run `komodo register lab-pi --apply
--expected-version CORE_VERSION` with the version reported by inspection.
For new servers, Onboardrr generates the per-device passkey if the OpenBao
record is missing. The split controller policy needs `read` and `create` on
`hosts/data/+/periphery`. The write uses
CAS 0, so concurrent runs and retries use the stored passkey. A server
already registered in Komodo requires its original passkey if the OpenBao
record is missing. The CLI creates a disabled registration for
the TLS-authenticated Periphery endpoint or reuses a matching registration
when it can verify the address and passkey. Agent startup and registration
activation belong to the subsequent Periphery stage. Use
`--periphery-host` and `--periphery-port` for a different endpoint.

Onboardrr assigns the `rpi` tag to a new Raspberry Pi registration and the
`server` tag to a new Linux server registration. It creates the profile tag
in Komodo if needed. Tagging preserves tags already attached to the resource.
Re-run the provisioning command if tagging is interrupted. The pending
checkpoint resumes tagging the recorded server. If that server is missing
or its name now belongs to another ID, Onboardrr stops. Check the original
registration and restore its passkey before retrying.

## Enroll a Pangolin site

After Periphery connects and the run reaches `komodo-stacks`, preview and
apply the site before deploying Newt in the local baseline.

```sh
python3 -m onboardrr pangolin-enroll zero lab-pi --ssh-target zero.local
python3 -m onboardrr pangolin-enroll zero lab-pi --ssh-target zero.local --apply
python3 -m onboardrr baseline lab-pi --kind network --public-key ~/.ssh/id_ed25519.pub --apply
python3 -m onboardrr pangolin-enroll zero lab-pi --ssh-target zero.local --apply
```

Set `pangolin_ssh_target` (or `ONBOARDRR_PANGOLIN_SSH_TARGET`) to use the
private port 3003 of the `pangolin` container over SSH. It requires a known
host and passwordless SSH with Docker access. Set `pangolin_url` (or
`ONBOARDRR_PANGOLIN_URL`) for an Integration API with its own HTTPS origin.
If both defaults are set, SSH takes precedence. An explicit `--url` or
`--ssh-target` overrides the configured defaults.

Apply uses the integration token with site read and create permissions. Set
`openbao_url` and `komodo_openbao_token_file` in the controller configuration
or set `ONBOARDRR_BAO_URL` and `ONBOARDRR_KOMODO_BAO_TOKEN_FILE`. Store the
OpenBao token in a private file and grant `read` and `patch` on
`komodo/data/variables`. Core must already be configured to load that record.
Writing new credentials triggers the existing Core reload on Zero. Preview
the local baseline before starting Newt.

For dedicated storage, set `newt_openbao_mount = "services"` in the controller
configuration (or `ONBOARDRR_NEWT_BAO_MOUNT=services`). Provisioning and
retirement then use the `ID` and `SECRET` fields at
`services/pangolin/newt/<device>`. Both values are written together with a KV
version check. The controller token needs `create`, `read`, and `patch` on
`services/data/pangolin/newt/+`.

Before switching the controller, copy all active pairs and configure Core to
render the dedicated records. Compare the rendered `*_NEWT_ID` and
`*_NEWT_SECRET` aliases with the running configuration. Switch all controllers
together and remove their legacy write grants after the cutover. A retired
pair is removed from the current record. Keep its KV metadata so Core can
still render an empty record and the host can be enrolled again.

The command saves the credential pair before creating the site. A retry uses
the saved pair and checks the site's Newt identity. If a site has a mismatched
identity or its credential pair is incomplete, correct the configuration
before retrying. After Newt starts, a second apply checks that
the same site is online and reconciles the private host routes before
completing the Pangolin checkpoint. If the site is still offline, rerun apply
after Newt connects.

### Reconcile private host routes

The route uses a private Pangolin Host resource named after the device, with
alias `<device>.pang` and the inventory device's IPv4 address as its
destination. Use `--ipv4` to override the destination, including when an
inventory hostname resolves to multiple addresses.

All Newt sites in the organization, including the device's own site, are
attached to the new resource. The device's site is added to existing private
Host resources named for an organization's Newt sites with matching
`<name>.pang` aliases. Existing site assignments and access grants are
preserved. Pangolin grants the new resource to the organization's admin role.
The integration token needs site listing and private resource listing,
creation, and update permissions.

Onboardrr stops before assigning routes if the site no longer matches the
device or if the total or page size changes during an inventory read. Check
the site identity and retry after the inventory stabilizes.

Use the standalone command to preview or apply the same reconciliation for an
already enrolled device. A retry only applies missing assignments.

```sh
python3 -m onboardrr pangolin-network zero lab-pi --ssh-target zero.local
python3 -m onboardrr pangolin-network zero lab-pi --ssh-target zero.local --apply
```

## Deploy the local baseline

Onboardrr uses one Docker Compose project named `baseline` on Linux,
Raspberry Pi, and NAS hosts. It writes
`~/.docker/compose/compose.baseline.yml` on the host. The editable
`baseline.yml` template defines the Docker proxy, Beszel Agent, its private
socket filter, Node Exporter, and Newt. Secondary hosts also run
`glances-agent` in the monitoring group. The deployment folds in prepared
Periphery and OpenBao Compose agents. It also folds in the dedicated Komodo OpenBao Agent on a
host where it was configured for Core. Review [Docker access in the local baseline](docker-access.md)
before enabling monitoring or deployment access.

```sh
onboardrr baseline lab-pi --public-key ~/.ssh/id_ed25519.pub
onboardrr baseline lab-pi --public-key ~/.ssh/id_ed25519.pub --apply
onboardrr baseline lab-pi --kind docker --public-key ~/.ssh/id_ed25519.pub --apply
```

Use `--kind` to select `docker`, `monitoring`, or `network`. Multiple
selections share one Compose apply operation. Use `--agents-only` to
consolidate prepared agents without adding other services. Use `--remove` to remove
selected local services, or omit `--kind` to remove all baseline services.
Removal preserves Docker volumes and does not change Komodo resources.

Preview verifies conflicts and Compose variable names without printing
credentials. Onboardrr prepares missing `hosts/<device>/HOSTNAME` and
`hosts/<device>/IP` records on apply. It reads monitoring ports and the
Beszel SSH public key from OpenBao and uses the device's existing Newt
credentials. Set the Pangolin origin with `pangolin_url` in the controller
configuration or `services/pangolin/URL` in OpenBao. Values needed by the
local Compose command are stored in a private operator-owned environment file.
The existing IP maintenance action refreshes the local baseline when a host IP changes.

The Docker monitoring service publishes `DOCKER_API_PORT` on the enrolled
host's LAN IPv4 address. It uses the bundled filter to return a limited set of
Docker metadata for Uptime Kuma, AutoKuma, and local Glances. The Uptime Kuma
allowlist comes from `hosts/zero/IP` and `hosts/goku/IP` in OpenBao. Only Goku
can request AutoKuma discovery data, and Glances uses the target host's own LAN
address. Preview requires valid private IPv4 addresses for both records and a
Unix Docker socket on the target. Onboardrr reads the socket's group without
changing its ownership or permissions. Reapply the Docker component on the
enrolled hosts after either monitoring address changes.

Periphery stores its data on the host's Docker engine in `<host>_periphery_data`.
Komodo Core stores its keys in `<host>_komodo_keys`. Both volumes use Docker's
local storage driver with no NFS options.

When the previous standard agent projects are present, Onboardrr moves
recognized agents to the baseline with their existing keys, bind mounts,
and named volumes. If the same agent has conflicting definitions or its
volume is missing, compare the local manifests before retrying. Partial
installation preserves installed services outside the selection even when
they are absent from the current template.

On migrated hosts, the top-level `x-onboardrr-preserve-services` list in
`compose.baseline.yml` identifies services that keep their existing Compose
definitions on subsequent baseline runs. Each name must identify a managed
service in that file and appear only once. This keeps image pins, TLS settings,
socket mounts, and references to existing Docker volumes intact. Use
[Compose maintenance](#update-existing-compose-projects) for image updates.
Removing a selected service also removes its entry from the list.

When moving services out of a mixed Komodo stack, keep the remaining
applications in Komodo. Retire only the verified baseline stack references
for that host in the run history so later uninstalls leave those applications
and unrelated registrations intact.

If the baseline fails to start, Onboardrr attempts to restore the previous
deployment. It preserves files changed by another operator and reports
an incomplete rollback. Review the local Compose files, private settings,
and running containers before retrying. Legacy Docker proxy, monitoring, or network projects must
be retired separately if they conflict with the new services.

## Run installation or retirement automatically

Use **Auto** in the terminal UI or pass repeated `--select` options to the CLI:

```sh
onboardrr auto-install lab-pi --public-key ~/.ssh/id_ed25519.pub --apply
onboardrr auto-install lab-server --select ssh --select system --select docker --select nvidia \
  --public-key ~/.ssh/id_ed25519.pub --apply
onboardrr auto-install lab-pi --select wud --select beszel --apply
onboardrr prepare lab-pi --component bluetooth --apply
onboardrr auto-uninstall lab-pi --public-key ~/.ssh/id_ed25519.pub
onboardrr auto-uninstall lab-pi --select wud --apply
```

The displayed order is also the execution order, including when CLI flags
arrive in a different order. In the terminal UI, **Install Docker**
includes registry authentication when configured. New installations keep
Periphery data local on Linux, Raspberry Pi, and NAS hosts. The wizard
does not stage files or request SMB or NFS mounts on Goku.
Linux presets enable SSH, system preparation,
Docker, and Bluetooth. Secondary hosts also select Komodo registration,
Periphery with local Docker storage, the Pangolin site, Docker proxy,
monitoring agents, Newt, Pangolin routes, and final verification.
Each is individually selectable. The direct command
`baseline DEVICE --kind docker --public-key KEY` handles the Docker proxy component.
For Docker proxy, monitoring agents, and Newt, supply the operator's SSH
public key even when previewing just one component in either automatic mode.
An automatic preview checks selection prerequisites locally. It does not
connect to the target or confirm the ownership of a running container.
Request `--select verify` explicitly to recheck a completed installation.
A run with no work reports `skipped`. Failed checks and blockers stop
application with a nonzero exit code. Optional backup warnings remain
visible in the terminal and in the JSON report.
The Pangolin site supplies the Newt credentials for the same Compose project.
Sync the routes after Newt connects. Use `reconcile --through linux` to
verify local Docker readiness and advance historical storage checkpoints.

QNAP has separate QTS/Entware and Docker CLI options. Container Station
supplies the existing engine. Initial SSH bootstrap installs Entware Python
if needed when system preparation is selected. Pi Wi-Fi, NVIDIA, and VNC
are opt-in. Docker Hub authentication, OpenBao Agent, and Termix have
separate options. A component-scoped Linux preparation runs only the
matching Ansible tasks and their prerequisites. QNAP also probes only
the selected preparation area. An interrupted Auto run retains its
provisioning checkpoints and skips host preparation components it already applied.

WUD, Dozzle, Prometheus, and Beszel can each be added or removed separately.
The direct command is `onboardrr monitoring DEVICE --component TOOL`.
Only the selected tool and its endpoint are checked. The local `baseline`
project supplies the agents for Beszel and Prometheus. Configure a separate
authorized Docker endpoint for WUD or Dozzle before enrolling either tool.
The baseline Docker filter serves Kuma, AutoKuma, and local Glances.
The older CLI selections `services` and `monitoring` remain available as
group shortcuts.

Retirement stops on the first blocker and follows ownership records.
Use [selective critical service retirement](platform-retirement.md) to
review and archive a stopped platform project. These roles are opt-in.
For a local Periphery-only preview, run
`onboardrr baseline DEVICE --kind periphery --remove --public-key KEY`.
Adding `--apply` requires all Komodo stacks on the target to be detached.
Onboardrr checks the project and volume, removes only the managed
`komodo-agent`, and verifies its absence before updating the manifest.
Other services and persistent volumes stay in place. The automatic
`--select periphery` operation reports `periphery_status` as `removed`,
`absent`, or `stopped` for a verified legacy shutdown.

By default it removes managed Linux stacks, monitoring, host bindings,
Pangolin, and Komodo registrations and their recorded variables and Newt
credentials. The NAS preset removes its central monitoring registration.
Linux stacks and host cleanup actions can each be selected individually.
Goku export and deployment file removal, data purge, Periphery passkey
deletion, and SSH revocation are separate selections. Purge requires the
mounted Goku data root and selection of export removal. SSH revocation
requires a second verified identity. Shared applications and operating-system
packages remain installed. Optional privileged operations may require
`--ask-become-pass`.

## Retire a Linux device

```sh
python3 -m onboardrr retire lab-pi
python3 -m onboardrr retire lab-pi --apply --organization zero --ssh-target zero.local
```

Apply removes the owned Komodo baseline instances after taking their Compose
projects down. It preserves volumes and shared instances. With Pangolin
configured, the command removes the recorded Newt site when it is offline
and has zero resource dependencies. Other actions appear as pending. Retry
after eligible dependencies are cleared or Periphery is reachable again.
The same apply removes the device's recorded WUD watcher, Dozzle remote,
Prometheus scrape job, Beszel system, and unused host binding in the
monitoring Compose. This works with the device offline. It uses the same
hub and Beszel account as enrollment, validates the Prometheus config
before reload, and redeploys WUD or Dozzle only if needed. Shared entries
and pre-existing entries without an ownership record are preserved.
The preview lists the owned monitoring entries. A failed removal can be
retried with the same command.
If another operator edits Prometheus during a failed reload, Onboardrr
preserves the newer file. Review its contents before retrying. If Beszel
reports a replacement system, check its ID against the recorded enrollment
before making further changes.

For a confirmed Onboardrr enrollment made before ownership tracking, use
`retire DEVICE --apply --include-untracked-monitoring`. It verifies the
existing entries against the device's Komodo address and ports before removal.

Use `--detach-private-routes` with `--apply` and the Pangolin organization or
SSH target to detach an offline site from shared private Host routes named
`<name>.pang`. Shared routes keep their other sites.
Add `--delete-owned-private-route` to delete the device's own single-site
route when Onboardrr recorded its creation during enrollment and Pangolin
still reports the same alias and destination. Existing routes without a
creation record, other private resource types, and public dependencies
require review.

After removing the device's Komodo stacks, preview and then apply host
detachment. Use the sources supplied to `prepare` for the mounts selected
for removal. Existing run records identify the mount targets and their
ownership. The source arguments verify the specific fstab entries.

```sh
python3 -m onboardrr retire-host lab-pi --public-key ~/.ssh/id_ed25519.pub \
  --cifs-source //goku.example.org/compose --nfs-source goku.example.org:/onboardrr-lab-pi
python3 -m onboardrr retire-host lab-pi --public-key ~/.ssh/id_ed25519.pub \
  --cifs-source //goku.example.org/compose --nfs-source goku.example.org:/onboardrr-lab-pi \
  --stop-periphery --apply
```

The command inspects the local Docker socket and checks active mounts and
fstab. It stops if the container inventory is incomplete or another
container uses a selected path. It checks each mount again before unmounting,
then replaces fstab and keeps a private backup on the host.
`--stop-periphery` disables automatic restart and stops the agent whose
Compose labels match the owned deployment file. For outbound recovery, the
command verifies the local Compose path, device identity, and data and key
mounts. Stopping that agent requires a single owned Komodo registration.
Apply uses sudo on
non-root accounts. Add `--ask-become-pass` when sudo requires a password.

After detaching storage, add `--remove-network` to preview or remove the
device's empty Docker bridge. Outbound recovery labels new bridges with the
device ID and records their full Docker ID. Retirement requires both to
match and blocks if another container uses the bridge. Older bridge records
with only a name are preserved and require review.

When retiring Goku resources, keep the Compose and data directories
separate. Onboardrr checks the resolved locations for overlap and requires
confirmation that the recorded host mounts are detached. It rechecks both
managed deployment files after the SSH check and before removing either.

### Retire managed OpenBao Agent credentials

This is a separate, optional maintenance action. Stop the Compose and
Komodo OpenBao agents before using it, while SSH access is still available.
Update the controller's [Compose](../provisioning/openbao/onboardrr-compose-managed.hcl)
and [Komodo](../provisioning/openbao/onboardrr-komodo-managed.hcl) policies
to allow SecretID lookup on the dedicated AppRole mounts.

```sh
onboardrr retire-agent-credentials lab-pi --public-key ~/.ssh/id_ed25519.pub
onboardrr retire-agent-credentials lab-pi --public-key ~/.ssh/id_ed25519.pub --apply
```

The preview and application check the local Docker engine over SSH.
Onboardrr verifies ownership of both identities before revoking any
SecretID. It saves a version-checked retirement intent in the bootstrap
record so an interrupted operation can resume with the same command.
Each pending identity must retain its saved SecretID accessor. If an
accessor is missing or has changed, Onboardrr stops before revoking either
identity. An incomplete Docker inventory also blocks retirement.
An unmanaged or changed identity requires manual review. Revoking a
SecretID prevents future logins with it. Existing tokens and previous
KV versions are unaffected. To enroll again, use the OpenBao Agent
setup with `--ensure-openbao-agent --apply`, adding
`--require-komodo-agent` on a Komodo Core host.

### Clean up shell and storage access

Use `retire-shell` to clean up the Linux operator's Bash aliases before
revoking SSH access:

```sh
python3 -m onboardrr retire-shell lab-pi --public-key ~/.ssh/id_ed25519.pub
python3 -m onboardrr retire-shell lab-pi --public-key ~/.ssh/id_ed25519.pub --apply
```

The command uses the enrolled SSH account and needs no sudo. It recognizes
the managed block installed by `prepare`, preserves the rest of `.bashrc`,
and keeps a private backup on apply. Edited or ambiguous blocks report
`review` and require manual inspection.

After SMB detachment, run `retire-smb-credentials DEVICE --public-key KEY`
to preview removal of the device's local credentials. The check needs sudo
because the files are private. Add `--ask-become-pass` if needed and
`--apply` to remove the verified credential file and its ownership marker.
The command checks mounted SMB targets and fstab references. Older files
without a marker and files with edited contents require manual review.

After Periphery has disconnected, an administrator can remove the owned
Komodo server registration with
`python3 -m onboardrr retire lab-pi --apply --unregister-server`.
The command leaves the registration pending while the agent is connected
or a stack, deployment, repository, builder, or onboarding key references it.

Use `komodo unregister lab-pi` to preview removing just the owned Komodo
registration. Add `--apply` to remove it and keep the OpenBao passkey.
Add `--delete-passkey` to include the device's OpenBao Periphery record and
all its versions in the same operation. Onboardrr removes that record only
after it verifies the Komodo server is gone. Use a separate scoped token
with the [Periphery retirement policy](../provisioning/openbao/onboardrr-periphery-retirement.hcl).
Set `periphery_retire_token_file` in
the controller configuration or `ONBOARDRR_BAO_PERIPHERY_RETIRE_TOKEN_FILE`.
Both choices are available under **Maintenance** in the TUI. Removing the
registration reopens its checkpoint so the same device can be registered again.

After removing the server registration and the Pangolin site, preview or
retire its variables and Newt credentials.

```sh
python3 -m onboardrr retire-credentials lab-pi
python3 -m onboardrr retire-credentials lab-pi --ssh-target zero.local --apply
```

Apply uses an administrator Komodo API key and the same Pangolin and
OpenBao settings as enrollment. It preserves names referenced by other
Komodo resources and values that changed. Newt credentials installed by
the current enrollment flow carry an ownership fingerprint. Older pairs
without that record require manual review. Removal patches only the two
fields in the current OpenBao record, leaving unrelated secrets and
historical KV versions intact.

After detaching the NFS mount, preview and optionally disable the dedicated
QTS export before purging the backing data.

```sh
python3 -m onboardrr retire-export lab-pi --goku-ssh goku.local
python3 -m onboardrr retire-export lab-pi --goku-ssh goku.local \
  --public-key ~/.ssh/id_ed25519.pub --ask-become-pass --apply
```

Use `--client-ip` if the inventory uses a DNS name. The command requires
the device-owned data directory and mount, verifies the corresponding
share and its single client, and checks detachment over trusted SSH before
apply. Apply uses QTS's native NFS re-export and checks that unrelated
exports persist. It keeps the shared-folder definition and backing data.

Purge is a separate operation after host detachment. The
controller needs access to the Goku parent directory, mounted at the path
provided in `--goku-data-root` or `--goku-compose-root`.

To remove only the deployment files, use `retire-goku-files` with the
mounted Compose share. Preview shows the recorded files and their status.
Apply requires the device's Komodo stacks and its active and persistent
Goku mounts to be detached.

```sh
python3 -m onboardrr retire-goku-files lab-pi --goku-compose-root /mnt/goku-compose
python3 -m onboardrr retire-goku-files lab-pi --apply \
  --goku-compose-root /mnt/goku-compose --public-key ~/.ssh/id_ed25519.pub
```

Apply checks each file against the digest recorded when Onboardrr staged
it. Edited files and older records without a digest require review.
The device directory, its other files, and backing data are kept.

```sh
python3 -m onboardrr retire lab-pi --purge
python3 -m onboardrr retire lab-pi --purge --apply \
  --organization zero --ssh-target zero.local \
  --goku-data-root /mnt/goku-komodo-data \
  --public-key ~/.ssh/id_ed25519.pub
```

Apply verifies that the device's Komodo stacks and Pangolin site are gone
and checks active and persistent mounts over trusted SSH. It purges only
recorded device-owned directories within the selected root. It preserves
reused paths and blocks targets containing active filesystem mounts.

Revoke the enrolled SSH key after the other retirement actions. Both
public key paths identify keys for the same target account. Load the
distinct fallback identity into the controller's SSH agent first.

```sh
python3 -m onboardrr retire-ssh lab-pi --public-key ~/.ssh/id_ed25519.pub \
  --fallback-public-key ~/.ssh/lab-fallback.pub
python3 -m onboardrr retire-ssh lab-pi --public-key ~/.ssh/id_ed25519.pub \
  --fallback-public-key ~/.ssh/lab-fallback.pub --apply
```

Apply uses the fallback connection to remove the exact owned entry, then
opens a new fallback session. If the new session fails, the controller
attempts to restore the entry through the original fallback connection.
Entries with changed options or duplicates require review.

## Manage legacy Periphery exports

The following maintenance commands are for existing shared deployments.
The CLI still accepts `prepare --component goku-mounts` for their mounts.
For local installations, skip this section. The controller reads the
Naruto reference and stages the files on Goku over trusted SSH, with no
controller-side mount required. Set `goku_host` in the controller settings
to select a different NAS SSH endpoint.
Set `goku_mount_host` if Linux devices use a different address for mounting
Goku, such as its LAN IPv4 address when mDNS is unavailable on those devices.

Pass `--nfs-export /onboardrr-DEVICE` when the NAS exposes a dedicated
Periphery data share. Use the same export path in the Linux
`prepare --nfs-source` value. The path inside the container stays the same.

At the `goku-files` checkpoint, render and stage the files using Goku's
`/share/compose/naruto/docker-compose.komodo.yml` and the bundled environment
template:

```sh
python3 -m onboardrr periphery lab-pi
```

This updates the host identity and monitoring address, preserves the network
settings, and retains the unexpanded secret marker. It refuses to overwrite
a different file. For the default export `/onboardrr-<device>`, staging also
creates the backing directory and activates the QTS NFSv4 export for the
device's LAN IPv4 address. It reuses a matching export and rejects conflicting
paths and clients. The staging SSH account needs QTS administrative access.
If sudo prompts, Onboardrr uses the Goku credential from
`hosts/goku/smb` on the configured Goku endpoint when its username
matches the SSH account. Set up
nonstandard exports on the NAS. Staging leaves validation pending.

Set the host's `KOMODO_PASSKEY`
to the same value from `hosts/<device>/periphery` that was used to
register it. The rendered Compose uses that value for `PERIPHERY_PASSKEYS`.
For an agent using the cache-based Compose, populate the device's OpenBao
Agent `periphery.env` cache with `PERIPHERY_PASSKEYS` from the same record.
New files are staged in the device directory on Goku with ownership digests.
New Linux preparations install the managed `dcu` alias for local Docker Compose
and OpenBao Agent. Re-running preparation updates the older managed alias that
called the Goku `docker-env-generate-and-up.sh` script.

## Resume the Linux onboarding checkpoints

After Komodo registration, stage the rendered Compose file and unexpanded
template in the device's Goku Compose directory. Prepare the Linux mounts
and start Periphery using the agreed deployment configuration. Verify the
staged files, persistent mounts, Docker network and recorded Komodo server
before applying the baseline.

```sh
python3 -m onboardrr reconcile lab-pi --apply \
  --cifs-source //goku.example.org/compose --nfs-source goku.example.org:/onboardrr-lab-pi \
  --public-key ~/.ssh/id_ed25519.pub
```

Without `--apply`, the command checks the next pending preparation stage.
Apply records completed stages and stops at the first failed check. On retry
it resumes there. Resources found through reconciliation are recorded as
reused when ownership is unknown, so retirement preserves them. Previously
recorded ownership continues to apply. At `komodo-stacks`, continue with
Pangolin enrollment, baseline deployment, and the final verification.
Linux preparation creates the device's local Docker bridge when missing.
Reconciliation records ownership only when the bridge carries the device
identifier label.

### Start Periphery on a new device

At the Periphery checkpoint, choose **Start and verify Periphery** in the
terminal interface or run:

```sh
onboardrr reconcile lab-pi --through linux --apply --public-key ~/.ssh/id_ed25519.pub
onboardrr periphery-recover lab-pi --bootstrap --apply --public-key ~/.ssh/id_ed25519.pub
```

Bootstrap requires the Komodo server created by the current run. It detects
the Core version and pairs its host-local agent using an X25519 key. The
private key stays on the device and the agent connects to Core over TLS.

### Recover an outbound Periphery agent

After reinstalling Linux, verify the new SSH host key, enroll the operator
key, run the SSH preflight, and prepare Docker. Then preview and apply recovery:

```sh
onboardrr periphery-recover lab-pi --expected-version 2.3.4 --public-key ~/.ssh/id_ed25519.pub
```

Use the Komodo API connection supplied for registration. The command
reuses the outbound server recorded in run history. Supply its verified
`--server-id` if the history is ambiguous. If the original private key was
lost, add `--replace-agent-key` to update that offline server's public key.
Recovery checks the agent's mounted key directory. The Compose directory
must match the initial inspection during preparation and startup. Onboardrr
verifies that Komodo saved the key before enabling a newly registered server
and checks it again after activation. If the agent reports a different key
at startup, recovery stops without advancing the run.
Periphery uses a local Docker volume and its outbound connection to Core.

### Migrate installed Komodo storage to local Docker

Use **Maintenance → Move Komodo storage to local disk** or preview the
operation for a host with:

```sh
onboardrr localize-storage lab-pi --public-key ~/.ssh/id_ed25519.pub
```

Add `--apply` to perform the migration. Onboardrr verifies the recorded
Compose project and the deployed environment, stops the affected services
during the copy, compares the copied data, and recreates only those services.
On a Core host it also migrates the Core keys. The original volumes and
NAS data are preserved. The previous manifest is saved beside the active
file with the `.before-local-storage` suffix. A failed copy or restart
normally restores the old deployment. If the manifest changes during a
failed restart, Onboardrr preserves the edit, the backup, and the new
volumes for manual review.

Each destination volume receives an `io.onboardrr.storage-migration` label
specific to that migration. Onboardrr checks ownership before copying data,
after recreating the services, and before removing a volume during rollback.
If another process replaced the volume, inspect it before retrying. Avoid
changing Docker volumes while a migration is running.

## Enroll devices in central monitoring

### Manage Glances

Deploy the local monitoring group on the secondary host first. Select
**Glances agent and registration** in the automatic install checklist to
register the agent with the hub. Both hosts must be connected to Komodo.
Verify their OpenBao IPv4 aliases and grant the controller read access to
`services/glances/PORT`.

```sh
onboardrr monitoring lab-pi --component glances --public-key ~/.ssh/id_ed25519.pub
onboardrr monitoring lab-pi --component glances --public-key ~/.ssh/id_ed25519.pub --apply
onboardrr monitoring lab-pi --component glances --remove --apply
```

Onboardrr checks the running agent and its Compose file over SSH. For a
local baseline agent, enrollment updates the static list and gateway route
in `ONBOARDRR_MONITORING_STACK` (default `zero-monitoring`) and verifies
the route from the LAN. It leaves the host's Komodo stacks untouched.
If the local agent is missing, start the monitoring group before retrying.
Older hosts without a local baseline can still use Komodo's
`stack-monitoring` template.

Removing a local agent's registration only clears hub entries recorded as
created by Onboardrr. The local agent remains in the baseline. Existing
operator-managed registrations are preserved.

Set `ONBOARDRR_MONITORING_HOST` to the SSH host running the central tools,
and `ONBOARDRR_BESZEL_URL` to the Beszel HTTPS origin. The SSH alias must
already have a trusted host key and allow the operator to access Docker.
The hub also needs Python 3 with PyYAML. Set
`ONBOARDRR_MONITORING_STACK` if the existing inline Komodo stack is named
something other than `zero-monitoring`. These settings also accept
`monitoring_host`, `beszel_url`, and `monitoring_stack` in the controller's
`config.toml`.

Use the controller's OpenBao deployment token to read
`onboardrr/deployments/monitoring`. This record contains
`beszel_identity` and `beszel_password` for a Beszel user allowed to add
systems. When the password already lives in `services/beszel/PASSWORD`,
omit `beszel_password` and grant the controller read access to that field.

On Linux and NAS, deploy the Docker proxy and monitoring agents in the
local baseline before central enrollment. `verify --apply` can enroll
the device before closing the run. The automatic workflow enrolls each
selected integration separately after verifying the host.

```sh
onboardrr monitoring lab-pi
onboardrr monitoring lab-pi --apply
```

Set the device's `<DEVICE>_IP` Komodo variable using its uppercase name
with underscores for hyphens. Monitoring reads that address and the existing
`DOCKER_API_PORT`, `NODE_EXPORTER_PORT`, and `BESZEL_AGENT_PORT` variables
from Komodo. When Komodo publishes the host address or `DOCKER_API_PORT` as
a secret, grant the controller token read access to `hosts/<device>/IP` or
`services/docker/API_PORT`, respectively. The monitoring stack keeps its
Komodo aliases for Compose bindings. Use `--ipv4` to require that the supplied
address matches the registered address.

Enrollment checks all three host endpoints from the hub. It adds a Beszel
system, reconciles the WUD watcher and Dozzle endpoint using Compose variable
references bound to Komodo variables, adds a six-hour WUD schedule when the
watcher has no schedule, and validates the Prometheus target
configuration before reloading it with
SIGHUP. Komodo redeploys only WUD or Dozzle when its live configuration
needs to change. Beszel and Prometheus receive the endpoint values resolved
from Komodo. Prometheus uses its existing writable config mount and keeps a
private backup on the hub. Re-run enrollment after a partial failure to reuse
entries already applied.

## Register SSH connections in Termix

Set `termix_url` to the Termix HTTPS origin in the controller's
`~/.config/onboardrr/config.toml`. Store a Termix API key and an existing
SSH credential's numeric ID as `api_token` and `credential_id` in
`services/termix/onboardrr`. The key needs permission to list, create, update,
and delete its account's SSH hosts and edit their plugin settings. The
OpenBao controller needs read access to this one record.

Auto installation selects Termix when the origin is configured. For an
existing device, run `onboardrr termix DEVICE` to preview and add
`--apply` to register or update it. The entry appears at the root as
`SSH_USER@DEVICE` with the inventory's SSH port and profile tag `rpi`,
`server`, or `nas`. Onboardrr applies the host settings used by Naruto
for Docker, the file manager, host metrics, session recording, Mosh, and
tunnels. Reapplying moves an older managed entry to the root and fixes
any missing settings. Termix stores an IP address. The controller resolves
hostnames and prefers a unique IPv4 result when one is available.
Use `--address` to specify the IP reachable from Termix if DNS is ambiguous.

An existing matching SSH entry is reused. Auto uninstallation and
`onboardrr termix DEVICE --remove --apply` remove only the entry marked
with the device's Onboardrr identity. Termix retains the shared credential.

## Authentik logical replication

Use `install-stack authentik <device> --topology authentik-logical-publisher`
on the PostgreSQL publisher. Provide `AUTHENTIK_LOGICAL_RELAY_IP` on its
default Docker network and set `AUTHENTIK_LOGICAL_REPLICA_FIRST_CIDR`
and `AUTHENTIK_LOGICAL_REPLICA_SECOND_CIDR` to the wired replica addresses.
The relay binds port 46433 on the host's LAN IP and passes PostgreSQL
TLS through to the publisher. Provision the publisher's PostgreSQL
authentication rules before enabling the relay.

The relay resolves `authentik-postgres` through Docker's embedded DNS and
refreshes the backend when the container address changes. It can start
before the publisher has a DNS record, and disconnects existing sessions
when health checks mark the publisher down. Keep exactly one authoritative
publisher advertising that name on the enrolled network.

For an authorized update of an existing relay, save the currently mounted
configuration and its permissions. Check the candidate with `haproxy -c`
using the relay's pinned image and existing replica CIDRs. Onboardrr
reports existing asset differences for review. After approval, replace
the mounted file and recreate only `authentik-logical-relay` in its existing
Compose project to pick up the replacement inode. Expect a brief replication
reconnect. Check TLS and WAL progress on both replicas, and confirm rejection
from an unapproved source. If validation fails, restore the saved file and
recreate only the same relay. Leave the PostgreSQL publisher and the
application writer relay in place during this update.

Use `install-stack authentik <device> --topology authentik-logical-replica`
on each standby. Set `AUTHENTIK_LOGICAL_REPLICA_ROOT` to the SSD
directory, with separate `database` and `socket` directories and a private
`credentials/replica-admin-password` from OpenBao. The database mount
parent must be traversable by the image's PostgreSQL user. Keep the
containing host directory private. Apply initializes a socket-only
PostgreSQL 16 instance. Load the publisher schema and install the
subscription as separate steps. These topologies do not grant any
standby write authority or alter the Authentik routes.

The replica uses peer authentication for the local PostgreSQL administrator.
Run maintenance commands with `docker exec -u postgres`. Only the application
role can authenticate to the Authentik database with SCRAM on this socket.
Keep that role at `NOLOGIN` until the node has exclusive writer authority.

Use `install-stack authentik <device> --topology authentik-logical-standby`
to stage the server and worker. Set `AUTH_ORIGIN_ROOT` to the directory
containing media, custom templates and the rendered application files.
The logical standby uses the replica's local socket. The recovery profile
requires the private, short-lived file `/run/onboardrr-authentik/armed`
containing the application password from OpenBao. Revoke the SQL role,
terminate its sessions and remove the application containers before
removing this file. Unlinking a mounted file alone cannot revoke access.

Use `install-stack authentik <device> --topology authentik-writer --stage-only`
on the primary. Reserve `AUTHENTIK_WRITER_IP` on the default network.
Set `AUTHENTIK_ADMISSION_DIR` to a private directory with the two reviewed
modules `admission_gate.py` and `failover_authority.py`, the read-only voter
client files, `authentik.json` and the node's `generation.json`. Use container
paths under `/admission`, the cluster ID, three distinct HTTPS endpoints,
the `authority-reader` identity, and the key `/homelab/failover/authentik`.
The internal readiness endpoint listens on `0.0.0.0:8080`. Neither service
publishes ports. The check starts closed and dropping authority disconnects
existing relay clients.

Before switching clients, restrict PostgreSQL access to the application
role over TLS through this relay's single address and reject direct access.
Configure both clients to verify the database certificate. Check actual
SQL session termination and pending transactions independently before promotion.
The relay does not grant etcd permissions, create a writer or promote a database.
Run `ONBOARDRR_TEST_WRITER=1 python -m unittest discover -s tests -p test_authentik_writer.py`
to exercise active connection loss on an internal network using preloaded images.

## Critical-service failover quorum

Select the optional `failover-quorum` role for an enrolled voter or use
`install-stack pangolin <device> --topology failover-quorum`. A voter can
run on a Linux server, Raspberry Pi, or a supported Container Station NAS.
The role runs a pinned upstream etcd image as a local Compose project.
Komodo does not own it.

Stage all voters with `--apply --stage-only` after provisioning member
certificates, an empty private data directory for a new cluster, and the
`failover-quorum.env` OpenBao Compose cache. Set `FAILOVER_BIND_IP`,
`FAILOVER_ETCD_MEMBERS`, `FAILOVER_ETCD_PEER_NAMES`, `FAILOVER_ETCD_TOKEN`,
`FAILOVER_ROOT`, and `FAILOVER_UID_GID` for each voter. Use the same
membership and cluster token for the whole cluster and unique peer
private keys. Bind LAN ports 52379 and 52380 only to the enrolled member
address. Start the staged members together on first bootstrap so etcd can
form a majority. Verify quorum and initialize etcd authentication before
enrolling application checks. Preserve the member data directory when
reapplying the role.

For a protected Komodo Core, set `KOMODO_CORE_NETWORK` and
`KOMODO_FENCE_RUNTIME_DIR=/run/onboardrr-komodo` in the existing
OpenBao-rendered Compose environment after installing the host fence.
The Docker network must use the `komodo-ha` Linux interface and contain
only the Core and its database containers. Keep Periphery on the shared
host network and migrate it to the existing outbound connection model.
Qualify the primary backend and recovery publisher against the guarded
paths before moving the Core.

The `komodo-standby` role includes a UNIX relay gated by a read-only
admission probe. Set `KOMODO_ADMISSION_DIR` to the private probe directory
and `KOMODO_ADMISSION_ENDPOINT` to the bridge gateway and probe port
selected in `standby-gate.json`. The host-network probe binds only that
gateway so the relay can reach it from the internal default network.
Keep the bound inputs private and stage the role against a verified
standby generation before enabling recovery.

For the Pangolin primary, set
`PANGOLIN_FENCE_RUNTIME_DIR=/run/onboardrr-pangolin` after installing the
native host fence. Onboardrr checks the readiness marker and configures
both Gerbil and Traefik to wait for it before listening.
Set `PANGOLIN_INGRESS_DNS` in the rendered Compose environment when
Gerbil needs an explicit resolver for the shared Gerbil and Traefik
network namespace. Verify that the resolver answers the Traefik plugin
hostname before recreating ingress.

For direct Docker bridge fencing, keep the same default network and
provide fixed `PANGOLIN_APP_MAC`, `PANGOLIN_GERBIL_MAC`,
`PANGOLIN_DATABASE_MAC`, and `PANGOLIN_SQL_RELAY_MAC` values
in the host's rendered environment. Match each value to its service's
root-owned enrollment under `/run/onboardrr-pangolin/direct-endpoints`.
Use the ingress marker on the standby as well. The replica template
records PostgreSQL diagnostics in private, rotating UTC JSON logs.

## Update existing Compose projects

In **Maintenance**, choose **Update Compose files via WUD**.
Select the SSH key, load the host's files, and select one or more entries.
Onboardrr lists Compose files directly in `~/.docker/compose` on the selected
host. The action uses the same files for WUD updates and deployment.

```sh
onboardrr compose-update lab-pi --list-files --public-key ~/.ssh/id_ed25519.pub
onboardrr compose-update lab-pi --file compose.komodo.yml --file compose.openbao.yml \
  --public-key ~/.ssh/id_ed25519.pub
```

The preview lists the services in each selected file and the tags offered
by WUD for the same image, current tag, platform, and update filters.
`--apply` replaces matching literal `image` values directly in the selected
files while preserving comments and formatting. In the terminal, **Apply and
deploy** also pulls the changed images, recreates the affected running
services, and waits for them to start. The equivalent CLI adds `--apply
--deploy`. The deployment uses the existing project's Compose files and
environment, including the OpenBao Agent cache when configured.
It requires the changed services to match a running local Compose project
and leaves unrelated services alone. If a deployment fails after the files
are written, the output lists the saved files and the failed project.
Repeat the same selection and deployment mode to [resume a Compose update](compose-recovery.md).
The journal preserves the chosen tags even when WUD has moved on.

For the Komodo database, select `compose.komodo.yml`. WUD tracks both
images, and the preview waits for compatible FerretDB and DocumentDB tags
on the same PostgreSQL major version. Applying stops Komodo Core and
FerretDB, starts PostgreSQL with the selected DocumentDB image, and updates
and verifies the installed DocumentDB extension before starting FerretDB
and Core in order. If a step fails, reapply the action to resume the saved
pair. While that upgrade is pending, the deployed-project shortcut cannot
restart Komodo. Resume with `compose.komodo.yml` to complete the database
checks first.

### Update by deployed project name

Onboardrr discovers running Compose projects through Docker on the selected
host. Its SSH operator needs access to Docker, the recorded Compose files,
and their environment files. Projects stored exclusively in Komodo are
skipped and reported with the reason.

With `--all --apply`, Onboardrr continues with the remaining projects after
a project fails. The command exits with a nonzero code if any project failed.
Check the `projects` section for each outcome before retrying. A `partial`
report with only skipped sources does not cause a nonzero exit.

```sh
onboardrr compose-update lab-pi --all --public-key ~/.ssh/id_ed25519.pub
onboardrr compose-update lab-pi monitoring --public-key ~/.ssh/id_ed25519.pub --files-only --apply
```

Set the WUD HTTPS origin in `services/wud/onboardrr` as `url`, in the
controller settings as `wud_url`, or with `--wud-url`. Use an `api_token`
in the WUD record, or configure its `username` for Basic authentication
with the existing `services/wud/PASSWORD` record. The
`ONBOARDRR_WUD_TOKEN` environment override takes precedence. An environment
token uses the controller's WUD origin, falling back to the URL in OpenBao.
Credentials from OpenBao use its recorded URL, falling back to the controller
origin. A one-off `--wud-url` request is anonymous unless the hostname and
HTTPS port match that configured origin.

WUD suggestions apply when the watched container and tag still match.
`--files-only --apply` validates and writes the image overrides beside the
recorded Compose files and reports their paths. The original Compose and
environment files are preserved. For projects started from independent
sets of Compose files, each set gets its own override. To deploy the
selected versions, use `--apply` without `--files-only`. That mode pulls
images for the selected services, keeps their volumes, and waits for
them to start. Use `--refresh` for a single-project refresh of configured tags
without consulting WUD.

When a host's recorded environment paths changed, the operator can add a
private `~/.config/onboardrr/compose-sources.json`. Its optional
`replace_env` object maps missing environment paths to ordered lists of
local environment files. Its optional `append_env` object maps Compose
paths to additional environment files. Use absolute paths on the target.

### Use OpenBao Agent with Docker Compose and Komodo Core

For the Raspberry Pi and Linux server profiles, `prepare --apply`
provisions OpenBao Agent when selected in **Auto** or when run with
`--ensure-openbao-agent --apply`. When explicitly applying
`--component openbao-agent`, supply the agent configuration or use
`--ensure-openbao-agent`. Otherwise the step remains incomplete.
Onboardrr uses the existing controller
connection to create a missing host AppRole and bootstrap record. At
initial controller setup, enable the dedicated `onboardrr-compose` AppRole
mount, install the [host policy](../provisioning/openbao/onboardrr-compose-host.hcl)
with its mount accessor, and add the
[managed bootstrap rules](../provisioning/openbao/onboardrr-compose-managed.hcl)
to the controller policy. Agents can read their own project records and their own Periphery
passkey, which renders directly into the cache. If no project or Periphery
record exists yet, the agent renders the device's hostname as a local
defaults file.

Onboardrr checks the project list returned by OpenBao and validates the
agent configuration before adding a project to the bootstrap record. If
the record marks a Komodo identity as retired but still contains its
SecretID, resolve the conflicting retirement state before retrying setup.

Existing deployments can still use `ONBOARDRR_BAO_AGENT_TOKEN_FILE`. Provide
a private token file with the
[Compose bootstrap read policy](../provisioning/openbao/onboardrr-compose-bootstrap.hcl),
and configure `ONBOARDRR_BAO_URL` and `ONBOARDRR_BAO_LAYOUT`.
Use `ONBOARDRR_BAO_AGENT_AUTH_MOUNT` for an AppRole mount other than
`approle`. The controller token stays on the controller.

For manually managed agents or custom project secrets, configure these records:

| Split KV v2 path | Legacy path relative to the deployment mount | Content |
| --- | --- | --- |
| `hosts/<device>/compose-agent` | `deployments/compose-agent/<device>` | `role_id`, `secret_id`, a comma-separated `projects` list, and optional `host_ip` and `docker_api_port` overrides |
| `hosts/<device>/compose/<project>` | `deployments/compose/<device>/<project>` | A `dotenv` field containing a Compose-compatible environment file, a `variables` JSON object with string values, or both |

For an existing Agent that renders from several OpenBao paths, the bootstrap
record can include `auth_mount` and a `legacy_templates` object keyed by project
name. Store the template source using the active KV paths. Update any absolute
paths in the custom templates and the existing agents' configuration when
migrating to the split layout. The Agent keeps rendering
from the referenced secrets through the existing AppRole. Linux preparation
reuses an existing operator-owned `~/.config/docker/compose-openbao/cache`
for those records.

Add host-wide variables to the `variables` object in
`hosts/<device>/compose/config`. The agent renders them to `config.env`
and checks for changes every 30 seconds. Variables in configured project
records are rendered into their matching environment file as well.
For migrated agents with a legacy `config` template, the bootstrap record
uses `compose_config_variables: true` to append these variables to the
existing host configuration. Give that AppRole read access to the exact
host's config record. If the same key occurs in both sources, the value
from `variables` takes precedence.

Assign each device a separate [OpenBao AppRole](https://openbao.org/docs/agent-and-proxy/autoauth/methods/approle/)
with read permission on its own project records, for example:

```hcl
path "hosts/data/lab-pi/compose/*" {
  capabilities = ["read"]
}
```

Configure unlimited uses for the AppRole token and SecretID so the agent can
renew and authenticate again after restarting. Choose the SecretID lifetime
and renew it in the bootstrap record before it expires. Re-run preparation
to install replacement credentials. Use the OpenBao UI or a protected
input file for secret values. Host credentials stay in the operator's private
`~/.config/docker/openbao/compose/agent` directory.

Preparation generates `~/.config/docker/openbao/compose/compose.yaml` for
`openbao-agent-compose`, using the enrolled account's UID, GID, and home.
The shared `~/.config/docker/openbao/compose.env` supplies `URL_BAO`,
`DOCKER_HOSTNAME`, `HOST_IP`, and `DOCKER_API_PORT` on every host. The playbook
uses the primary IPv4 address detected by Ansible, falling back to an IPv4
inventory address, and defaults to Docker API port `2380`. Override the IP
or port in the bootstrap record, or set `ONBOARDRR_DOCKER_API_PORT` on the
controller to override the default port. AutoKuma Docker labels carry the
host name and IPv4 address, for example `"zero", "192.0.2.12"`. The
AutoKuma `docker` snippet selects TCP and adds the shared Docker API
port. Configure the same published API port on every monitored host.
Both agent variants belong to the Docker Compose project `secrets` and use the
`docker.stack: secrets` label. Preparation starts only the requested agent
service within that project. The generated Compose file includes the host
name, Homepage URL, and Kuma connection details so the labels resolve when
the agent is recreated without a Compose environment file.

On Zero, both agents join the existing `zero` Docker network and connect to
OpenBao at `http://openbao:8200`. Hosts without an internal endpoint use
`ONBOARDRR_BAO_URL`. The controller and the agents' Homepage links also use
that URL. If OpenBao moves, set the new host, Docker network name, and
internal address in the Linux role's `onboardrr_openbao_internal_endpoints`
mapping. Use a trusted Docker network local to that host with OpenBao already
reachable at the configured address.

The agent renews authentication and renders owner-only `0600` files in
`~/.config/docker/openbao/compose/cache`. Docker checks that every configured
output is a readable, nonempty file without opening it. An existing render can
remain readable during an OpenBao outage, so this check covers rendered files
only. Managed Compose agents render `USER`
from `hosts/common/USER`. The managed AppRole needs read access to that exact
path. On re-preparation, the legacy managed
agent is stopped after the new cache is verified. Installations still using
the legacy cache continue to work with `dcu`.
`prepare` also installs the Bash aliases, including `cdcompose` and `dcu`
on both Linux profiles and `cdconfig` on the server profile. From the stack's
directory, run:

```sh
dcu
dcu baseline --dry-run
dcu komodo --dry-run
dcu --project-name my-project --pull always
```

`dcu` runs `docker compose up --detach` on the local Docker host. For a
manual Compose command, use `env -u HOSTNAME docker compose` so the
host value in the selected environment file takes precedence.

For a project declared by the agent, it preserves the project's environment files
and adds the rendered file as the last `--env-file`. It stops if that file is
missing or has unsafe permissions. Use `--project-name` if the project name
depends on interpolation, or `--file` to select a Compose file explicitly.
The launcher also recognizes `--project-directory`, `--profile`, and
`--env-file`. Additional options go to `docker compose up`.
Use `dcu NAME` to select `compose.NAME.yml` in the current directory. The launcher uses `NAME` as the project name
unless `--project-name` is supplied. For named projects it loads the managed
OpenBao `config` environment when available. The named Komodo Compose file
also loads the managed `periphery` environment. Use `--dry-run` to preview
what Compose would change.
When Periphery is deployed from `compose.komodo.yml`, `dcu komodo` reuses its
installed project's environment.

From `~/.docker/compose`, run `dcu baseline --dry-run` to preview the
common services, then `dcu baseline` to start them. The launcher loads
available OpenBao environments for `config`, the host, `komodo`, and
`baseline` in that order. The operator's private settings in
`~/.config/onboardrr/platform/baseline.env` come last. Keep this file
readable only by its owner (mode `0600`).

Onboardrr writes generated files directly in `~/.docker/compose`.
`compose.baseline.yml` contains Periphery and the OpenBao agents alongside
the other common services. `compose.komodo.yml` contains the optional Core
and database services. The optional OpenBao server uses `compose.openbao.yml`
and the Compose project name `secrets`, including when launched with
`dcu openbao`. Keys, AppRole credentials, and rendered secrets stay in their
private directories.

### Edit the Compose templates

The controller reads new manifests from
[`provisioning/templates/compose`](../provisioning/templates/compose).

| File | Used for |
| --- | --- |
| `authentik.yml`, `komodo.yml`, `pangolin.yml`, `openbao.yml` | Platform stack installation |
| `baseline.yml` | Common Docker proxy, monitoring agents, Newt, Periphery, and both OpenBao agents |
| `komodo-recovery-receive.yml` | Komodo recovery receiver, with the recovery script supplied by the site |
| `pangolin-upstreams.yml` | Authentik and OpenBao Traefik services in the existing Komodo network stack |

Use the upstreams as a fragment of the existing network project. Set
`${HOME}` to the target user's home and supply the host network name and IP
through `${HOSTNAME}` and `${HOST_IP}`. The two private listeners default to
18480 (`AUTHENTIK_UPSTREAM_PORT`) and 18280 (`OPENBAO_UPSTREAM_PORT`).
Each reads its own dynamic configuration. Neither publishes a host port.
The SQL relay for Pangolin replicas uses the shared
[`pangolin-logical-relay.cfg`](../provisioning/templates/platform/pangolin-logical-relay.cfg).

Define each service as a YAML mapping. Each explicit key must be unique
within its mapping. You can override a value inherited through a YAML merge.
When customizing `baseline.yml`,
retain the agents and named volumes needed for your installation.
OpenBao setup requires both agent definitions and their images. Keep the
Core-specific Periphery settings for hosts running Komodo Core.

The Goku preparation step handles the Periphery data directory and its
NFS export. Periphery and OpenBao setup may generate bootstrap manifests
from `baseline.yml` before the baseline is deployed. Host paths use `${HOME}`
and host identity uses `${HOSTNAME}`. The `docker.stack` label matches the
final Compose project name. The managed services set `komodo.skip` to an
empty value.

New deployments use WUD's observed image versions when the repository,
platform, and tag filters match. For a new image without a matching WUD
watcher, Onboardrr selects the newest compatible versioned tag from Docker
Hub or GitHub Container Registry. It applies the template's WUD tag rules.
When the template specifies a version, filter variables such as
`${major}` use that version even when WUD watches a different release
on another host. Onboardrr resolves the whole project before applying
the image changes. Give each service a separate inline image reference
when updating existing YAML files.

New standalone installations use PostgreSQL 18 on Bookworm for Authentik,
19 on Alpine 3.24 for Pangolin, and 19 on Bookworm for OpenBao's optional
PostgreSQL backend. The templates track patch releases within each major.
They mount the host's `db` directory at `/var/lib/postgresql` so the image
can create its own versioned data directory. Migrate older clusters with
`pg_upgrade` or a verified dump and restore before switching versions.
The enrolled Authentik topology defaults to PostgreSQL 16. The replicated
Pangolin topology and Komodo DocumentDB default to PostgreSQL 17. See the
[PostgreSQL 18 staging roles](#stage-postgresql-18-for-authentik-and-pangolin)
for the separate Authentik and Pangolin migration manifests.

Edit the service definitions and use Preview in the corresponding action.
Keep the project and service names expected by the action. Keep deployment
values and credentials in OpenBao and reference them with `${VARIABLE}`
placeholders. Editing a template does not update a running stack by itself.
The installer still checks existing manifests before replacing them.

A checkout uses these files immediately with `python -m onboardrr`. To use
the same directory with the installed command, set this in
`~/.config/onboardrr/config.toml`:

```toml
compose_templates_dir = "/absolute/path/to/onboardrr/provisioning/templates/compose"
```

`ONBOARDRR_COMPOSE_TEMPLATES_DIR` overrides that setting. Without an
override, a packaged installation uses its bundled templates.

### Install a platform stack

Choose **Install OpenBao Server**, **Install Authentik**, **Install Komodo Core**, or **Install Pangolin**
in the TUI, or preview with `onboardrr install-stack STACK DEVICE --public-key
~/.ssh/zero.pub`. Use `--apply` to prepare OpenBao and deploy the stack. The
reference comes from the local Compose template directory. The installer
saves `compose.STACK.yml` and reads its variables
from the private OpenBao cache. Add stack-specific variables to
`hosts/<device>/compose/<stack>` in split KV mode. The preview names missing
variables. Restore the Pangolin configuration before applying its stack.

The generated Authentik, Komodo, and Pangolin manifests sort services, service
fields, and environment variables alphabetically. The installer keeps
healthcheck commands inline and reuses the stack's default network. Traefik
shares Gerbil's network namespace.

The Authentik server and worker run without the host Docker socket. Use
the embedded outpost or deploy external outposts manually. Automatic
Docker outpost management requires a separate, restricted integration.

The Pangolin publications use `PANGOLIN_HTTP_PORT`, `PANGOLIN_HTTPS_PORT`,
`PANGOLIN_WIREGUARD_PORT`, and `PANGOLIN_EXTRA_UDP_PORT`. Set these in the
OpenBao Compose environment to override the ports from the Pangolin template.
The generated Compose expressions use the template's port values as defaults.

Onboardrr generates the same AutoKuma Docker label for platform stacks,
Periphery, OpenBao agents, and baseline services. The label supplies the host
name and its IPv4 address. The AutoKuma snippet uses the shared Docker API
port to build the TCP endpoint.


Authentik, Komodo Core, and Pangolin are available for every profile. OpenBao
Server is available for Raspberry Pi and Linux server profiles. NAS deployments
use the local Container Station Docker engine. The OpenBao agents remain
available on NAS.

Select **Install OpenBao Server** or run
`onboardrr install-stack openbao DEVICE --public-key ~/.ssh/zero.pub`.
The installer reads the `openbao.yml` template and
adds OpenBao Server and PostgreSQL to `compose.openbao.yml`, preserving any
agents already configured. The Compose project is named `secrets`.
Applying starts the server and database. An agent refresh preserves both
service definitions, including their configured image versions. When the
server is present, agent preparation connects through the Docker network.

Restore the server HCL and any referenced seal material under
`~/.config/docker/openbao/config/`. Put the bootstrap settings in
`~/.config/docker/openbao/bootstrap/openbao.env` and the corresponding
PostgreSQL credentials in `openbao-postgres.env` in the same directory.
Keep both environment files private (mode `0600`). The server reads these
files directly, so it can start before OpenBao is available. A fresh vault
must be initialized and, if sealed, unsealed before the agents can connect.
Select **OpenBao agent** to configure the Compose Agent once its AppRole
and controller access are available.

Komodo prepares its dedicated OpenBao Agent before starting Core and embeds
the rendered configuration and watcher mounts in `compose.komodo.yml`.
The template includes FerretDB and PostgreSQL DocumentDB on every profile.
New installations store FerretDB state in the local Docker volume
`${HOSTNAME}_ferretdb_state`. The image initializes the writable `/state`
directory. A nonempty local `~/.config/docker/komodo/db/ferretdb` keeps
its existing bind mount. Inspect any conflict before moving that directory.
Supply `POSTGRES_PASSWORD` through the host's OpenBao Compose environment.
Onboardrr checks for legacy MongoDB data and requires a migration before
replacing it. It selects matching FerretDB and DocumentDB releases on the
PostgreSQL 17 channel. Outbound Periphery installed separately uses the
version reported by its registered Komodo Core.
For hosts without an existing Core AppRole, enable `onboardrr-komodo` once,
install the [Core policy](../provisioning/openbao/onboardrr-komodo-core.hcl),
and add the [managed Core rules](../provisioning/openbao/onboardrr-komodo-managed.hcl)
and updated [Compose bootstrap rules](../provisioning/openbao/onboardrr-compose-managed.hcl)
to the controller policy. Each subsequent Core installation issues its host
identity automatically.

### Deploy replicated platform services

Critical services are opt-in. The wizard and `auto-install --select` use the
same presets. On the four enrolled hosts the matching preset runs
`platform-sync`. The inventory name and profile must agree. Onboardrr checks
the current Compose projects and their owners, including the original SQL
relays and ingress. It preserves the operating role of each standby.
PostgreSQL 18 activation checks the approved image before and after startup.
When Docker reports a digest, it must match the approved digest. When Docker
reports only a tag, the check compares the exact image name and tag.

| Preset | Enrolled host | Role |
| --- | --- | --- |
| `platform-primary` | Zero, Linux server | Authentik and Pangolin PostgreSQL 18 primaries, Komodo Core, OpenBao Raft, quorum and relays |
| `platform-replica` | Fly, Raspberry Pi | PostgreSQL 18 replicas, Raft snapshots, relays, handoff and parked applications |
| `platform-recovery` | Naruto, Raspberry Pi | Replica services, a parked Komodo standby and a quorum voter |
| `platform-quorum` | Goku, primary NAS | Local failover quorum voter |

Use **Maintenance → Check enrolled services and PostgreSQL 18** for a
remote preview. An automatic installation preview only lists the selection.

```sh
onboardrr platform-sync fly --public-key ~/.ssh/zero.pub
onboardrr platform-sync fly --public-key ~/.ssh/zero.pub --activate-pg18 fly
```

The second preview checks the resolved PostgreSQL configurations against
existing containers. Only after restoring the databases, verifying the
replication state and confirming exclusive write authority, add `--apply`
to start missing or stopped databases. This requires the pinned images
and data mounts, reviewed manifests and healthy prerequisites. An enrolled
host with all its recovery definitions in local Compose can run this check
while Komodo is offline. During a partial migration the controller still
checks each remaining Komodo snapshot. Compose cannot build, pull images, recreate
containers or start dependencies in this operation. Running services are
preserved. The controller never promotes a replica.

### Operate adopted recovery projects

Keep each project in its own `~/.docker/compose/compose.PROJECT.yml` file.
From that directory, `dcu PROJECT` uses the project's private
`~/.config/onboardrr/recovery-env/PROJECT.env` when present. Keep both
files owned by the operator with mode `0600` and a single hard link. The
environment file can contain a comment when there are no external inputs.
Provision those inputs separately when rebuilding a device. Zerobyte
includes the approved manifest in the critical archive and excludes the
private environment file.

Use `docker compose --env-file "$HOME/.config/onboardrr/recovery-env/PROJECT.env" -f compose.PROJECT.yml --profile '*' config --quiet`
to check all profiles without starting any containers. Leave parked
services stopped. The local Komodo standby requires an explicit
`--profile recovery` in addition to the failover procedure below.

Before removing an old Komodo definition, disconnect its server and
swarm assignments and verify that it references an unused Compose project
name. Deleting a connected stack can tear down the running project.
Check container IDs and health again after removing the definition.
An adopted container may retain its previous Compose labels until a
planned recreation. The WUD file updater checks the old host and project
path before using the matching local manifest. It refuses to resume a
stopped recovery service.

For offline recovery, follow the [isolated restore procedure](zerobyte-restore.md)
and pass the resulting directory to `platform-sync --restore-dir DIRECTORY`.
This stages only missing, approved local files. It cannot be combined with
database activation. Komodo-managed services keep their existing owner.
Review [changes to their recovery copies](zerobyte-coverage.md#refresh-komodo-recovery-copies)
before resuming.

For other inventory names, the presets expand to individual installation
roles. PostgreSQL 18 projects are [staged for a supervised cutover](#stage-postgresql-18-for-authentik-and-pangolin).
Use `install-stack --topology` to select an individual role. A manual install
or adoption cannot replace a different approved manifest.

| Platform | Role | What it prepares |
| --- | --- | --- |
| OpenBao | `openbao-raft` | One Raft voter, using its local TLS and seal material |
| OpenBao | `openbao-snapshot` | Encrypted snapshots using the local SSD and a scoped AppRole |
| Authentik | `authentik-ha` | One application and database member with a TLS etcd voter, Patroni, and the two Authentik processes |
| Authentik | `authentik-logical-primary` | Existing primary database, server, worker and encrypted snapshot service |
| Authentik | `authentik-logical-publisher` | TLS pass-through to the PostgreSQL publisher from two wired replica addresses |
| Authentik | `authentik-logical-replica` | Socket-only PostgreSQL subscriber on the local SSD |
| Authentik | `authentik-logical-standby` | Parked application server and worker on a logical subscriber |
| Authentik | `authentik-writer` | Quorum-controlled application SQL relay on the primary |
| Authentik | `authentik-quorum` | The third etcd voter and its local OpenBao Agent |
| Komodo | `komodo-standby` | A parked Core with FerretDB, PostgreSQL DocumentDB, and its private ingress |
| Komodo | `komodo-standby-oidc` | The parked standby with an issuer-only TLS relay for Authentik |
| Komodo | `komodo-recovery-publish` | Periodic publication of the encrypted recovery kit from the Core host |
| Komodo | `komodo-recovery-receive` | TLS receiver on a recovery host's LAN address and SSD |
| Pangolin | `pangolin-primary` | The logical publisher, primary SQL relay, and public ingress as three existing Compose projects |
| Pangolin | `pangolin-replica` | An initialized logical subscriber and its host-local SQL relay |
| Pangolin | `pangolin-standby` | A parked Pangolin, Gerbil, Traefik, and error-page stack |
| Pangolin | `platform-handoff` | Follow the first confirmed Pangolin transfer with Authentik on Fly and Komodo on Naruto |

The optional handoff role requires a pre-enrolled host helper. Set
`HANDOFF_ROOT` through the OpenBao Compose cache. Its private `controller`
directory supplies the Python controller, admission reader, authority
module and UID 1000 passwd entry. The separate `identity` directory holds
the node configuration, pinned SSH host key, restricted loopback key,
TLS files and service-specific quorum password. Onboardrr checks these
inputs before starting the read-only container. It does not grant quorum
permissions, mount the Docker socket or authorize a return to Zero.

The existing **Install Komodo Core** action generates the primary Core
and its FerretDB database. Select the kit publisher on that host and a
receiver on each recovery host. The current worker and transfer inputs
determine the recipient hosts. The publisher runs immediately on startup
and then every `KOMODO_RECOVERY_INTERVAL_SECONDS` seconds, defaulting to
86400. Disable the previous scheduled publisher before enabling this
service. For a receiver transfer, stop the old receiver before assigning
its LAN port to the local Compose project.

```bash
onboardrr install-stack authentik fly --topology authentik-ha --public-key ~/.ssh/zero.pub
onboardrr install-stack pangolin naruto --topology pangolin-replica --public-key ~/.ssh/zero.pub --apply
onboardrr install-stack pangolin naruto --topology pangolin-standby --public-key ~/.ssh/zero.pub --apply
onboardrr auto-install naruto --select platform-recovery --public-key ~/.ssh/zero.pub
```

The preview checks the rendered environment and reports missing inputs.
`--apply --stage-only` saves validated manifests without starting containers.
Standby roles always stage with the `recovery` profile and a disabled
restart policy. Activate a parked role only after fencing the previous
writer and following its recovery procedure. From the host's Compose
directory, `dcu --profile recovery komodo-standby` uses the recorded
local environment sources.

On a Pangolin standby with a native packet fence, set
`PANGOLIN_FENCE_RUNTIME_DIR` to `/run/onboardrr-pangolin` and use the
enrolled `PANGOLIN_APP_MAC` and `PANGOLIN_GERBIL_MAC` values. Gerbil and
Traefik wait for the same host marker before starting. Cache the pinned
images on the standbys before a failover and keep the private recovery
files and their checksum manifest on the local SSD.

Keep deployment variables in the OpenBao `hosts/<device>/compose/<role>`
record. Existing shared, host, platform, and project-specific records
are also loaded. Values in a project-specific cache take precedence over
role defaults. For Raft bootstrap with OpenBao unavailable, a private
`~/.config/docker/openbao/bootstrap/openbao-raft.env` supplies the same
values locally. Onboardrr checks bind mounts before activation and keeps
any rendered secrets out of the preview output.

Prepare the persistent state and runtime configuration before activation.

- **OpenBao Raft.** Set `OPENBAO_RAFT_ROOT`, `OPENBAO_RAFT_BIND_IP`,
  and `OPENBAO_RAFT_TLS_NAME`. The data directory defaults to `data`.
  After a wired rejoin, set `OPENBAO_RAFT_DATA_DIRECTORY=data-ethernet`
  in the local bootstrap file. Onboardrr blocks the former directory
  when the new Raft store exists. Restore the node's `config/raft.hcl`,
  seal key, and TLS files. The HCL declares the correct node ID and
  peer addresses. For a new cluster, stage all members first, initialize
  and unseal the first member, and join the other members using the Raft
  procedure. The existing member deployment waits for an unsealed node.
- **Authentik.** Set `AUTH_ORIGIN_ROOT`, `AUTH_ORIGIN_IP`,
  `AUTHENTIK_ETCD_MEMBERS`, `AUTHENTIK_ETCD_PEER_NAMES`, and the OpenBao
  ingress name and address in `OPENBAO_HOSTNAME` and
  `HOMELAB_INGRESS_IP`. Place the application and database role on two
  hosts and the quorum role on the third. For a new quorum, stage all
  three and start `authentik-etcd` and `authentik-openbao-agent` on
  each before waiting for a healthy application deployment. Restore the
  Patroni configuration and its TLS files. The application role requires
  a hardware `/dev/watchdog0` that supports disarming. A preview reports
  its hardware identity, state, ownership, permissions, and any pending
  handoff. On apply, Onboardrr reserves it for Patroni by disabling
  systemd's runtime use and installing the persistent udev rule for
  group 1000 with mode `0660`. It verifies the handoff before Compose
  starts Patroni. Use `--ask-become-pass` if the host requires a sudo
  password. Staging and the quorum-only role leave host watchdog settings
  alone. If a service holds the device and the host needs reconfiguration,
  prepare a standby first. Patroni checks that the rendered configuration
  requires the hardware device before starting. The
  application role uses the upstream PostgreSQL 16.16 and Patroni 4.1.5
  image. WAL archiving uses the existing scripts, inputs, and output
  directory with the upstream `age` executable at `AUTHENTIK_WAL_AGE`.
  Qualify the image against a restored database before adopting an existing
  PostgreSQL directory.
- **Authentik logical primary.** Prepare the existing PostgreSQL 16 database,
  restricted application role, `authentik-writer` project, private TLS trust
  and password files, and backup inputs first. Configure `AUTHENTIK_PRIMARY_DATABASE`,
  `AUTHENTIK_PRIMARY_ASSETS` and `AUTHENTIK_SNAPSHOT_IP` in the role's OpenBao
  record. Compare the rendered volumes and images with the existing project
  before adoption. Standalone installation is blocked on an enrolled primary.
- **Komodo.** For the OIDC standby, supply the public Core URL, issuer hostname,
  internal bridge gateway and subnet, and ingress VIP. Check the bridge using
  Docker network inspection. Keep the two OIDC inputs under the private
  bootstrap directory. Restore and verify a recovery generation before setting
  `KOMODO_STANDBY_GENERATION`. The standby also needs its private
  bootstrap files, restored keys, and local ingress configuration. The
  publisher and receivers reuse the reviewed recovery script and the
  OpenBao-rendered export and receiver settings. Supply the official local
  `age` and `mongodump` binaries as read-only inputs on the publisher.
- **Pangolin.** Set `PANGOLIN_WRITER_VOLUME` to the existing PostgreSQL
  data volume and `PANGOLIN_WRITER_BIND_IP` to the publisher's LAN address.
  Prepare its TLS and access rules and configure the Pangolin application to
  use `pangolin-sql:5432`. Set `PANGOLIN_REPLICA_ROOT` to the prepared
  replica on each standby host. Restore its database, TLS material, and
  subscription for that node before applying. The subscriber and publisher
  manifests require initialized data. Keep the application role closed on
  the replicas until an authorized takeover. The ingress standby expects
  the existing recovery files and remains disarmed during staging.

Transfer existing project ownership before applying a topology to production.
Release its Komodo registration while preserving the running services and
their data. The installer checks both stack names and custom Compose project
names on the target server. Local inspection also detects an existing
Compose project owned by a different manifest. Use `--adopt` only after
reviewing that project and releasing the previous manager. Adoption retains
a private manifest backup before replacing an existing local file. Onboardrr
does not remove orphan containers from a shared project. Review any remaining
legacy services separately before retiring them.

If Komodo is unavailable, the preview reports unknown ownership. Use
`--stage-only` to save files without starting the topology. For disaster
recovery, first confirm the previous manager cannot start a second copy, then
pass `--offline-recovery` on the individual `install-stack --topology` command.
Automatic installation never selects this option. It cannot bypass a known
registration, denied access, invalid metadata or local ownership checks.
Adoption always requires successful verification with Komodo.

For existing projects, `onboardrr compose-update` also uses the managed
environment file automatically. Secret changes refresh the rendered files.
Apply or recreate the affected services to load the new values.

For a host running Komodo Core, add `komodo_role_id` and `komodo_secret_id`
to its bootstrap record and use a separate AppRole. For a deployment using
dedicated records, store the Core template in `komodo_template` and grant the
AppRole access to the paths that template reads. Zero's template reads from
`hosts` and `services`, including `hosts/data/common/USER`. Deployments still
using the generated legacy template need read access to `komodo/data/variables`
and `hosts/data/common/USER`.

For dedicated Newt storage, set `komodo_newt_mount` to `services` in the
Komodo bootstrap record. Grant the Core Agent `list` on
`services/metadata/pangolin/newt` and `read` on `services/data/pangolin/newt/+`.
The generated template reads the dedicated pairs for the existing Komodo
aliases and excludes legacy Newt fields from the aggregate.

For an existing Core agent, set `komodo_auth_mount` to its AppRole mount and
keep the deployed Core template in `komodo_template`. Linux preparation
reuses an existing operator-owned `~/.docker/komodo-openbao/rendered` so the
active Core watcher can keep reading its configuration.

On a fresh host, preparation starts `openbao-agent-komodo` using
`~/.config/docker/openbao/komodo/compose.yaml` and writes the configuration
to `komodo/rendered/core.config.toml`. To adopt the generated override,
append `~/.config/docker/openbao/komodo/core.override.yaml` to the Komodo
Core Compose files, replacing any previous OpenBao-specific override.
The Core container must be able to read the operator-owned `0600` file and
use a restart policy such as `unless-stopped` so that the watcher can reload
Core when secrets change. Both agents use the pinned official OpenBao image.

Use `--skip-openbao-agent` for a Linux host that exclusively uses the
existing Komodo secret integration or does not need either agent.
This setup currently runs for the Linux profiles.

### Stage PostgreSQL 18 for Authentik and Pangolin

Select the Authentik roles `authentik-logical-primary-pg18`,
`authentik-logical-replica-pg18`, and `authentik-logical-standby-pg18`, or the
Pangolin roles `pangolin-primary-pg18` and `pangolin-replica-pg18`. They use
digest-pinned PostgreSQL 18.7 on Bookworm for Authentik and TimescaleDB
2.32.3 with PostgreSQL 18.7 for Pangolin. These staging instructions apply
to new projects. Use `platform-sync` for an enrolled installation.

The Authentik replica allows the local `postgres` operating system user
to open a physical replication connection over the Unix socket using peer
authentication. This lets a backup worker verify the cluster identity and
start a new backup chain after promotion. The rule grants no network access
or write authority. The backup worker must check the current quorum grant
and the local database identity before capturing data. A rebuilt cluster
with a different system identifier requires explicit enrollment.

```bash
onboardrr install-stack authentik fly --topology authentik-logical-replica-pg18 --public-key ~/.ssh/zero.pub
onboardrr install-stack pangolin naruto --topology pangolin-replica-pg18 --public-key ~/.ssh/zero.pub
```

Adding `--apply` saves the `-pg18` manifests in separate Compose projects.
Each service is parked under the `recovery` profile with restarts disabled.
The existing service names, network, and listener configuration remain part
of the manifests, so stop and fence the old installation before enabling a
PG18 project. Release the old containers' fixed names and listener bindings
during the supervised cutover while retaining their manifests and storage
for rollback. Onboardrr rejects `--adopt` for these roles.

On Zero, the PG18 projects keep the exact Docker names used by the local
PostgreSQL forwarding filter. These are `authentik-authentik-snapshot-1`,
`zero-pangolin-recovery-postgres-recovery-1`, and
`zero-pangolin-ha-pangolin-sql-1`. Docker refuses to create a candidate
container while its name is occupied, even when the previous container
is stopped. After the former writer is fenced and the old names and ports
have been released, verify the filter has refreshed to the new endpoints
before reopening ingress. Keep a single endpoint per SQL alias.

| Role | Required separate storage |
| --- | --- |
| Authentik primary | `AUTHENTIK_PRIMARY_PG18_ROOT/database/18/docker` for the restored cluster and `AUTHENTIK_PRIMARY_PG18_ROOT/snapshot-recovery` for encrypted snapshots |
| Authentik replica and parked application | `AUTHENTIK_LOGICAL_REPLICA_PG18_ROOT/database/18/docker` for the restored cluster, plus `credentials` and `socket` in the same root |
| Pangolin primary | `PANGOLIN_WRITER_PG18_VOLUME`, a precreated external volume containing the restored `pgdata` subdirectory |
| Pangolin replica | `PANGOLIN_REPLICA_PG18_ROOT/logical-postgres/pgdata`, with the replica's SQL certificate and key |

Keep `AUTHENTIK_PRIMARY_PG18_SNAPSHOT_DIR` unset while rehearsing. The
worker uses the separate `snapshot-recovery` directory by default. After
verifying an encrypted backup and restore, stop the old snapshot worker
and explicitly set `AUTHENTIK_PRIMARY_PG18_SNAPSHOT_DIR` to the existing
published directory. On Zero this is
`$HOME/.config/docker/authentik/snapshot/recovery`. Verify the first new
generation and its pull from Luffy through the existing restricted reader.

The PG18 Pangolin ingress on Zero uses the existing
`$HOME/.config/docker/pangolin/startup.cjs` script from a read-only mount.
Set `PANGOLIN_PG18_STARTUP_FILE` only to select another reviewed copy.
Bring up the enrolled PostgreSQL writer and SQL relay before starting
Pangolin. The wrapper checks the database-backed setup endpoint and exits
on timeout. The parked ingress keeps its disabled restart policy until the
cutover is complete.

Set the new variables in the corresponding role's OpenBao Compose record.
The runtime checks `PG_VERSION` for 18 before starting PostgreSQL. Restore
and verify the target data first. Use the existing relay and fencing inputs
with the approved PG18 endpoints and verify image availability on each
target host. The PG18 Authentik snapshot job uses the
native PostgreSQL 18 client from the same pinned image and installs `age`
and Python from Debian at startup. Verify repository access and a complete
encrypted backup and restore before switching Authentik to the new role.

Before enabling ingress or application writers, validate the restored data,
roles, schema, sequence positions, TLS, logical publications and subscribers,
and WAL progress. Record the prepared PG16 or PG17 rollback point while
the older writer is fenced. Writes accepted after promotion require a
separately verified return procedure that preserves those writes.

## Docker Hub authentication

During an apply, Linux and QNAP preparation sign the SSH operator in to
Docker Hub using `services/dockerhub/USERNAME` and
`services/dockerhub/TOKEN` in OpenBao. Both records use the field `value`.
Give the controller read access to these two paths using the
[controller policy](../provisioning/openbao/onboardrr-read.hcl).
Use a Docker Hub access token with pull permissions. If neither record
exists, preparation skips the login.

The token is sent to Docker through standard input, and Docker updates the
operator's credential store or private `~/.docker/config.json`. This runs
before agent or monitoring image pulls and also runs in Auto when system
preparation is selected.

## Prepare Linux on a test Raspberry Pi

Ansible Core 2.20 uses Python 3.12 or later on the controller. Put
`ansible-playbook` on the controller's PATH. Confirm the target's registered
SSH endpoint and trusted host key first.

Use `onboardrr prepare DEVICE` to preview local package, Docker, and operator
directory preparation. Add `--apply` to perform that work.

```sh
python3 -m pip install -r provisioning/requirements.txt
ansible-galaxy collection install -r provisioning/collections.yml
python3 -m onboardrr prepare lab-pi
```

The command defaults to Ansible check mode. Add `--apply` to apply the role,
`--ask-become-pass` if sudo needs a password, and `--allow-reboot` to allow a
required reboot. Use `--known-hosts` for a separate SSH trust file. Ansible
logs go to stderr and the CLI result to stdout. The controller sends SMB
credentials to the playbook in memory. The applied role keeps a root-only
file on the target for persistent CIFS mounts.

The standalone playbook can also use a pre-existing root-owned credentials
file, with its path set in `onboardrr_smb_credentials_file` and mode 0600 or
0400. The role uses Debian Trixie's Docker and Compose packages on a fresh
system, preserves existing Docker packages, and adds the sudo-capable
operator to the Docker group. A new login picks up group membership. The
role refuses to mount over local data or modify conflicting mounts, and
backs up `fstab` and `.bashrc` before edits. When moving from system-only
preparation to Goku mounts, it can remove the operator's empty per-device
Compose workspace directory if there are no other entries.

Raspberry Pi and Linux server preparation install a passwordless sudo rule
for the enrolled operator. Use `sudo -n systemctl reboot` to reboot or
`sudo -n shutdown -h now` to power off. The rule also allows plain
`reboot`, `poweroff`, `shutdown now`, and `systemctl poweroff` through
sudo with those exact arguments.

Both Linux profiles install BlueZ, enable `bluetooth.service`, clear software
blocks for Bluetooth, and power the detected adapters. A missing or
hardware-blocked adapter is reported without stopping Linux preparation.
The role leaves Raspberry Pi UART and firmware overlays intact.

## Prepare a Linux server

Register the device with `--profile server`. The CLI also accepts `serveur` at
registration and stores the canonical `server` value. This profile supports
Debian 13, Ubuntu 24.04, and Linux Mint 22.x on ARM64 or x86-64. It installs
OpenSSH, curl, Git, jq, rsync, and the CIFS and NFS clients. With no existing
Docker CLI, it installs Docker CE, Buildx, and the Compose plugin from Docker's
signed APT repository for Debian Trixie or Ubuntu Noble. Mint 22.x uses its
Noble base. An existing Docker installation retains its package source.

Use `prepare DEVICE` for local preparation. The host's Compose workspace
is local under `~/.docker/compose`, and Periphery uses local Docker storage.
Additional shares and kernel settings are opt-in and can be selected per host.

```sh
python3 -m onboardrr prepare lab-server \
  --dev-source //goku.local/dev \
  --downloads-source //goku.local/downloads \
  --inotify-instances 1024 \
  --swappiness 1
```

The extra mounts use the same OpenBao SMB credentials and conflict checks.
Their destinations are `~/dev` and `~/downloads`.
`--plex-source` is also available for `/mnt/goku_plex`. Requested kernel values
are stored in dedicated files under `/etc/sysctl.d` and applied immediately.

- **NVIDIA**. Add `--nvidia` on a server with an NVIDIA PCI graphics device.
  The playbook reuses a working driver and installs NVIDIA Container Toolkit
  if needed. When selecting a new driver, pass
  `--nvidia-driver-package PACKAGE` using a package available in the target
  distribution's repositories. The playbook preserves the default Docker
  runtime and restarts Docker only when loading a missing NVIDIA runtime.
  A newly installed driver can require a reboot. Use `--allow-reboot` to
  authorize an OS reboot when the system reports one is pending.
- **VNC**. Add `--vnc` for an XFCE desktop with on-demand TigerVNC. As the
  operator, run `tigervncpasswd`, then `~/.config/onboardrr-vnc`. The launcher
  binds to loopback and requires VNC authentication. Tunnel the port shown
  by the launcher over SSH, such as
  `ssh -L 5902:127.0.0.1:5902 operator@lab-server.local` for display `:2`.

Zero's existing container handles UPS monitoring. The server profile leaves
UPS workloads, Plex jobs, and disk layout to their own deployment workflows.

## Prepare a QNAP NAS

Register the NAS with `--profile nas`. Install or enable Container Station in
QNAP App Center. The profile uses the alternative Entware QPKG from the
[NAS Entware guide](https://wiki.kinou.xyz/doc/installation-entware-xCnjanMRaD).

With the account's key already authorized on the NAS and loaded in the SSH
agent, run the preflight and preview:

```sh
python3 -m onboardrr preflight lab-nas --use-key --public-key ~/.ssh/operator.pub --apply-key
python3 -m onboardrr prepare lab-nas --public-key ~/.ssh/operator.pub
```

The preflight records an already authorized key when run this way.
`bootstrap-key --prepare-nas` installs missing Entware and Python before
enrolling an operator key.
The native preflight and preparation work without target Python. Use
`--ask-become-pass` if installing Entware or querying Docker requires sudo.
The preview checks firmware, the local Container Station engine, Compose V2,
and Entware. With `--apply`, the profile installs missing Entware through
QTS, verifies that `/opt/bin/opkg` works, and installs Python through opkg
if needed. It prepares the account's `~/.docker/compose` workspace and
adds `opkg`, `cdcompose`, and `dcu` to its login shell. It reuses a working Entware
installation and stops for a conflicting package or occupied `/opt`.
The QPKG download uses HTTPS and a pinned SHA-256. The upstream QPKG
installer fetches its bootstrap files over HTTP.

In a new SSH login shell, `docker` and `docker compose` use the binaries
from Container Station and its local Docker socket. The launcher supports
the Compose plugin or Container Station's bundled standalone Compose V2.
`dcu` starts the current project in detached mode. It uses a private
per-project OpenBao environment when one is already rendered in
`~/.config/docker/openbao/compose/cache` and supports explicit `--env-file`
options. `compose-update` uses the same Container Station installation.

The guided and automatic NAS installation continue through OpenBao,
Komodo registration, local Periphery storage, Pangolin site creation,
the Docker proxy, monitoring agents, Newt, private Pangolin routes, and
final verification. Wi-Fi and Bluetooth are outside the NAS profile.
OpenBao runs as the `secrets` Compose project through Container Station.
Its rendered environment is available to `dcu` and the Compose update
action. When a NAS already runs the OpenBao Compose agent from the previous
`~/.config/docker/compose-openbao` directory, Onboardrr recognizes the
existing `secrets` deployment and migrates it to
`~/.config/docker/openbao/compose`. It verifies that the new agent has
rendered its private files and restores the previous deployment if the
migration fails. Use **OpenBao agent** or the following CLI command to set
it up independently.

```sh
onboardrr prepare lab-nas --public-key ~/.ssh/operator.pub \
  --component openbao-agent --apply --ensure-openbao-agent
```

Both NAS profiles use `~/.docker/compose` and a local Container Station
volume for Periphery. A primary NAS link from the Compose workspace to
its own local share is supported. Onboardrr checks the local volume, the
Komodo connection, and the Pangolin site during final verification.

### Choose the primary storage NAS

Choose **Maintenance → Select the primary storage NAS**, then select
a QNAP NAS from the inventory list. The preview resolves its endpoint to a LAN IPv4
address. Supply **NAS IPv4 address** when the storage address differs
or hostname resolution is ambiguous.

```sh
onboardrr set-storage-nas new-nas --ipv4 192.168.1.50
onboardrr set-storage-nas new-nas --ipv4 192.168.1.50 --apply
```

On apply, Onboardrr updates the `value` field of `services/storage/IP`,
which Komodo's OpenBao Agent renders as `STORAGE_IP`. Apply the updated
controller policy in `provisioning/openbao/onboardrr-read.hcl` to grant
access to this key. A generated Komodo Agent uses that same path in the
split layout and needs read access. The selected inventory host supplies
the SSH endpoint, username, and port. The Periphery NFS mount defaults to the stored IPv4.
In the split layout, put the replacement NAS credentials in
`hosts/<device>/smb` as `smb_username` and `smb_password`.

Prepare the replacement `/share/compose` and
`/share/docker/komodo/data` shares before switching. The selection changes
the defaults for upcoming operations. Migrating existing data and mounts
requires a separate operation. If the OpenBao update is interrupted
after publication starts, apply the same selection again to resume it.

## Wi-Fi after Ethernet bootstrap

The Wi-Fi step uses NetworkManager on Raspberry Pi OS and can run independently
of Goku, Komodo, and Pangolin. Connect the Pi over Ethernet using DHCP and make
sure SSH is enabled. Run `sudo raspi-config` to set the local WLAN country if
needed. Use a supported 2.4 GHz network with a Raspberry Pi 3 Model B. A 3B+ also
supports 5 GHz.

`onboardrr wifi DEVICE` runs a read-only check, including when the connection
already uses Wi-Fi. Apply from a wired SSH session with `--apply`. Onboardrr
enables the radio if it is disabled in software and restores that state if
activation fails. A hardware-blocked or missing radio needs attention on the
Pi. Use `--band 2G` or `--band 5G` to select the shared OpenBao
entry and lock the profile to that band. Without a band, OpenBao uses the
legacy per-device entry if present. Without OpenBao, the command prompts for
credentials in the terminal. Add `--interface` for an adapter named
something other than `wlan0`. The first profile supports visible WPA2 Personal
networks and DHCP. The passphrase stays out of the controller inventory and
command arguments. NetworkManager stores the resulting key in a root-only
profile on the Pi. Wi-Fi uses a higher route metric than the wired connection.

After the playbook reports an IPv4 address on Wi-Fi, verify a separate SSH
connection through that address with the known host key while keeping Ethernet
connected. The device's inventory endpoint and Ethernet settings stay as they
were. An active profile created outside Onboardrr is preserved. Switching
between managed bands retains the earlier profile and attempts to reconnect
it if the new activation fails.

When OpenBao is configured, a successful Wi-Fi activation records the Wi-Fi
IPv4 address in `hosts/<device>/IP`. Choose **Maintenance → Disable Wi-Fi**
or run `onboardrr wifi DEVICE --disable --apply` to switch back. Onboardrr
opens a trusted SSH session to the Ethernet IPv4 address before disabling
the radio, verifies the wired session afterward, and writes the Ethernet
IPv4 address to the same OpenBao entry. Omit `--apply` to verify the wired
endpoint in preview.

With Komodo configured, the switch first updates the IPv4 in the server's
Periphery URL, preserving its scheme, port, and other server settings.
Hostname-based URLs and outbound agents keep their existing settings.
The switch also refreshes deployed Komodo stacks
that reference the host-specific IP variable, such as `NARUTO_IP`.
References in YAML comments do not trigger deployment. Onboardrr
waits for Komodo to load the verified address. Stopped stacks remain stopped,
and a retry resumes incomplete deployments without replaying completed ones
for that address. For OpenBao-rendered Core secrets, `komodo_core_device`
selects the Core host from the inventory and defaults to `zero`. Its SSH
operator needs Docker inspection access and read access to the rendered Core
configuration. Docker Compose projects managed outside Komodo are separate.

To refresh the address without changing either network, choose **Maintenance
→ Sync host IP and stacks** or run `onboardrr wifi DEVICE --sync --apply`.
Onboardrr uses the active Wi-Fi IPv4 address when available and otherwise
verifies the wired IPv4 endpoint. Preview shows the selected address, any
Periphery URL change, and the dependent Komodo stacks. Apply writes the
address to OpenBao, updates the Periphery URL when needed, and resumes the
targeted redeployments. Hosts with a local Periphery volume skip NAS mount
repair during this action. For older NFS deployments, check that only
one `fstab` entry targets the Periphery directory. Duplicate entries stop
the repair even if only one points to the primary NAS.
Onboardrr retries Komodo reads during temporary HTTPS failures, including when
Core reloads. Each deployment request is submitted once per attempt.

## References

- [OpenBao HTTP authentication](https://openbao.org/api-docs/)
- [OpenBao KV v2](https://openbao.org/docs/secrets/kv/kv-v2/)
- [Komodo API and clients](https://komo.do/docs/ecosystem/api)
- [Pangolin integration API routes](https://docs.pangolin.net/manage/common-api-routes)
- [Debian Trixie Compose package](https://packages.debian.org/stable/docker-compose)
- [Ansible mount module](https://docs.ansible.com/projects/ansible/latest/collections/ansible/posix/mount_module.html)
- [Raspberry Pi OS networking configuration](https://www.raspberrypi.com/documentation/computers/configuration.html)
- [NetworkManager keyfile settings](https://networkmanager.dev/docs/api/latest/nm-settings-keyfile.html)
- [Docker Compose up](https://docs.docker.com/reference/cli/docker/compose/up/)
- [WUD REST API and version tracking](https://getwud.app/)


## Synchronize databases with Portabase

In **Maintenance**, choose **Sync databases with Portabase** for a host
with a running Portabase agent. Preview inspects database containers over
SSH. Apply updates the agent's JSON configuration under its bind-mounted
`/config` and restarts only the agent, and only when the file changes. The
agent registers the sources on its next report.

On Zero, the Portabase 1.36.3 dashboard uses `/data/private` for its
server keys. Keep the host directory `~/.config/docker/portabase/private`
mounted there across container replacements. Check the effective
`PRIVATE_PATH`, permissions and key continuity before deploying a new
version. A newly generated key can leave the HTTP health check green
while the server rejects every signed agent request. Keep the edge key
and master key out of logs and compare them only in memory on the host.

After replacement, verify that the agent and active sources have reported
since startup. Check actual successful jobs for each scheduled source.
Before requesting a missed backup, check the destination, retention policy,
existing jobs and restores. Preserve the initial check separately from
the catch-up report.

```sh
onboardrr portabase-sync zero --public-key ~/.ssh/zero.pub
onboardrr portabase-sync zero --public-key ~/.ssh/zero.pub --apply
```

Discovery recognizes PostgreSQL, MySQL, MariaDB, MongoDB, Redis, Valkey,
Microsoft SQL Server, and Firebird on Docker networks shared with the
Portabase agent. It uses database settings already present in the container's
deployment environment. Use `onboardrr.portabase.database` and
`onboardrr.portabase.port` for nonstandard settings or
`onboardrr.portabase.skip: "true"` to exclude the container. Onboardrr
preserves manual entries, dashboard-managed sources already recorded by
Onboardrr, and stopped database containers. It tracks its own source IDs
in a separate private file next to the agent configuration. If an entry
with a managed ID now points to a different host, engine, or database,
sync stops for review before changing the file or scheduling cleanup.
Renaming a container within the same Compose project and service preserves
its ID. After a failed restart, Onboardrr checks both files for concurrent
edits before restoring the previous configuration and inventory.

When an Onboardrr-managed Docker service disappears, Apply removes its
source from the agent file. The dashboard retains its historical record.
**Delete backups for removed sources** is off by default. Select it or pass
`--purge-backups` to delete archives via the Portabase API for retired managed
sources. Cleanup requires every backup for that source to have a terminal
status (`success` or `failed`). A queued or running job, a missing status, or
an unknown status preserves all archives for the source.

For project assignment and optional backup cleanup, enable the Portabase API.
Store the trusted dashboard origin in `url` alongside `api_token` in the
OpenBao record `services/portabase/onboardrr`. If this record already contains
the token, add `url` before the next sync. You can also set `portabase_url`
in `~/.config/onboardrr/config.toml` or `ONBOARDRR_PORTABASE_URL` in the
controller environment. For a token outside OpenBao, use the private file
specified by `portabase_api_token_file` or the `PORTABASE_API_KEY` environment
variable. A trusted origin is required whenever the controller uses an API key.

Use an HTTPS origin such as `https://portabase.example.com` without credentials,
an API path, a query, or a fragment. Before any Portabase API request, including
preview, Onboardrr compares the host and port with the agent's Edge Key.
An omitted port means 443. A mismatch stops the sync before the controller
sends the key. If the check fails, verify the expected dashboard independently
and correct the controller setting or the agent's Edge Key.

Onboardrr keeps existing assignments. For unassigned local Docker sources it
matches the Compose project name first, then uses the existing project of the
same application or matches the `docker.stack` label. Ambiguous and unmatched
sources are reported and left unassigned. Set `portabase_project_id` or pass
`--project UUID` to apply a single project to unassigned Onboardrr-managed
sources. Re-run the action if the agent has yet to report a source to the
dashboard.

To create missing projects automatically, set `portabase_policy_project` in
`~/.config/onboardrr/config.toml` to the unique name of an active reference
project, such as `medias`. When a valid Compose project has neither a matching
Portabase project nor an existing assignment for the same application,
Onboardrr creates it in the reference project's organization. The agent must
already belong to that organization. Onboardrr copies and verifies the
backup schedule, retention, storage, and notification policies before linking
the first database. Any channels selected on the reference project must be
available to the organization. Existing project policies are preserved.

See [Portabase agent configuration](https://portabase.io/docs/agent/configuration)
and the [Portabase REST API](https://portabase.io/docs/dashboard/api/introduction).

## Zerobyte critical files

Successful topology installations refresh the host's Zerobyte registration
when configured. Staging a separate PG18 project skips registration.
Use **Maintenance → Restore critical files in isolation** to
[verify a recovery archive](zerobyte-restore.md). Inspect warnings and the
[recovery checklist for replicated projects](zerobyte-coverage.md) for
items that need their own backup or recovery process.

After applying the local baseline, Onboardrr looks for the `services/zerobyte/onboardrr`
OpenBao record and registers critical local files in Zerobyte. Inspect the result under
`zerobyte` in the deployment output. The baseline can finish when backup registration
requires attention. Use **Maintenance → Sync critical files with Zerobyte** or run
`onboardrr zerobyte-sync DEVICE --public-key ~/.ssh/zero.pub` to preview and add
`--apply` to register an existing host.

Set `url` to the HTTPS origin and store the API credential in `api_key`. The controller
needs read access to this record. Choose a repository by name or ID in `repository`
when more than one S3 repository exists. For the host running Zerobyte, set
`local_host` to its inventory name and `local_mount` to the path where the operator's
`~/.config/docker` is mounted inside Zerobyte. For another host, Onboardrr can reuse
a matching whole-directory SFTP schedule. Otherwise the controller connects to
`local_host` using the selected operator key and provisions an archive pull there.
Each pull uses a dedicated Ed25519 key stored on the Zerobyte host, SSH host-key
pinning, and a forced command that reads only the archive. The collector refreshes
the local copy every 15 minutes and preserves the last valid archive if the device
is unavailable. The device must have a reachable LAN IPv4 address.

To use a separate SFTP source instead, add the inventory name to the `sftp_hosts`
object with the restricted SFTP `username`, `privateKey`, and verified
`knownHosts`. Optional `host`, `port`, and `path` fields override the inventory
IPv4, port 22, and the operator's export path. Use an account that can read only
this source.

The private `~/.config/docker/zerobyte-sources/DEVICE/critical.tar` archive contains
local Periphery data, mounted Periphery and Komodo keys, and the installed OpenBao
server configuration when present. The isolated exporter reads only the selected
mounts and replaces the archive hourly. When no compatible schedule exists,
Onboardrr creates `critical-DEVICE`. It runs daily at 03:45 in Zerobyte's scheduler
time zone unless `cron` is set, retaining 14 daily, four weekly, and six monthly
snapshots.

### Upgrade and verify existing collectors

Onboardrr checks whether an existing schedule covers `critical.tar`
before reactivating it. Remove conflicting exclusions in Zerobyte before
retrying. If a new schedule receives a partial creation response,
Onboardrr reads back the schedule to verify it without creating a duplicate.

Run the following commands for each registered device, replacing `DEVICE` and
the public key path. Preview reports an older archive without a timestamp as
`unverified`. Apply updates the exporter and any managed SSH collector, generates
a timestamped archive, and reuses the compatible schedule. A repository or
volume reporting an error blocks registration and reactivation. Resolve that
error in Zerobyte and repeat the sync.

```sh
onboardrr zerobyte-sync DEVICE --public-key ~/.ssh/zero.pub
onboardrr zerobyte-sync DEVICE --public-key ~/.ssh/zero.pub --apply
```

The exporter writes its generation time to `.onboardrr/exported-at` inside
`critical.tar`. Keep both hosts' clocks synchronized. The SSH collector keeps
the last good copy if a transfer fails, the timestamp is missing or invalid,
or the export is more than two hours old or five minutes ahead of the collector.

| Result field | What to check |
| --- | --- |
| `source_archive_status` | Expect `fresh` after applying. Preview can also report `missing`, `unverified`, `stale`, or `future`. |
| `source_exported_at` | Unix time in seconds when the source generated the archive. |
| `collected_at` | Unix time in seconds of the most recent managed SSH copy. A recent transfer can contain an older export. |
| `schedule_last_backup_status` | Last result reported by Zerobyte for an existing schedule. A shared schedule covers multiple sources. |
| `snapshot_archive` | Maintenance checks the latest snapshot for this schedule and the exact nonempty `critical.tar` path. `listed` confirms the file listing. The snapshot time is in Unix seconds. |
| `snapshot_restore` | Maintenance reports the last completed restore on the first page of history matching that repository and snapshot. `not-in-recent-history` leaves earlier attempts unknown. A restore may cover only part of a snapshot. |
| `warnings` | Review previous backup failures and archive issues even when the baseline succeeds. |

These maintenance checks are read-only and never start a restore. Restricted
metadata access leaves the check unverified and does not change the schedule.

`scheduled` confirms registration. To verify recovery, locate a successful
snapshot containing this device's `critical.tar`, restore it to a private staging
directory, and inspect its contents and timestamp. Preserve original ownership
and permissions when restoring each directory. Portabase handles database
backups separately.

### Disconnect a device

In **Auto → Uninstall**, **Disconnect from Zerobyte** removes the device's
Onboardrr collectors and revokes the archive-only SSH key. The last local copies
move to `~/.config/onboardrr/zerobyte-retired/DEVICE/`, and any dedicated schedule
is disabled so its history remains accessible. Selecting **Delete Zerobyte archives**
also removes staged and retained copies on the device and its backup host, plus
snapshots verified to belong exclusively to its dedicated schedule.
Additional tags on a snapshot block the purge. Review its ownership
in Zerobyte. Copies in whole-directory snapshots such as `docker-zero` expire under the
shared schedule's retention policy. The other files in those snapshots remain
available.

Use `onboardrr zerobyte-retire DEVICE --public-key ~/.ssh/zero.pub` to preview a
single retirement. Add `--purge-archives` to preview archive removal, then include
`--apply` to execute the selected operation.
