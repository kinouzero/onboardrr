# Docker access in the local baseline

The local baseline separates monitoring from deployment. The following
permissions apply after the relevant services have been redeployed.

| Service | Access | Purpose |
| --- | --- | --- |
| `beszel-agent` | Private Unix socket at `/run/beszel/docker.sock` | Read container and host metrics |
| `beszel-proxy` | Direct Docker socket, no network | Serve only the reads listed below |
| `docker-api` | Direct Docker socket, existing restricted LAN listener | Serve Kuma, AutoKuma, and Glances |
| `komodo-agent` | Direct Docker socket | Manage containers, networks, images, and Compose projects |

## Beszel

Selecting `monitoring` installs the agent, its filter, and Node Exporter.
The [Beszel agent's Docker endpoint](https://www.beszel.dev/guide/environment-variables#docker-host)
is set to a private socket. The proxy uses the same bundled Python filter
as `docker-api`, running in a separate container with networking disabled.
It publishes no ports and works without selecting `docker`.

The proxy runs as UID and GID 65534 with no Linux capabilities, a read-only
root filesystem, and the host Docker socket's supplementary group.
The agent mounts the shared socket directory read-only. The local Docker
volume uses a 1 MiB Linux tmpfs with restricted permissions. Its contents
disappear when the last mount closes. Removal preserves the volume definition
in Docker, like other local baseline volumes.

The Beszel listener forwards only these GET requests.

| Request | Returned fields |
| --- | --- |
| `/version` | Engine version |
| `/info` | OS, kernel, CPU count, and total memory |
| `/containers/json` and `/containers/json?all=1` | Container ID, names, state, status, image, health status, public ports, and Compose or Swarm project labels |
| `/containers/<hex-id>/stats?stream=0&one-shot=1` | Timestamp, CPU, memory, and network statistics |

The filter excludes container logs, arbitrary labels, process arguments,
environment values, full inspection, and container controls. Beszel features
that require those reads or writes are unavailable through the filter.
If the engine cannot mount the local tmpfs or the filter fails its health
check, the monitoring deployment fails without falling back to the raw socket.
The LAN filter keeps its existing client allowlists and response rules.

## Periphery and trust boundaries

[Komodo Periphery](https://komo.do/docs/setup/connect-servers) runs Docker
and Compose commands to manage the host. Both connection modes keep the
local Docker socket. The container drops `NET_RAW`, enables
`no-new-privileges`, and mounts the socket, local time, and
the outbound key directory read-only. Its deployment data volume stays
writable. The Docker bind requires the host socket to exist.

Periphery uses the container's own `/proc`. The [optional host process
mount](https://github.com/moghtech/komodo/blob/main/compose/periphery.compose.yaml)
can prevent Docker from setting network sysctls when mounted read-only.
The Komodo process list is scoped to the container. Use the host monitoring
tools for a host-wide view.

**Treat direct Docker socket access as administrative access to the host.**
A read-only bind protects the mount itself. It still permits API writes through
the socket. This applies to Periphery and to the trusted filter processes.
Keep the Komodo controller, agent credentials, and proxy images protected.
The baseline does not change daemon listeners, firewall rules, or existing
host API exposure. A host-networked process may still reach other accessible
Docker endpoints. See [Docker daemon security](https://docs.docker.com/engine/security/)
for host-level controls.

## Apply the updated configuration

Preview the updated monitoring services and locally managed agents first.
Replace the example device and public key with the enrolled values.

```sh
onboardrr baseline lab-pi --kind monitoring --public-key ~/.ssh/id_ed25519.pub
onboardrr baseline lab-pi --kind monitoring --public-key ~/.ssh/id_ed25519.pub --apply
```

Running an unrelated step leaves the existing Beszel service untouched.
The baseline applies Periphery bind and process restrictions when it imports
or refreshes a managed local agent. To refresh only the existing agents,
use `--agents-only` instead of `--kind monitoring`.
