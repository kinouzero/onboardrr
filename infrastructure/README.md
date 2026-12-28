# Infrastructure files

The [offline recovery kit](onboard/README.md) can start on a separate
Docker host without a running vault, Komodo Core or Onboardrr controller.
Copy the four files in `onboard/`, including the hidden `.env.example`.
The kit ships in the source checkout. The Python package and standalone
installers contain the controller and its provisioning templates.

| Purpose | Location |
| --- | --- |
| Reusable installation templates | [Compose templates](../provisioning/templates/compose/) |
| Offline access to backup tools | [Recovery Compose file](onboard/compose.yaml) and [local TCP proxy](onboard/haproxy.cfg) |
| Encrypted OpenBao Raft backups | [Snapshot worker](openbao-snapshot/snapshot.py) and [AppRole policy](openbao-snapshot/policy.hcl) |
| Active Compose projects | `~/.docker/compose/` on each host |
| Site-specific material | Separate private repository for network policies, host scripts and recovery procedures |

Keep the real environment file, encrypted archives, vault recovery material
and transfer credentials outside both repositories. For a recovery drill,
use a writable copy of the object store and a separate empty restore path.
Verify the restored data before starting dependent services. The
[Zerobyte restore guide](../docs/zerobyte-restore.md) explains how to
inspect an exported archive in isolation.

## OpenBao snapshot worker

The [snapshot service](../provisioning/templates/compose/openbao-snapshot.yml)
bind-mounts the Python worker and the official age executable. Copy
`openbao-snapshot/snapshot.py` to the target host. Set
`OPENBAO_SNAPSHOT_SOURCE_FILE` and `OPENBAO_SNAPSHOT_AGE` to the absolute
paths of those two files on that host. Keep both files read-only for the
service account.

Use the supplied policy with a dedicated role at `auth/openbao-snapshot`.
Provide `role-id` and `secret-id` in the protected identity directory,
the public age recipients file and an HTTPS origin trusted by the container.
Keep the decryption key separate. Verify the backup filesystem is mounted
before placing the marker `.openbao-snapshot-root` on it. Its contents must
be `openbao-raft-snapshot-v1` followed by one newline.

Run `python3 -B -m unittest discover -s infrastructure/openbao-snapshot -q`
from the repository root. The encryption tests require `age` and
`age-keygen` on the test machine.
