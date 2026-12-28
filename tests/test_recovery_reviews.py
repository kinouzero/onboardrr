import hashlib
import io
import json
import os
import tarfile
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr import recovery_reviews, zerobyte
from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE
from onboardrr.remote import zerobyte_sources as worker

DEVICE = {"name": "lab", "id": "inventory-lab", "profile": PROFILE}
EXTERNAL = "reviewed-external"
MANIFEST = 'services:\n  example:\n    image: "example.invalid/demo:1.0"\n'
DIGEST = hashlib.sha256(MANIFEST.encode()).hexdigest()


def private_file(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundled = zerobyte.recovery_catalog({**DEVICE, "id": None})

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "controller")))
        self.review = root / "controller/onboardrr/recovery/lab.toml"
        self.catalog = deepcopy(self.bundled)
        self.home = root / "host"
        self.compose = self.home / ".docker/compose"
        self.settings = self.home / ".config/onboardrr/platform"

    def approve(self, **projects):
        lines = ['device_id = "inventory-lab"']
        for project, role in projects.items():
            lines.extend([f"[projects.{project}]", f'role = "{role}"', f'sha256 = "{DIGEST}"'])
        private_file(self.review, "\n".join(lines) + "\n")

    def test_manual_install_cannot_overwrite_a_reviewed_migration_even_with_adoption(self):
        from onboardrr.platform_stacks import install_stack
        from onboardrr.platform_topologies import install_topology

        self.approve(authentik=EXTERNAL, **{"openbao-raft": "openbao-raft"})
        with self.assertRaisesRegex(ValueError, "Preserve the reviewed"):
            install_stack("db", DEVICE, "authentik", "key", "trust", apply=True, prepare_agent=None)
        with self.assertRaisesRegex(ValueError, "Preserve the reviewed"):
            install_topology("db", DEVICE, "authentik", "authentik-logical-primary", "key", "trust",
                             apply=True, adopt=True, stage_only=False)
        with self.assertRaisesRegex(ValueError, "identity"):
            recovery_reviews.protect_reviewed_projects({**DEVICE, "id": "other"}, [])
        manifest = {"name": "openbao-raft", "compose": MANIFEST}
        recovery_reviews.protect_reviewed_projects(DEVICE, [{"name": "other"}, manifest], "openbao-raft")
        with self.assertRaisesRegex(ValueError, "Preserve the reviewed"):
            recovery_reviews.protect_reviewed_projects(DEVICE, [{**manifest, "compose": "different"}], "openbao-raft")

    def test_only_selected_recovery_definitions_change_and_external_services_are_merged(self):
        self.approve(**{"openbao-raft": "openbao-raft", "komodo-standby": EXTERNAL, "pangolin": EXTERNAL})
        reviewed = zerobyte.recovery_catalog(DEVICE)
        self.assertNotEqual(self.catalog["openbao-raft"]["projects"]["openbao-raft"], DIGEST)
        self.assertEqual(reviewed["openbao-raft"]["projects"], {"openbao-raft": DIGEST})
        self.assertEqual(reviewed["openbao-raft"]["reviewed"], ["openbao-raft"])
        self.assertEqual(reviewed["komodo-standby"], self.catalog["komodo-standby"])
        external = reviewed[EXTERNAL]
        self.assertEqual(external["projects"], {"komodo-standby": DIGEST, "pangolin": DIGEST})
        self.assertEqual(external["assets"], {})
        self.assertIn("standby-oidc", external["services"]["komodo-standby"])
        self.assertIn("pangolin-gerbil", external["services"]["pangolin"])
        self.review.unlink()
        self.assertEqual(zerobyte.recovery_catalog(DEVICE), self.catalog)

    @patch.object(worker, "docker", return_value="")
    def test_reviewed_snapshot_is_separate_from_deployable_compose_and_cannot_shadow_it(self, _docker):
        self.approve(**{"openbao-raft": EXTERNAL})
        with self.review.open("a") as stream:
            stream.write('source = "snapshot"\nservices = ["example"]\n')
        reviewed = zerobyte.recovery_catalog(DEVICE)
        name = "compose.openbao-raft.yml"
        snapshot = private_file(self.settings / "recovery" / name, MANIFEST)
        files, coverage, warnings = worker.recovery_files(self.home, reviewed)
        self.assertEqual(warnings, [])
        self.assertEqual(files, {name: (snapshot, DIGEST)})
        self.assertEqual(coverage[EXTERNAL]["reviewed_snapshots"], ["openbao-raft"])
        self.assertEqual(coverage[EXTERNAL]["local_inputs_present"], {})
        self.assertEqual(reviewed[EXTERNAL]["services"]["openbao-raft"], ["example"])
        private_file(self.compose / name, MANIFEST)
        files, _, warnings = worker.recovery_files(self.home, reviewed)
        self.assertEqual(files, {})
        self.assertTrue(warnings)

    def test_external_review_cannot_select_an_arbitrary_path_or_invalid_services(self):
        for field in ('source = "../credentials"', 'services = "database"', 'services = []',
                      'services = ["application", 1]', 'services = ["../database"]'):
            with self.subTest(field=field):
                self.approve(**{"openbao-raft": EXTERNAL})
                with self.review.open("a") as stream:
                    stream.write(field + "\n")
                with self.assertRaisesRegex(ValueError, "external recovery"):
                    zerobyte.recovery_catalog(DEVICE)

    @patch.object(worker, "docker", return_value="")
    def test_local_recovery_helpers_are_exported_only_after_device_review(self, _docker):
        for profile, project, services in (
            (NAS_PROFILE, "authentik-archive", ["authentik-wal-collector", "authentik-snapshot-replica"]),
            (PROFILE, "recovery-probe", ["recovery-probe"]),
        ):
            with self.subTest(project=project):
                device = {**DEVICE, "profile": profile}
                manifest = "services:\n" + "".join(f"  {s}:\n    image: example.invalid/demo:1\n" for s in services)
                digest = hashlib.sha256(manifest.encode()).hexdigest()
                path = private_file(self.compose / f"compose.{project}.yml", manifest)
                catalog = zerobyte.recovery_catalog(device)
                self.assertEqual(worker.recovery_files(self.home, catalog), ({}, {}, []))
                private_file(self.review, (
                    f'device_id = "inventory-lab"\n[projects.{project}]\nrole = "{EXTERNAL}"\n'
                    f'sha256 = "{digest}"\nsource = "compose"\nservices = {json.dumps(services)}\n'
                ))
                reviewed = zerobyte.recovery_catalog(device)
                self.assertEqual(reviewed.keys() - catalog.keys(), {EXTERNAL})
                self.assertEqual(reviewed[EXTERNAL]["services"], {project: services})
                self.assertNotIn("snapshots", reviewed[EXTERNAL])
                files, coverage, warnings = worker.recovery_files(self.home, reviewed)
                self.assertEqual(warnings, [])
                self.assertEqual(files, {path.name: (path, digest)})
                self.assertEqual(coverage[EXTERNAL]["files"], [path.name])
                self.review.unlink()

    def test_local_recovery_helpers_require_matching_profile_role_source_and_exact_services(self):
        probe = 'services = ["recovery-probe"]'
        for profile, project, role, fields in (
            (SERVER_PROFILE, "recovery-probe", EXTERNAL, probe),
            (PROFILE, "authentik-archive", EXTERNAL, 'services = ["authentik-snapshot-replica", "authentik-wal-collector"]'),
            (NAS_PROFILE, "authentik-archive", EXTERNAL, 'services = ["authentik-wal-collector"]'),
            (PROFILE, "recovery-probe", EXTERNAL, ""),
            (PROFILE, "recovery-probe", EXTERNAL, 'services = ["recovery-probe", "recovery-probe"]'),
            (PROFILE, "recovery-probe", EXTERNAL, 'services = ["other"]'),
            (PROFILE, "recovery-probe", EXTERNAL, probe + '\nsource = "snapshot"'),
            (PROFILE, "recovery-probe", "openbao-raft", ""),
        ):
            with self.subTest(profile=profile, project=project, role=role, fields=fields):
                self.approve(**{project: role})
                with self.review.open("a") as stream:
                    stream.write(fields + "\n")
                with self.assertRaises(ValueError):
                    recovery_reviews.apply_reviews({**DEVICE, "profile": profile}, self.catalog)

    def test_review_belongs_to_a_single_inventory_record_before_any_remote_work(self):
        self.approve(**{"openbao-raft": "openbao-raft"})
        unregistered = {**DEVICE, "id": None}
        self.assertEqual(zerobyte.recovery_catalog(unregistered), self.catalog)
        with self.assertRaisesRegex(ValueError, "inventory identity"):
            recovery_reviews.apply_reviews(unregistered, self.catalog)
        with patch.object(zerobyte.ssh, "script") as script, patch.object(zerobyte, "Zerobyte") as api:
            with self.assertRaisesRegex(ValueError, "inventory identity"):
                zerobyte.sync_connected({**DEVICE, "id": "reinstalled"}, object(), apply=True, settings={"local_host": "lab"})
            script.assert_not_called()
            api.assert_not_called()
        with self.assertRaisesRegex(ValueError, "DNS label"):
            recovery_reviews.apply_reviews({**DEVICE, "name": "../lab"}, self.catalog)

    def test_untrusted_or_unreadable_reviews_cannot_silently_restore_bundled_defaults(self):
        self.approve(**{"openbao-raft": "openbao-raft"})
        self.review.chmod(0o640)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)
        self.review.chmod(0o600)
        with patch.object(os, "getuid", return_value=os.getuid() + 1), self.assertRaisesRegex(ValueError, "owner-only"):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)
        other = self.review.rename(self.review.with_suffix(".other"))
        self.review.hardlink_to(other)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)
        self.review.unlink()
        self.review.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "safely open"):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)
        self.review.unlink()
        private_file(self.review, "#" * 65537)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)

    def test_redirected_review_directory_cannot_authorize_an_identical_file(self):
        self.approve(**{"openbao-raft": "openbao-raft"})
        parent = self.review.parent
        other = parent.rename(parent.with_name("elsewhere"))
        parent.symlink_to(other)
        with self.assertRaises(ValueError):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)

    def assert_rejected_file_closed(self):
        open_file = os.open
        descriptors = []

        def guarded_open(path, flags, *args, **kwargs):
            if Path(path).name == self.review.name:
                self.assertTrue(flags & os.O_NONBLOCK)
            descriptor = open_file(path, flags, *args, **kwargs)
            descriptors.append(descriptor)
            return descriptor

        with patch.object(os, "open", side_effect=guarded_open), self.assertRaises(ValueError):
            recovery_reviews.apply_reviews(DEVICE, self.catalog)
        for descriptor in descriptors:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_directory_in_place_of_review_is_rejected_without_leaking_descriptors(self):
        self.review.parent.mkdir(mode=0o700, parents=True)
        self.review.mkdir(mode=0o700)
        self.assert_rejected_file_closed()

    def test_named_pipe_is_rejected_without_waiting_for_a_writer(self):
        self.review.parent.mkdir(mode=0o700, parents=True)
        os.mkfifo(self.review, mode=0o600)
        self.assert_rejected_file_closed()

    def test_malformed_review_rejects_unknown_projects_roles_and_fields_without_echoing_input(self):
        prefix = 'device_id = "inventory-lab"\n'
        entry = f'role = "openbao-raft"\nsha256 = "{DIGEST}"'
        for text, reason in (
            ("[invalid", "Invalid recovery review"),
            ("[projects]", "inventory identity"),
            ('projects = "private-fixture"', "inventory identity"),
            (f'other = "private-fixture"\n[projects.openbao-raft]\n{entry}', "inventory identity"),
            (f"[projects.unknown]\n{entry}", "approved project names"),
            ('projects.openbao-raft = "private-fixture"', "approved project names"),
            (f'[projects.openbao-raft]\n{entry}\nextra = "private-fixture"', "approved project names"),
            ('[projects.openbao-raft]\nrole = "openbao-raft"\nsha256 = 42', "approved project names"),
            (f'[projects.openbao-raft]\nrole = 42\nsha256 = "{DIGEST}"', "approved project names"),
            (f'[projects.openbao-raft]\nrole = "openbao-raft"\nsha256 = "{DIGEST.upper()}"', "approved project names"),
            (f'[projects.openbao-raft]\nrole = "private-fixture"\nsha256 = "{DIGEST}"', "does not belong"),
            (f"[projects.openbao-snapshot]\n{entry}", "does not belong"),
        ):
            with self.subTest(text=text):
                private_file(self.review, prefix + text)
                with self.assertRaisesRegex(ValueError, reason) as error:
                    recovery_reviews.apply_reviews(DEVICE, self.catalog)
                self.assertNotIn("private-fixture", str(error.exception))

    def test_managed_review_requires_its_own_role_marker_even_on_a_standalone_project(self):
        self.approve(authentik="authentik-logical-primary")
        catalog = zerobyte.recovery_catalog(DEVICE)
        private_file(self.compose / "compose.authentik.yml", MANIFEST)
        for metadata in (None, "HOSTNAME=lab", 'ONBOARDRR_TOPOLOGY="authentik-ha"'):
            with self.subTest(metadata=metadata), patch.object(worker, "docker", return_value=""):
                if metadata is not None:
                    private_file(self.settings / "authentik.env", metadata)
                files, roles, warnings = worker.recovery_files(self.home, catalog)
                self.assertFalse(files or roles)
                self.assertIn("role metadata for authentik", warnings[0])


class ReviewedExportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "controller")))
        self.home = root / "host"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.compose = self.home / ".docker/compose"
        self.settings = self.home / ".config/onboardrr/platform"
        self.manifest = private_file(self.compose / "compose.komodo-standby.yml", MANIFEST)
        self.review = private_file(root / "controller/onboardrr/recovery/lab.toml", (
            f'device_id = "inventory-lab"\n[projects.komodo-standby]\nrole = "{EXTERNAL}"\nsha256 = "{DIGEST}"\n'
        ))
        self.sources = {"periphery-data": ("volume", "lab_periphery_data")}
        self.enterContext(patch.object(worker, "source_mounts", return_value=("image", self.sources)))
        self.docker = self.enterContext(patch.object(worker, "docker", return_value=""))
        self.enterContext(patch.object(zerobyte, "stored_host_ipv4", return_value=None))
        self.api = self.enterContext(patch.object(zerobyte, "Zerobyte")).return_value
        self.api.request.side_effect = [[], [], [{"name": "lab", "id": "repo", "type": "s3"}]]
        self.script = self.enterContext(patch.object(zerobyte.ssh, "script", side_effect=self.run_export))
        self.archive = self.home / ".config/docker/zerobyte-sources/lab/critical.tar"
        worker.prepare_directory(self.archive.parent)
        with tarfile.open(self.archive, "w") as archive:
            folder = tarfile.TarInfo("periphery-data")
            folder.type = tarfile.DIRTYPE
            archive.addfile(folder)
            for name, data in (("roles.json", json.dumps({EXTERNAL: [self.manifest.name]})), (self.manifest.name, MANIFEST)):
                item = tarfile.TarInfo(".onboardrr/platform/" + name)
                item.size = len(data.encode())
                archive.addfile(item, io.BytesIO(data.encode()))
        self.archive.chmod(0o600)
        self.previous = self.archive.read_bytes()

    def run_export(self, _client, script, payload, **_kwargs):
        self.assertEqual(script, "zerobyte_sources.py")
        self.assertNotIn(b"inventory-lab", payload)
        request = json.loads(payload)
        return json.dumps(worker.export(request["device"], request["apply"], request["catalog"]))

    def sync(self, *, apply):
        return zerobyte.sync_connected(DEVICE, object(), apply=apply, settings={"local_host": "lab", "local_mount": "/data"})

    def assert_archive_preserved(self):
        self.assertEqual(self.archive.read_bytes(), self.previous)
        self.assertTrue(all(call.args[0] == "ps" for call in self.docker.call_args_list))

    def test_preview_identifies_external_settings_separately_from_managed_recovery_inputs(self):
        with self.review.open("a") as stream:
            stream.write(f'[projects.openbao-raft]\nrole = "openbao-raft"\nsha256 = "{DIGEST}"\n')
        private_file(self.compose / "compose.openbao-raft.yml", MANIFEST)
        private_file(self.settings / "openbao-raft.env", 'ONBOARDRR_TOPOLOGY="openbao-raft"')
        result = self.sync(apply=False)
        self.assertEqual(result["status"], "preview")
        roles = result["recovery_coverage"]
        self.assertEqual(set(roles), {EXTERNAL, "openbao-raft"})
        self.assertEqual(roles[EXTERNAL]["files"], [self.manifest.name])
        self.assertIn("External project settings", roles[EXTERNAL]["verify_separately"])
        self.assertIn("Raft snapshot", roles["openbao-raft"]["verify_separately"])
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))
        self.assert_archive_preserved()

    def test_external_review_never_overrides_existing_local_role_metadata(self):
        marker = private_file(self.settings / "komodo-standby.env", 'ONBOARDRR_TOPOLOGY="komodo-standby"')
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                if dangling:
                    marker.unlink()
                    marker.symlink_to(self.home / "missing")
                result = self.sync(apply=True)
                self.assertEqual(result["status"], "source-required")
                self.assertIn("role metadata for komodo-standby", result["warnings"][0])
        self.api.request.assert_not_called()
        self.assert_archive_preserved()

    def test_removing_review_cannot_discard_the_previous_external_role(self):
        self.review.unlink()
        self.manifest.unlink()
        result = self.sync(apply=True)
        self.assertEqual(result["status"], "source-required")
        self.assertIn("coverage could not be preserved", result["warnings"][0])
        self.api.request.assert_not_called()
        self.assert_archive_preserved()

    def test_verified_digest_cannot_authorize_a_link_or_relaxed_permissions(self):
        self.manifest.chmod(0o644)
        self.assertEqual(self.sync(apply=True)["status"], "source-required")
        self.manifest.chmod(0o600)
        other = self.manifest.rename(self.home / "other")
        self.manifest.symlink_to(other)
        self.assertEqual(self.sync(apply=True)["status"], "source-required")
        self.api.request.assert_not_called()
        self.assert_archive_preserved()

    def test_drift_between_preview_and_apply_stops_before_replacing_the_archive(self):
        def intervene(*args, **kwargs):
            response = self.run_export(*args, **kwargs)
            self.manifest.write_text("changed-private-fixture")
            return response

        self.script.side_effect = intervene
        with self.assertRaisesRegex(ValueError, "files changed") as error:
            self.sync(apply=True)
        self.assertNotIn("changed-private-fixture", str(error.exception))
        self.assertEqual([json.loads(call.args[2])["apply"] for call in self.script.call_args_list], [False, True])
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.request.call_args_list))
        self.assert_archive_preserved()
