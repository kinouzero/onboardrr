# Recovering replicated platform projects

Installing a role triggers [Zerobyte registration](integrations.md#zerobyte-critical-files)
when configured. Staging a separate PG18 project skips registration to
preserve the current backup during migration. After upgrading Onboardrr
or editing the host's Compose files,
preview each device before refreshing the exporter.

```sh
onboardrr zerobyte-sync DEVICE --public-key ~/.ssh/zero.pub
onboardrr zerobyte-sync DEVICE --public-key ~/.ssh/zero.pub --apply
```

The controller builds a list of supported projects and file checksums from the
bundled topology templates for the device profile. On the host, Onboardrr reads
the role marker in `~/.config/onboardrr/platform/PROJECT.env` for managed
projects. This includes parked recovery roles that have never run. A
multi-project role such as `pangolin-primary` needs all its projects.

## Approve a local manifest for recovery

Use a review when a known project intentionally differs from the bundled
template. Approval applies to recovery on one inventory device. It leaves
deployment templates and running services unchanged.

1. On the controller, run `onboardrr list` against the inventory used for
   sync. Find the device's lowercase `name` and copy its `id` to `device_id`.
   Registering a replacement under the same name requires a new review if
   its ID changes.
2. Inspect the exact unrendered Compose file on the device, or the raw
   inline stack in Komodo for a `snapshot` source. Check the
   images, mounts and service definitions against the intended deployment.
   Keep credentials and rendered values out of the file. The exporter
   copies its contents verbatim. Use an operator-owned, nonempty regular
   file of at most 256 KiB with mode `0600`, no symlinks and no extra
   hard links.
3. Calculate the SHA-256 digest of those exact bytes. For
   example, run `sha256sum ~/.docker/compose/compose.openbao-raft.yml`.
   Record the 64 lowercase hexadecimal digits. Even a newline change
   requires another review.
4. On the controller, save the review as
   `~/.config/onboardrr/recovery/DEVICE.toml`. An absolute `XDG_CONFIG_HOME`
   replaces `~/.config`. Use a real `recovery` directory and a regular file
   owned by the controller user with mode `0600`, no other hard links and a
   maximum size of 64 KiB. Symbolic links for the directory or file are
   rejected.

For example, `lab.toml` for a Linux host named `lab` can cover a managed
OpenBao project and a separately managed Authentik project. Replace the
sample ID, digests and service names with the values you verified.

```toml
device_id = "00000000-0000-4000-8000-000000000001"

[projects.openbao-raft]
role = "openbao-raft"
sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

[projects.authentik]
role = "reviewed-external"
sha256 = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
source = "snapshot"
services = ["authentik-postgres", "authentik-server", "authentik-worker"]
```

Project names follow the device profile's catalog. Two local projects
also support explicit `reviewed-external` entries with `source = "compose"`.
The NAS project `authentik-archive` requires the services
`authentik-snapshot-replica` and `authentik-wal-collector`. The Raspberry
Pi project `recovery-probe` requires the single service `recovery-probe`.
For managed projects, supply only `role` and `sha256`. The project must
belong to that role, and its settings file must contain the matching
`ONBOARDRR_TOPOLOGY="ROLE"` marker. The remaining projects and bundled
assets for that role still undergo their usual checks.

Use `reviewed-external` only when the project has no
`~/.config/onboardrr/platform/PROJECT.env` entry. Choose the manifest
source on the device using the optional `source` field.

| Source | File on the device | When to use it |
| --- | --- | --- |
| `compose` (default) | `~/.docker/compose/compose.PROJECT.yml` | The external project keeps its manifest in the local Compose workspace. |
| `snapshot` | `~/.config/onboardrr/platform/recovery/SHA256/compose.PROJECT.yml` | Onboardrr checks the raw Komodo stack on sync. The Compose workspace must have no entry for this project, including a dangling symlink. |

For external projects, list the actual Compose service names in `services`
to guide prerequisite checks. If omitted, Onboardrr uses the union of
services from known variants of the project. An explicit list accepts
1–128 names, each matching `[A-Za-z0-9._-]{1,128}`.

### Refresh Komodo recovery copies

For adopted local projects, use `source = "compose"` and the digest of
the exact local file. Remove the old snapshot reference from the review.
The controller can verify the local set without a running Komodo Core.
Keep the previous copy until the refreshed archive contains every
expected manifest. Store private recovery environment files separately.
The following steps apply to definitions still hosted in Komodo.

Each Zerobyte sync, including registration during installation, checks every
`source = "snapshot"` project on that device against Komodo. Configure read
access to `ListServers` and `ListFullStacks`. Exactly one non-template server
must match the device name. On that server, the Compose project name must
match exactly. The stack name is used only when its project name is empty.
The source must be inline. Only the raw Compose definition can become a
recovery copy. Komodo environment settings and rendered files are excluded.
Specify `services` when the service names differ from the catalog defaults.

Onboardrr checks for common literal credentials, duplicate keys, YAML
aliases, and service name changes. Always inspect the original file yourself,
including comments and command arguments, before approving its digest.
If a definition changes, sync reports `source-required` with the project
and `source_sha256` under `komodo_snapshots`. The current approval, archive
and exporter stay in place. Compare the raw stack to the expected version.
After review, use one argument per changed snapshot in the CLI or in the
terminal's **Options** field. Replace `SHA256` with the reviewed digest.

```sh
onboardrr zerobyte-sync lab --public-key ~/.ssh/zero.pub --approve-snapshot authentik=SHA256
onboardrr zerobyte-sync lab --public-key ~/.ssh/zero.pub --approve-snapshot authentik=SHA256 --apply
```

Preview never writes a file. Apply creates missing approved copies in
private, digest-specific directories and retains previous generations.
An existing reviewed `recovery/compose.PROJECT.yml` remains usable when its
digest matches. After a successful export and schedule check, the controller
atomically updates only the explicitly approved digests. If the source or
review file changes during this operation, repeat the preview and review.
The hourly exporter checks the local copy. It does not poll Komodo independently.
Back up databases, application data, settings, credentials and TLS material
separately. Test those restores alongside the reviewed manifest.

Run the sync preview again, check the selected files and warnings, then apply
the sync. If the file drifts, inspect the change before approving a new digest.
The hourly exporter retains the previous archive when a digest check fails.

## Primary NAS paths

On the [primary storage NAS](integrations.md#choose-the-primary-storage-nas),
`~/.docker/compose` may be a QTS link to the same directory as the resolved
`/share/compose`. The exporter mounts individual manifests read-only by
canonical path. The `.docker` parent must be a real directory, and each
manifest must be a regular file. Secondary NAS devices use ordinary local
directories. Finish any pending primary storage switch before syncing a NAS.

For `failover-etcd` on the primary NAS, the `/tls` bind may use
`/share/homes/USER/.config/onboardrr/platform/failover-quorum/tls` when
`/share/homes` resolves to the parent of the operator's canonical home.
The check requires nonempty regular `server.crt` and `server.key` files
without additional symlinks. It checks presence only. Keep an independent
backup of the quorum identity and TLS material.

## What goes into the archive

Alongside the existing baseline files, `critical.tar` can contain a
`.onboardrr/platform/` directory. Its `roles.json` maps each role to the
unrendered `compose.PROJECT.yml` files and bundled `.cfg` files it uses.
The hourly exporter mounts each file read-only and verifies a temporary
copy against its expected SHA-256 digest before archiving it.

The platform export excludes environment files, private identity directories,
seal material, rendered secrets, database storage, and recovery workers' outputs.
Keep the archive private. Existing baseline exports can contain Periphery and
Komodo keys.

## Reading the result

Inspect `recovery_coverage` for every expected role on the device.

| Field | Meaning |
| --- | --- |
| `files` | Files that match the controller's definitions during this check. |
| `missing` | Expected files that are absent, unsafe, modified, or assigned to another role. |
| `reviewed_snapshots` | External projects configured to use a reviewed Komodo copy. |
| `pending_snapshots` | Approved copies to create on apply. Preview lists their intended filenames under `files`. |
| `local_inputs_present` | Selected prerequisites checked through Compose service labels and bind mounts. `true` means the checked files or directories are present and nonempty. `false` means at least one check failed. `null` means no matching container was observed, which is normal for parked roles. An empty map means no additional checks for the role. |
| `verify_separately` | Recovery dependencies outside this archive. Verify their independent backups and availability. |

Unverified role ownership or a missing managed file returns `source-required`.
Compare the host files with the
intended version of the templates and the host's deployment history. Review
image updates and any local edits before reconciling the project and repeating
the sync. The exporter keeps its previous selection until a successful sync.
A failed check of an external prerequisite adds a warning while allowing the
verified definitions to be archived.

Before replacing an export, Onboardrr checks the existing archive again
after stopping the exporter. If the archive gained a source or role that
the new export would omit, the refresh stops. Check the original archive
and restore the missing inputs before retrying. If archive generation
fails, Onboardrr restarts the previous exporter only if it was running.

### Upgrading an existing standard archive

When preview reports `coverage_scope` as `standard-only`, apply can refresh
the existing standard files while the role definitions await review. The
exporter must be running with a recognized script, management label and
matching read-only sources. The private archive must contain exactly those
standard roots. For SSH pulls, the hub copy and its managed archive mount
must also match. An unknown archive, loss of a previous role, or a conflicting
mount prevents this upgrade.

This mode requires an existing enabled schedule covering the archive. It
leaves the schedule unchanged. After applying, `standard_export` reports
`refreshed` or `current`. The command retains `source-required` and a failing
exit status. Roles marked `selected_for_export: false` remain excluded,
even if some of their files matched. Resolve the warnings and rerun sync
to include the complete role definitions.

## Restore checks

Restore a recent snapshot to private staging, inspect its generation time and
compare `roles.json` and the files with the intended device roles. Recreate
project settings and environment references through the [topology deployment
procedure](integrations.md#deploy-replicated-platform-services).

- For OpenBao, verify an encrypted Raft snapshot, the offline decryption key,
  node configuration, TLS, and independent access to seal material.
- For Authentik and Pangolin, verify the database backup, application assets,
  credentials, and role-specific replication and ingress configuration.
- For Komodo, verify receipt and decryption of a recovery generation before
  preparing a standby.
- For quorum and handoff roles, verify the recovery procedure for membership,
  node identities, admission configuration, and trust material.

File presence and schedule enrollment cannot establish snapshot integrity,
freshness, decryption, or application recovery. Test those separately in
isolation. Keep parked workloads fenced during recovery.
