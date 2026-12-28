# Offline recovery with RustFS, Portabase and Zerobyte

`onboard` starts the backup tools on a rebuilt server or an isolated Linux
recovery host. It uses a private Docker network and publishes the interfaces
on localhost through a TCP proxy. Its databases and working files use
separate Compose volumes.

## Prepare the recovery host

1. Install Docker and Compose. Keep these four files together on a separate
   host with the pinned images. Include `compose.yaml`, `haproxy.cfg`,
   `.env.example` and this guide. Use `docker compose pull` while registry
   access is available, or load previously saved images with `docker load`.
2. Present a writable recovery copy of the NAS object storage export at an absolute
   local path. Copy the whole RustFS data directory, including `.rustfs.sys`,
   from a consistent NAS snapshot. Use a separate copy for a drill. If
   recovering directly from the original export, first ensure the previous
   RustFS instance is stopped and cannot start on the same data.
   The RustFS container runs with UID/GID 10001.
3. Create an empty staging directory for the restored files. Keep it separate
   from the RustFS data directory and from all active application paths.
4. Copy `.env.example` to a private `.env` with mode 0600, then set the
   directories and credentials. Keep the recovery credentials available
   separate from the primary server, vault and backup being restored.

Protect the S3 access key and secret, the Restic repository password, and the
Portabase encryption master key if backups are encrypted. For a recovered
Portabase catalog, also keep its original `PROJECT_SECRET`, PostgreSQL
catalog dump and any needed dashboard private files. For a restored
Zerobyte application database, keep its original `APP_SECRET`. A fresh
Zerobyte instance can import the Restic repository with its repository password.

## Start the tools

Run all commands from this directory. The Compose project is named
`onboard`. Use a clean Docker host or check for a previous recovery
project and its volumes before starting.

```sh
docker compose config --quiet
docker compose up -d --wait rustfs portabase-db
```

If restoring the Portabase catalog, restore a matching custom-format dump
into the empty recovery PostgreSQL database before starting the dashboard.
The PostgreSQL 19 service mounts a separate `portabase-db-pg19` volume at
`/var/lib/postgresql`. Keep any older `portabase-db` volume intact. For an
existing recovery installation, export the old catalog with its original
server before switching and import that dump into the new volume. The
agent profile includes PostgreSQL 19 client tools.

```sh
docker compose exec -T portabase-db pg_restore \
  --exit-on-error --no-owner --no-acl -U portabase -d portabase \
  < /path/to/portabase-catalog.pgcustom
docker compose up -d --wait
```

With a fresh catalog, set `ONBOARD_PORTABASE_ADMIN_EMAIL` and
`ONBOARD_PORTABASE_ADMIN_PASSWORD` to seed a local login, then skip the dump
import and run the last command. The
default local ports are 19000 (S3), 19001 (RustFS console), 18887 (Portabase),
and 14096 (Zerobyte). Access them remotely with an SSH tunnel. The storage
endpoint for applications on the Compose network is `http://rustfs:9000`.
Use path-style S3 addressing and the configured region.

## Restore configuration files

Import the existing S3 Restic repository in Zerobyte. Restore selected
directories under `/restore` and inspect them before moving them to the real
Docker configuration directory. The `restic` profile provides a CLI path
using a repository password file and the same S3 endpoint.

```sh
docker compose run --rm restic --no-lock snapshots
docker compose run --rm restic --no-lock ls SNAPSHOT_ID
docker compose run --rm restic --no-lock restore SNAPSHOT_ID \
  --target /restore --include /SNAPSHOT_ROOT/APP
```

Use a path returned by `restic ls` for `--include`.

## Restore databases

Set up a recovery-only agent in the Portabase dashboard. Set its Edge Key in
the private `.env`, and ensure the key's `serverUrl` points to
`http://portabase` so that the agent can connect from inside Docker.
Use a fresh key or adjust the URL in the key's JSON form while preserving
the agent ID and key material. Keep production schedules disabled in the
recovery catalog.

```sh
docker compose --profile agent up -d portabase-agent
```

Attach only the empty target database containers to the recovery Docker
network. Configure their addresses in the recovery agent or dashboard.
Add a Portabase S3 channel for the `portabase` bucket. Select an archive
from that storage channel, or download it through RustFS and import it
into Portabase. Check the archive date and target before restoring.
The recovery agent has access to the staging directory for file restores.
For an encrypted archive that needs offline decryption, use the original
Portabase master key and [the Portabase decrypt command](https://portabase.io/docs/cli/guides/decrypt)
before importing it. Use database dumps for database recovery and restore
application configuration directories separately.

## Resume the primary server

Restore the application directories, database contents, keys and certificates
before enabling their consumers. Follow the recovery procedure for the
deployed vault storage backend. Verify that only one writer can serve each
database and that each restored service passes its health checks before
routing traffic to it. Keep recovery tools isolated during validation.

## References

- [RustFS Docker installation](https://docs.rustfs.com/en/installation/container/docker)
- [Portabase backup import and restore](https://portabase.io/docs/dashboard/guide)
- [Restic snapshot restore](https://restic.readthedocs.io/en/stable/050_restore.html)
