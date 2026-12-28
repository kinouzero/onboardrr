# Restore critical host files in isolation

`zerobyte-restore` stages files on the **controller**. It needs an inventory
record and a trusted copy of the Onboardrr templates and any
[device-specific approvals](zerobyte-coverage.md#approve-a-local-manifest-for-recovery).
It can run while the original host is offline. It never writes to the
source host, changes schedules, starts containers or promotes a replica.

## Select a recovery point

With [Zerobyte configured](integrations.md#zerobyte-critical-files), preview
the latest snapshot of the device's dedicated or shared schedule. Check
`snapshot`, `snapshot_created_at` (Unix seconds), `bytes` and the destination
parent. Pin the returned ID on the second command to keep that recovery
point if a new backup arrives.

```sh
onboardrr zerobyte-restore fly
onboardrr zerobyte-restore fly --snapshot 1234abcd --apply
```

For another point, use a short snapshot ID from the same Zerobyte schedule.
If several snapshots share the latest timestamp, choose one explicitly
with `--snapshot ID`.
Snapshots must be linked to that job and volume. The selected snapshot
must list the device's exact `critical.tar`. A missing archive stops the
operation. The controller does not silently select an older backup.

If OpenBao or Zerobyte is unavailable, use the
[offline recovery kit](../infrastructure/onboard/README.md). Work on an isolated, writable
copy of a consistent RustFS data set. Keep the original read-only and the
repository credentials offline. Import the Restic repository into the
recovery instance, then fetch the host's exact `critical.tar` as a regular
file. In a shared Zero backup, the path is
`/docker-zero/zerobyte-sources/DEVICE/critical.tar`. Confirm the snapshot,
device and provenance independently. Keep the file owner-only with mode
`0600` and no links. The offline option makes no OpenBao or Zerobyte requests.

```sh
onboardrr zerobyte-restore fly --archive "$HOME/recovery/fly/critical.tar"
onboardrr zerobyte-restore fly --archive "$HOME/recovery/fly/critical.tar" --apply
```

## Inspect staged data

Preview checks metadata only. With `--apply`, Onboardrr reads an uncompressed
archive up to 512 MiB and creates a new unique directory under
`$XDG_STATE_HOME/onboardrr/restores` (default
`~/.local/state/onboardrr/restores`). To choose a different private parent,
add `--destination "$HOME/recovery/staged"`. Use a real path with no symlinks.
Existing parents must be owned by the operator with mode `0700`. Use a
private filesystem with room for both the archive and its contents.

The JSON result reports the new `destination`, the archive's computed
`archive_sha256`, its `source_exported_at` timestamp and the following paths
relative to that directory.

| Path | Purpose |
| --- | --- |
| `.onboardrr/exported-at` | Time the original device created the export, independent of the snapshot time. |
| `.onboardrr/platform/roles.json` | Role index, when the export includes replicated projects. |
| `.onboardrr/platform/compose.PROJECT.yml` and `.cfg` files | Unrendered manifests and assets. `role_files` lists the verified paths per role, including shared assets. |
| `periphery-data/`, `periphery-keys/`, `komodo-keys/`, `openbao-config/` | Standard roots present in this backup. Treat their contents as secrets. |

Only regular files and directories are recreated, with private modes.
The verifier rejects unsafe members, duplicate files, incomplete roles,
conflicting project ownership and SHA-256 differences from the local catalog.
Failed staging is removed. If a reviewed template has changed, compare
against a trusted controller checkout and matching approvals from that
recovery point. Never generate approvals from the untrusted archive itself.

Check the result's `warnings` and inventory before proceeding. A standard-only
archive lacks verified platform projects. A role index records the roles
actually exported and cannot prove that every required service was backed
up. The computed archive digest supports comparison with an independent
record. The export format provides no separate signature over the standard
data. Keep the recovered files isolated until their provenance and device
identity have been established. Reapply service-specific ownership and
permissions on approved recovery targets.

## Stage verified definitions on a replacement

For an enrolled platform host, use the exact controller-side `destination`
from a successful restore as `--restore-dir`. Check the replacement's SSH
identity and confirm it is isolated from live services first. For example,
given a complete Fly archive, replace the sample suffix below with the
one in your result.

```sh
restored="$HOME/.local/state/onboardrr/restores/fly-abc12345"
onboardrr platform-sync fly --public-key ~/.ssh/zero.pub --restore-dir "$restored"
onboardrr platform-sync fly --public-key ~/.ssh/zero.pub --restore-dir "$restored" --apply
```

Review the preview before applying. This step checks the selected
definitions against the local approvals and stages missing local files.
It does not copy credentials, import database data, change the owner of
a Komodo project or enable a writer. Keep externally managed definitions
in their original management system.

## Rebuild the services separately

Choose matching recovery points for the databases, application directories
and secrets. Keep the old writer fenced during an authorized cutover.
Use a disconnected recovery environment for every rehearsal. Check
`verify_separately` and `recovery_requirements` in the report.

1. For **OpenBao Raft**, verify the encrypted snapshot generation on a Pi SSD,
   decrypt it with the offline identity and use the matching node configuration,
   TLS and seal material. For the standalone PostgreSQL backend, recover its
   matching database instead. Verify access before rebuilding agent credentials.
2. For **Authentik**, recover the matching encrypted PostgreSQL custom dump,
   media and custom templates. Restore into an empty isolated cluster matching
   the writer's major version, including PostgreSQL 18 for migrated hosts.
   Check the restricted login, publisher, relay and TLS before enrolling
   subscribers. Recreate subscriptions only after verifying the authority
   and writer state.
3. For **Pangolin PostgreSQL 18**, retrieve the separate encrypted writer
   export `pangolin/postgres-export/pangolin-pg18.tar.age` from the appropriate
   Zero snapshot. Verify the age stream and the checksums of `roles.sql` and
   `pangolin.dump`. Restore roles and the dump into an empty isolated
   TimescaleDB cluster matching the writer. Check grants, sequences and
   publications, then recover Gerbil settings and Traefik certificates.
   Before re-enrolling replicas, verify the PostgreSQL 18 profile and
   confirm that the failover controller recognizes a single active writer.
   Keep the previous writer fenced until the handoff is complete.
4. For **Komodo**, verify the recovery generation's SHA-256 and encrypted
   artifacts from the Pi SSDs. Recover Core configuration and keys. Import
   the decrypted BSON archive into isolated FerretDB with its PostgreSQL
   DocumentDB backend. Compare the server and stack inventories before
   any takeover.
5. For **Portabase** and remaining applications, recover the original catalog
   and encryption keys as needed. Restore the selected database dumps into
   empty recovery targets. Validate application data, quorum identities,
   unique ownership and safe network routes before enabling services.

The [deployment guide](integrations.md#deploy-replicated-platform-services)
describes the role prerequisites. Review the staged project files against
the intended deployment and regenerate environment references from trusted
configuration. Never run Compose directly in the recovery directory.
