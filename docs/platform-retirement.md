# Retire a critical project

Select individual critical services or topology roles in **Auto → Uninstall**.
They are opt-in. The CLI accepts the same component keys as installation.
Repeat `--select` to check a group together. For example, a host with a
parked Komodo standby and an isolated recovery receiver can use this preview.

```sh
onboardrr retire-platform lab --public-key ~/.ssh/zero.pub \
  --select komodo-standby --select komodo-recovery-receive
```

Review the project names, local manifests and stopped container count.
Repeat the command with `--apply` to retire the selected projects only.
The command checks the entire group before removing anything. Each
multi-project role includes all its projects. Select only one variant when
two roles share a Compose project.

## Before removal

- Verify an independent backup and arrange isolation. For a quorum voter,
  first follow the service's membership procedure and verify the remaining
  quorum. Retire active writers or transfer their authority under supervision.
  Onboardrr will not stop running critical containers, trigger a failover,
  remove voters from a cluster or change traffic routing.
- Keep Komodo reachable so the controller can check for other owners.
  Release conflicting registrations and retire dependent roles first or in
  the same selection. Review cross-host dependencies separately.
- Disconnect Zerobyte before retiring files still mounted by an exporter.
  Keep the recovery archives. Complete pending Compose updates first.
- A topology needs the local host and role markers and the exact generated
  manifest or the matching [device-specific digest](zerobyte-coverage.md#approve-a-local-manifest-for-recovery).
  An external recovery review never grants ownership. A standalone server
  needs the private installation receipt in
  `~/.config/onboardrr/platform/STACK.owner`. Only newly created standalone
  projects receive a receipt. Reusing an existing manifest does not authorize
  removal. Older installations, changed manifests (including image updates)
  and shared projects without proof of ownership require individual review.

## What changes

The worker checks the local Docker socket and the Compose project, service,
working directory and manifest labels. If another project references a
selected manifest or environment file, retirement stops even when the
other project uses a different name or a symbolic link.
The worker removes only verified, exited
containers by full ID. The container's writable layer disappears. Docker
volumes, bind-mounted data, networks, images, OpenBao records, agent caches,
bootstrap files, shared assets and keys stay in place.

The worker moves the project's manifest and managed metadata into private
`.retired-platform-*` directories beside the original files. The report
lists the archive directories. The project disappears from Compose file
discovery. Controller reviews and existing backup archives are retained.
Before resuming backups on the host, review any retired project entries
in the device's recovery file and verify the resulting Zerobyte preview.

A second run reports `absent` if no managed files or containers
remain. If a container changes state during removal, check the project
before retrying. Docker may already have removed some exited containers.
The operation never forces a live container to stop.
