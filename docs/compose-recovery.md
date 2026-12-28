# Resume a Compose update

If a selected-file update stops after writing a file or deploying a project, use
the same host, SSH account, selection, and deployment mode. To recover the
selection, run the file listing again.

```sh
onboardrr compose-update lab-pi --list-files --public-key ~/.ssh/id_ed25519.pub
```

The result includes `pending_files` and `pending_deploy` when an update is in
progress. Preview the same files to see the last completed project, pending
projects, and remaining edits. A preview never writes files or starts services.
Use each listed filename once, without a directory prefix. Both the original
and updated files must fit the limits of 256 KiB per file and 512 KiB per batch.

```sh
onboardrr compose-update lab-pi --file compose.baseline.yml --file compose.media.yml \
  --public-key ~/.ssh/id_ed25519.pub
```

When `pending_deploy` is true, use **Apply and deploy** in the terminal or
add `--apply --deploy` to the preview command. When false, add only `--apply`.
Recovery reuses the saved tags even when WUD is offline. It skips verified
projects and retries the interrupted project before continuing. A service that
was running at the start of the update can be restarted from its stopped
container's Compose labels. If Compose removed the old container before the
replacement started, Onboardrr checks another service in the same project.
It can recreate the missing service only when the Compose files, command
fingerprint, and target images match the journal. Otherwise, the error names
the service to restore manually before retrying.

The host keeps a private `~/.docker/compose/.onboardrr-compose-update.json`
until the operation succeeds. It records SHA-256 digests of the original and
intended files, tag edits, deployment source fingerprints, target and observed
image references, and project progress. It contains no Compose file contents
or environment values. A successful deployment requires Compose's health
check and a matching observation of the running image references.

After pulling images, Onboardrr checks the selected project files again
before restarting its services. Changing a volume, environment setting, or
other content can pause the update even if the image tags still match.
Keep a separate copy of any edits made during the pull before reconciling
the files with the saved operation.

If the selected files, service sources, or running images conflict with the
saved operation, Onboardrr stops. Review the journal and the host's Docker
state before retrying. Keep the journal and the separate Komodo database
checkpoint during investigation. Database recovery proceeds forward through
the ordered Komodo upgrade. Onboardrr never automatically reverses a database
migration or restores older manifests.
