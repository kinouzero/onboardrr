import hashlib
import io
import json
import os
import subprocess
import tarfile
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr import zerobyte
from onboardrr.inventory import NAS_PROFILE, PROFILE
from onboardrr.platform_topologies import TOPOLOGIES, topology_payload
from onboardrr.remote import zerobyte_sources as remote

DEVICE = {"name": "lab-pi", "profile": PROFILE}


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def stage(home, role, device=DEVICE):
    definition = topology_payload(device, TOPOLOGIES[role][0], role)
    settings = home / ".config/onboardrr/platform"
    expected = {}
    for project in definition["projects"]:
        name = project["name"]
        write(settings / f"{name}.env", f'ONBOARDRR_TOPOLOGY="{role}"\nUNRELATED=private-fixture\n')
        filename = f"compose.{name}.yml"
        expected[filename] = write(home / ".docker/compose" / filename, project["compose"])
    for filename, contents in definition["assets"].items():
        expected[filename] = write(settings / "assets" / filename, contents, 0o644)
    return expected


class CoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = zerobyte.recovery_catalog(DEVICE)

    @patch.object(remote, "docker", return_value="")
    def test_every_registered_topology_including_parked_roles_has_a_restore_plan(self, _docker):
        self.assertEqual(self.catalog.keys(), TOPOLOGIES.keys())
        self.assertEqual(self.catalog.keys(), zerobyte.SEPARATE_RECOVERY.keys())
        for role in TOPOLOGIES:
            with self.subTest(role=role), TemporaryDirectory() as path:
                root = Path(path).resolve()
                expected = stage(root, role)
                files, coverage, warnings = remote.recovery_files(root, self.catalog)
                self.assertEqual(warnings, [])
                self.assertEqual(list(coverage), [role])
                self.assertEqual(coverage[role]["files"], sorted(expected))
                self.assertEqual({name: row[0] for name, row in files.items()}, expected)
                self.assertNotIn("private-fixture", json.dumps(coverage))

    @patch.object(remote, "docker", return_value="")
    def test_standalone_projects_are_distinct_from_replicated_roles(self, _docker):
        with TemporaryDirectory() as path:
            root = Path(path).resolve()
            for name in ("pangolin", "authentik"):
                write(root / f".docker/compose/compose.{name}.yml", "standalone")
                write(root / f".config/onboardrr/platform/{name}.env", "HOSTNAME=lab-pi")
            self.assertEqual(remote.recovery_files(root, self.catalog), ({}, {}, []))
            stage(root, "pangolin-replica")
            stage(root, "pangolin-standby")
            _, coverage, warnings = remote.recovery_files(root, self.catalog)
            self.assertEqual(warnings, [])
            self.assertEqual(set(coverage), {"pangolin-replica", "pangolin-standby"})

    @patch.object(remote, "docker", return_value="")
    def test_exact_replicated_definition_without_its_role_marker_is_not_a_standalone_project(self, _docker):
        with TemporaryDirectory() as path:
            root = Path(path).resolve()
            stage(root, "pangolin-primary")
            (root / ".config/onboardrr/platform/pangolin.env").unlink()
            _, coverage, warnings = remote.recovery_files(root, self.catalog)
            self.assertEqual(coverage["pangolin-primary"]["missing"], ["compose.pangolin.yml"])
            self.assertIn("role metadata for pangolin", warnings[0])

    @patch.object(remote, "docker", return_value="")
    def test_unrepresentable_mount_paths_stop_before_exporter_changes(self, docker):
        with TemporaryDirectory() as path:
            home = Path(path).resolve()
            standard = {"periphery-data": ("volume", "lab-pi_periphery_data")}
            for kind, root, sources, files in (
                ("destination", home / "backup,copy", standard, {}),
                ("source", home, {"periphery-keys": ("bind", "/keys,other")}, {}),
                ("platform", home, standard, {"role.cfg": (home / "file\nother", "0" * 64)}),
            ):
                with (self.subTest(kind=kind), patch.object(Path, "home", return_value=root),
                      patch.object(remote, "source_mounts", return_value=("image", sources)),
                      patch.object(remote, "recovery_files", return_value=(files, {}, [])),
                      self.assertRaisesRegex(ValueError, "Docker mount")):
                    remote.export(DEVICE["name"], True, {})
                self.assertFalse((root / ".config").exists())
        docker.assert_not_called()

    @patch.object(remote, "docker")
    @patch.object(remote, "source_mounts", return_value=(None, {"openbao-config": ("bind", "/config")}))
    def test_standard_sources_without_a_local_image_do_not_start_an_exporter(self, _mounts, docker):
        with TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            with self.assertRaisesRegex(ValueError, "local baseline"):
                remote.export(DEVICE["name"], True, {})
            docker.assert_not_called()
            self.assertEqual(list(Path(path).iterdir()), [])

    @patch.object(remote, "docker", return_value="123456abcdef lab-pi-authentik-replication authentik-logical-relay")
    def test_existing_role_without_metadata_is_reported_instead_of_silently_disappearing(self, _docker):
        with TemporaryDirectory() as path:
            files, coverage, warnings = remote.recovery_files(Path(path).resolve(), self.catalog)
            self.assertFalse(files)
            self.assertFalse(coverage)
            self.assertIn("lab-pi-authentik-replication", warnings[0])

    @patch.object(remote, "docker")
    def test_duplicates_and_oversized_inventory_stop_before_input_checks(self, docker):
        label = "openbao-snapshot openbao-snapshot"
        for inventory in (["a" * 64 + " " + label, "a" * 64 + " openbao-raft openbao-raft"],
                          [f"{i:064x} {label}" for i in range(129)]):
            with self.subTest(count=len(inventory)):
                docker.reset_mock()
                docker.side_effect = ["\n".join(inventory), "[]"]
                with self.assertRaisesRegex(ValueError, "duplicate recovery containers"):
                    remote.local_inputs(self.catalog)
                docker.assert_called_once()
                self.assertIn("--no-trunc", docker.call_args.args)

    @patch.object(remote, "docker", return_value="")
    def test_invalid_project_or_asset_cannot_expand_the_manifest_allowlist(self, _docker):
        with TemporaryDirectory() as path:
            root = Path(path).resolve()
            stage(root, "openbao-raft")
            definition = self.catalog["openbao-raft"]
            for catalog in (
                {"../unknown": definition},
                {"openbao-raft": {**definition, "projects": {"../lab": "a" * 64}}},
                {"openbao-raft": {**definition, "assets": {"../private.cfg": "a" * 64}}},
            ):
                with self.subTest(catalog=catalog), self.assertRaisesRegex(ValueError, "Invalid platform recovery"):
                    remote.recovery_files(root, catalog)

    @patch.object(remote, "docker")
    def test_warnings_cover_every_instance_but_ignore_unrelated_containers(self, docker):
        with TemporaryDirectory() as path:
            root = Path(path).resolve()
            worker = write(root / "worker", "fixture")
            recipients = write(root / "recipients", "fixture")
            write(root / "recovery/snapshot", "fixture")
            linked = root / "link"
            linked.symlink_to(root / "recovery")
            label = "openbao-snapshot openbao-snapshot"
            containers = f"invalid-id {label}\n333333333333 foreign openbao-snapshot\n111111111111 {label}\n222222222222 {label}"

            def mounts(output):
                return json.dumps([{"Type": "bind", "Source": str(source), "Destination": dest} for source, dest in (
                    (worker, "/app/snapshot.py"), (recipients, "/run/openbao-snapshot/recipients.txt"),
                    (output, "/recovery"))])

            for source in (worker, linked, Path("relative"), root / "recovery"):
                with self.subTest(source=source):
                    docker.side_effect = [containers, mounts(source) + "\n" + mounts(root / "recovery")]
                    observed = remote.local_inputs(self.catalog)
                    self.assertEqual(observed, {("openbao-snapshot", "openbao-snapshot"): source == root / "recovery"})
                    self.assertEqual(docker.call_args.args[-2:], ("111111111111", "222222222222"))

    @patch.object(remote, "docker", return_value="")
    @patch.object(remote, "source_mounts", return_value=(None, {}))
    def test_parked_role_needs_the_local_exporter_image_before_scheduling(self, _mounts, _docker):
        with TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            stage(Path(path).resolve(), "komodo-standby")
            result = remote.export(DEVICE["name"], True, self.catalog)
            self.assertTrue(result["blocked"])
            self.assertIn("baseline", result["warnings"][0])
            self.assertFalse(Path(result["path"]).exists())

    @patch.object(remote, "source_mounts", return_value=("image", {"periphery-data": ("volume", "lab-pi_periphery_data")}))
    @patch.object(remote, "docker", return_value="")
    def test_incomplete_or_untrusted_projects_cannot_replace_the_archive(self, docker, _mounts):
        with TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            root = Path(path).resolve()
            files = stage(root, "pangolin-primary")
            files["compose.lab-pi-pangolin-ha.yml"].write_text("private-fixture")
            files["pangolin-primary-relay.cfg"].unlink()
            files["pangolin-primary-relay.cfg"].symlink_to(files["compose.pangolin.yml"])
            (root / ".config/onboardrr/platform/lab-pi-pangolin-recovery.env").unlink()
            with patch.object(zerobyte, "recovery_catalog", return_value=self.catalog), \
                    patch.object(zerobyte.ssh, "script") as script, patch.object(zerobyte, "Zerobyte") as api:
                def run(_client, _name, payload, **_kwargs):
                    request = json.loads(payload)
                    return json.dumps(remote.export(request["device"], request["apply"], request["catalog"]))
                script.side_effect = run
                report = zerobyte.sync_connected(DEVICE, object(), apply=True, settings={"local_host": "lab-pi"})
                api.assert_not_called()
            self.assertEqual(report["status"], "source-required")
            self.assertNotIn("private-fixture", json.dumps(report))
            self.assertNotIn(str(root), json.dumps(report))
            coverage = report["recovery_coverage"]["pangolin-primary"]
            self.assertEqual(set(coverage["missing"]), set(files) - {"compose.pangolin.yml"})
            self.assertIn("Database backup", coverage["verify_separately"])
            self.assertTrue(report["warnings"])
            self.assertEqual([call.args[0] for call in docker.call_args_list], ["ps"])

    @patch.object(remote, "source_mounts", return_value=("image", {}))
    @patch.object(remote, "docker")
    def test_raft_inputs_are_checked_without_exporting_seal_or_database(self, docker, _mounts):
        with TemporaryDirectory() as path, patch.object(Path, "home", return_value=Path(path)):
            root = Path(path).resolve()
            stage(root, "openbao-raft")
            for name in ("config/raft.hcl", "config/openbao-unseal.key", "tls/key.pem", "data/db"):
                write(root / name, "private-fixture")
            mounts = [{"Type": "bind", "Destination": target, "Source": str(root / source)}
                      for target, source in (("/openbao/config", "config"), ("/openbao/data", "data"),
                                             ("/openbao/seal/current.key", "config/openbao-unseal.key"),
                                             ("/openbao/tls", "tls"))]
            for present in (True, False):
                docker.side_effect = ["123456abcdef openbao-raft openbao-raft", json.dumps(mounts)]
                report = remote.export(DEVICE["name"], False, self.catalog)
                coverage = report["recovery_coverage"]["openbao-raft"]
                self.assertEqual(coverage["local_inputs_present"], {"openbao-raft": present})
                self.assertEqual(coverage["files"], ["compose.openbao-raft.yml"])
                self.assertEqual(bool(report.get("warnings")), not present)
                self.assertNotIn("private-fixture", json.dumps(report))
                self.assertNotIn("openbao-unseal.key", json.dumps(report))
                (root / "config/openbao-unseal.key").unlink(missing_ok=True)

    @patch.object(remote, "docker", return_value="")
    def test_hourly_export_checks_the_exact_files_and_preserves_a_known_good_archive(self, _docker):
        with TemporaryDirectory() as path:
            root = Path(path).resolve()
            expected = stage(root, "komodo-standby-oidc")
            files, coverage, _ = remote.recovery_files(root, self.catalog)
            for name in ("inputs", "sources/.onboardrr", "export"):
                (root / name).mkdir(parents=True)
            for name, source in expected.items():
                (root / "inputs" / name).symlink_to(source)
            write(root / "inputs/other.env", "private-fixture")
            env = {"PATH": os.defpath + ":/sbin", "ONCE": "1",
                   "PLATFORM_FILES": " ".join(f"{digest}:{name}" for name, (_, digest) in files.items()),
                   "PLATFORM_ROLES": json.dumps({role: info["files"] for role, info in coverage.items()})}
            fixture = "chown() { :; }\ncommand -v sha256sum >/dev/null || sha256sum() { shasum -a 256 \"$@\"; }\n"
            script = fixture + remote.SCRIPT.replace("/sources/", "./sources/").replace(
                "-C /sources ", "-C ./sources ").replace("/export/", "./export/").replace("/inputs/", "./inputs/")
            command = ["sh", "-ec", script, "export", ".onboardrr/platform"]
            subprocess.run(command, cwd=root, env=env, capture_output=True, check=True)
            archive = root / "export/critical.tar"
            previous = archive.read_bytes()
            with tarfile.open(archive) as tar:
                prefix = ".onboardrr/platform/"
                self.assertEqual({item.name for item in tar if item.isfile()},
                                 {".onboardrr/exported-at", prefix + "roles.json", *(prefix + name for name in expected)})
                self.assertEqual(json.load(tar.extractfile(prefix + "roles.json")), json.loads(env["PLATFORM_ROLES"]))
            self.assertNotIn(b"private-fixture", previous)
            expected["compose.komodo-standby.yml"].write_text("private-fixture")
            self.assertNotEqual(subprocess.run(command, cwd=root, env=env, capture_output=True, check=False).returncode, 0)
            self.assertEqual(archive.read_bytes(), previous)


class PrimaryNasCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.device = {"name": "lab-nas", "profile": NAS_PROFILE}
        cls.catalog = zerobyte.recovery_catalog(cls.device)

    def setUp(self):
        self.share = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.share / "CACHEDEV1_DATA/homes/operator"
        self.compose = self.share / "CACHEDEV7_DATA/compose"
        self.compose.mkdir(parents=True)
        self.alias = self.home / ".docker/compose"
        self.alias.parent.mkdir(parents=True)
        (self.share / "homes").symlink_to(self.home.parent)
        (self.share / "compose").symlink_to(self.compose)
        self.alias.symlink_to(self.share / "compose")
        self.filename, = stage(self.home, "failover-quorum", self.device)
        self.tls = self.share / "homes/operator/.config/onboardrr/platform/failover-quorum/tls"
        for name in ("server.crt", "server.key"):
            write(self.tls / name, "private-fixture")
        self.enterContext(patch.object(remote, "QTS_SHARE", self.share))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(remote, "source_mounts", return_value=("image", {})))
        self.enterContext(patch.object(remote, "container", return_value=None))
        self.docker = self.enterContext(patch.object(remote, "docker"))

    def export(self, *, primary_nas=True, apply=False, tls=None):
        self.docker.reset_mock()
        self.docker.side_effect = [
            "123456abcdef lab-nas-failover-quorum failover-etcd",
            json.dumps([{"Type": "bind", "Destination": "/tls", "Source": str(tls or self.tls)}]),
            "", "",
        ]
        return remote.export(self.device["name"], apply, self.catalog, primary_nas=primary_nas)

    def test_primary_nas_mounts_the_canonical_manifest_and_only_checks_tls_presence(self):
        with patch.object(remote, "archive_health", side_effect=[
            {"source_archive_status": "missing"}, {"source_archive_status": "fresh"},
        ]):
            report = self.export(apply=True)
        self.assertNotIn("warnings", report)
        self.assertEqual(report["sources"], [f".onboardrr/platform/{self.filename}"])
        self.assertTrue(report["recovery_coverage"]["failover-quorum"]["local_inputs_present"]["failover-etcd"])
        runs = [call.args for call in self.docker.call_args_list if call.args[0] == "run"]
        self.assertEqual([args[1] for args in runs], ["--rm", "--detach"])
        for args in runs:
            self.assertEqual([arg for arg in args if "dst=/inputs/" in arg], [
                f"type=bind,src={self.compose / self.filename},dst=/inputs/{self.filename},readonly",
            ])
            self.assertNotIn("/tls", str(args))
        self.assertNotIn("private-fixture", str(report))

    def test_aliases_require_an_explicit_primary_nas(self):
        for flag in (False, "true", 1):
            with self.subTest(primary_nas=flag):
                report = self.export(primary_nas=flag)
                self.assertTrue(report["blocked"])
                details = report["recovery_coverage"]["failover-quorum"]
                self.assertEqual(details["missing"], [self.filename])
                self.assertFalse(details["local_inputs_present"]["failover-etcd"])

    def assert_manifest_blocked(self):
        report = self.export(apply=True)
        self.assertTrue(report["blocked"])
        self.assertEqual(report["recovery_coverage"]["failover-quorum"]["missing"], [self.filename])
        self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["ps", "inspect"])

    def test_other_share_is_rejected_even_with_an_identical_manifest(self):
        manifest = self.compose / self.filename
        other = write(self.share / "other" / self.filename, manifest.read_text())
        self.alias.unlink()
        self.alias.symlink_to(other.parent)
        self.assert_manifest_blocked()

    def test_approved_share_cannot_authorize_symlinked_or_public_manifests(self):
        manifest = self.compose / self.filename
        manifest.chmod(0o644)
        self.assert_manifest_blocked()
        manifest.chmod(0o600)
        other = manifest.rename(self.share / "other")
        manifest.symlink_to(other)
        self.assert_manifest_blocked()

    def test_redirected_docker_parent_is_rejected_even_with_the_approved_target(self):
        redirected = self.alias.parent.rename(self.home / "other-docker")
        self.alias.parent.symlink_to(redirected)
        self.assert_manifest_blocked()

    def test_missing_share_blocks_the_export_instead_of_skipping_the_role(self):
        (self.share / "compose").unlink()
        self.assert_manifest_blocked()

    def assert_tls_unavailable(self, source):
        report = self.export(tls=source)
        self.assertNotIn("blocked", report)
        self.assertFalse(report["recovery_coverage"]["failover-quorum"]["local_inputs_present"]["failover-etcd"])
        self.assertIn("failover-etcd", report["warnings"][0])

    def test_quorum_tls_requires_the_exact_directory_and_unredirected_inputs(self):
        alternate = self.tls.parent / "alternate"
        for name in ("server.crt", "server.key"):
            write(alternate / name, "private-fixture")
        self.assert_tls_unavailable(alternate)
        key = self.tls / "server.key"
        key.unlink()
        key.symlink_to(alternate / key.name)
        self.assert_tls_unavailable(self.tls)
        self.tls.rename(self.tls.parent / "old")
        self.tls.symlink_to(alternate)
        self.assert_tls_unavailable(self.tls)

    def test_homes_alias_must_resolve_to_the_operators_home_parent(self):
        homes = self.share / "homes"
        homes.unlink()
        homes.symlink_to(self.share / "elsewhere")
        homes.resolve().mkdir()
        for name in ("server.crt", "server.key"):
            write(self.tls / name, "private-fixture")
        self.assert_tls_unavailable(self.tls)


class StandardUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        destination = self.home / ".config/docker/zerobyte-sources/lab-pi"
        remote.prepare_directory(destination)
        self.archive = destination / "critical.tar"
        self.sources = {"periphery-data": ("volume", "lab-pi_periphery_data"),
                        "periphery-keys": ("bind", str(self.home / ".config/onboardrr/periphery/keys"))}
        self.enterContext(patch.object(remote, "source_mounts", return_value=("image", self.sources)))
        old_script = "fixture exporter"
        self.enterContext(patch.object(remote, "LEGACY_SCRIPT_SHA256", hashlib.sha256(old_script.encode()).hexdigest()))
        self.container = {
            "Id": "a" * 64, "State": {"Running": True}, "HostConfig": {"NetworkMode": "none"},
            "Config": {"Entrypoint": ["/bin/sh"], "Labels": {remote.LABEL: "1" * 64},
                       "Cmd": ["-ec", old_script, "zerobyte-export", *sorted(self.sources)]},
            "Mounts": [
                {"Type": "bind", "Destination": "/export", "Source": str(destination), "RW": True},
                {"Type": "volume", "Destination": "/sources/periphery-data", "Name": "lab-pi_periphery_data", "RW": False},
                {"Type": "bind", "Destination": "/sources/periphery-keys", "Source": self.sources["periphery-keys"][1],
                 "RW": False},
            ],
        }
        self.enterContext(patch.object(remote, "container", return_value=self.container))
        self.docker = self.enterContext(patch.object(remote, "docker"))
        self.enterContext(patch.object(remote, "local_inputs", return_value={}))
        self.catalog = {"openbao-raft": {"projects": {"openbao-raft": "0" * 64}, "services": {}, "assets": {}}}
        stage(self.home, "openbao-raft")
        self.make_archive()

    def make_archive(self, *, timestamp=False, extra=None):
        with tarfile.open(self.archive, "w", format=tarfile.GNU_FORMAT) as tar:
            if timestamp:
                marker = tarfile.TarInfo(".onboardrr/exported-at")
                marker.size = 11
                tar.addfile(marker, io.BytesIO(f"{int(time.time())}\n".encode()))
            for name in self.sources:
                directory = tarfile.TarInfo(name)
                directory.type = tarfile.DIRTYPE
                tar.addfile(directory)
                file = tarfile.TarInfo(name + "/fixture")
                file.size = 512
                tar.addfile(file, io.BytesIO(b"x" * 512))
            for name, contents in (extra or {}).items():
                item = tarfile.TarInfo(name)
                item.size = len(contents)
                tar.addfile(item, io.BytesIO(contents))
        self.archive.chmod(0o600)

    def test_exact_existing_scope_upgrades_once_without_selecting_any_role_files(self):
        def docker(*args, **_kwargs):
            if args[0] == "run":
                self.assertFalse(any(",dst=/inputs/" in item or item.startswith("PLATFORM_FILES=") for item in args))
                self.assertEqual(args[args.index("zerobyte-export") + 1:], tuple(sorted(self.sources)))
                if "--rm" in args:
                    self.make_archive(timestamp=True)
                else:
                    config = self.container["Config"]
                    config["Labels"][remote.LABEL] = args[args.index("--label") + 1].split("=")[1]
                    config["Cmd"][1] = remote.SCRIPT
                    self.container["Mounts"].append({"Destination": "/sources/.onboardrr", "Type": "tmpfs"})
        self.docker.side_effect = docker
        plan = remote.export(DEVICE["name"], False, self.catalog)
        self.assertEqual(plan["coverage_scope"], "standard-only")
        self.assertFalse(plan["recovery_coverage"]["openbao-raft"]["selected_for_export"])
        self.docker.assert_not_called()
        for refreshed in (True, False):
            result = remote.export(DEVICE["name"], True, self.catalog, standard_only=plan["exporter_id"])
            self.assertEqual(result["source_archive_status"], "fresh")
            self.assertEqual(bool(result.get("refreshed")), refreshed)
            self.assertEqual(result["sources"], sorted(self.sources))
        self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["stop", "run", "rm", "run"])

    def test_foreign_stopped_modified_or_replaced_exporters_are_not_upgraded(self):
        for field, key, value in (("State", "Running", False), ("Config", "Labels", {remote.LABEL: "foreign"}),
                                  ("HostConfig", "NetworkMode", "host"),
                                  ("Config", "Cmd", ["-ec", "unknown", "zerobyte-export", *self.sources])):
            with self.subTest(key=key), patch.dict(self.container[field], {key: value}):
                self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        for change in ({"Name": "other_periphery_data"}, {"RW": True}):
            with patch.dict(self.container["Mounts"][1], change):
                self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        with self.assertRaisesRegex(ValueError, "scope changed"):
            remote.export(DEVICE["name"], True, self.catalog, standard_only="b" * 64)
        self.docker.assert_not_called()

    def test_gnu_long_names_are_checked_past_the_truncated_header(self):
        prefix = "periphery-data/" + "a" * 115
        self.make_archive(extra={prefix + f"/file-{i}": b"data" for i in range(85)})
        self.assertEqual(remote.export(DEVICE["name"], False, self.catalog)["coverage_scope"], "standard-only")
        for invalid in (prefix + "/../../other", prefix + "/./entry", prefix + "//entry", "z" * 101 + "/entry"):
            self.make_archive(extra={invalid: b"data"})
            with self.subTest(path=invalid):
                self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])

    def test_conflicting_gnu_long_name_and_short_header_cannot_approve_an_archive(self):
        long_name = b"periphery-data/" + b"x" * 100 + b"\0"
        with tarfile.open(self.archive, "a", format=tarfile.GNU_FORMAT) as tar:
            marker = tarfile.TarInfo("././@LongLink")
            marker.type = tarfile.GNUTYPE_LONGNAME
            marker.size = len(long_name)
            tar.addfile(marker, io.BytesIO(long_name))
            tar.addfile(tarfile.TarInfo("periphery-keys/different"))
        self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        self.docker.assert_not_called()

    def test_archive_review_never_uses_an_unapproved_scope_or_a_partial_scan(self):
        for sources in ([], ["unmanaged", *self.sources]):
            with self.subTest(sources=sources):
                self.assertFalse(remote.managed_hub_copy(DEVICE["name"], self.archive, sources))
        with patch.object(remote, "MAX_ARCHIVE_MEMBERS", 3):
            self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        self.assertTrue(remote.compatible_archive(self.archive, self.sources))
        self.docker.assert_not_called()

    def test_replaced_archive_between_stat_and_open_cannot_authorize_an_upgrade(self):
        replacement = self.archive.with_name("replacement.tar")
        replacement.write_bytes(self.archive.read_bytes())
        replacement.chmod(0o600)
        original_open = Path.open

        def intervene(path, *args, **kwargs):
            if path == self.archive:
                replacement.replace(path)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", intervene):
            self.assertFalse(remote.compatible_archive(self.archive, self.sources))
        self.assertTrue(remote.compatible_archive(self.archive, self.sources))

    def test_role_index_must_describe_the_actual_files_and_remain_covered(self):
        manifest = "compose.openbao-raft.yml"
        roles = {"openbao-raft": {"files": [manifest]}}
        index = ".onboardrr/platform/roles.json"
        path = ".onboardrr/platform/" + manifest
        valid = json.dumps({"openbao-raft": [manifest]}).encode()
        self.make_archive(timestamp=True, extra={index: valid, path: b"content"})
        with tarfile.open(self.archive, mode="a") as tar:
            directory = tarfile.TarInfo(".onboardrr/platform")
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
        self.assertTrue(remote.compatible_archive(self.archive, self.sources, roles=roles))
        for description, extra in (
            ("missing file", {index: valid}),
            ("unknown file", {index: valid, path: b"content", path + ".extra": b"x"}),
            ("foreign role", {index: b'{"unknown":["compose.openbao-raft.yml"]}', path: b"content"}),
            ("invalid role list", {index: b"[]", path: b"content"}),
            ("oversized index", {index: b"x" * 65537, path: b"content"}),
            ("nested file", {index: valid, path + "/extra": b"content"}),
        ):
            with self.subTest(case=description):
                self.make_archive(timestamp=True, extra=extra)
                self.assertFalse(remote.compatible_archive(self.archive, self.sources, roles=roles))

    def test_unsafe_tar_entries_or_concatenated_archives_cannot_be_overwritten(self):
        original = self.archive.read_bytes()
        self.archive.write_bytes(original + original)
        self.assertFalse(remote.compatible_archive(self.archive, self.sources))
        for kind, name, size in (
            (tarfile.SYMTYPE, "periphery-data/file", 0),
            (tarfile.DIRTYPE, "periphery-data/bad", 512),
            (tarfile.GNUTYPE_LONGNAME, "././@LongLink", 8000),
            (tarfile.GNUTYPE_LONGNAME, "././@LongLink", 33),
            (tarfile.DIRTYPE, "periphery-data", 0),
        ):
            with self.subTest(name=name, kind=kind, size=size):
                self.make_archive()
                with tarfile.open(self.archive, mode="a", format=tarfile.GNU_FORMAT) as tar:
                    item = tarfile.TarInfo(name)
                    item.type, item.size = kind, size
                    tar.addfile(item, io.BytesIO(b"x" * size))
                self.assertFalse(remote.compatible_archive(self.archive, self.sources))

    def test_invalid_export_time_cannot_refresh_an_older_archive_or_bypass_ownership(self):
        self.archive.write_bytes(b"incomplete header")
        self.assertEqual(remote.archive_health(self.archive), {"source_archive_status": "unverified"})
        self.make_archive(timestamp=True)
        with self.archive.open("r+b") as stream:
            stream.seek(512)
            stream.write(b"0000000000\n")
        self.assertEqual(remote.archive_health(self.archive)["source_archive_status"], "unverified")
        self.assertFalse(remote.compatible_archive(self.archive, self.sources))
        self.make_archive(timestamp=True)
        self.archive.parent.chmod(0o755)
        self.assertFalse(remote.compatible_archive(self.archive, self.sources))
        with self.assertRaisesRegex(ValueError, "private"):
            remote.prepare_directory(self.archive.parent)
        self.archive.parent.chmod(0o700)
        self.archive.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            remote.archive_health(self.archive)

    def test_redirected_ancestor_cannot_create_directories_outside_the_export_tree(self):
        redirected = self.home / "outside"
        redirected.mkdir()
        alias = self.home / "redirect"
        alias.symlink_to(redirected, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            remote.prepare_directory(alias / "zerobyte-sources" / "lab-pi")
        self.assertEqual(list(redirected.iterdir()), [])

    def test_parent_redirected_while_creating_the_destination_is_rechecked_before_use(self):
        destination = self.archive.parent
        moved = self.home / "moved"
        original_mkdir = Path.mkdir

        def intervene(path, *args, **kwargs):
            original_mkdir(path, *args, **kwargs)
            if path == destination:
                path.parent.rename(moved)
                path.parent.symlink_to(moved, target_is_directory=True)

        with patch.object(Path, "mkdir", intervene), self.assertRaisesRegex(ValueError, "symlinks"):
            remote.prepare_directory(destination)
        self.assertTrue((moved / destination.name / self.archive.name).exists())
        self.docker.assert_not_called()

    def test_empty_role_catalog_cannot_discard_a_previous_platform_export(self):
        self.make_archive(timestamp=True, extra={
            ".onboardrr/platform/roles.json": b'{"openbao-raft":["compose.openbao-raft.yml"]}',
            ".onboardrr/platform/compose.openbao-raft.yml": b"approved",
        })
        previous = self.archive.read_bytes()
        for apply in (False, True):
            with self.subTest(apply=apply):
                result = remote.export(DEVICE["name"], apply, {})
                self.assertTrue(result.get("blocked"))
                self.assertEqual(self.archive.read_bytes(), previous)
        self.docker.assert_not_called()

    def test_full_refresh_rechecks_coverage_after_stopping_the_existing_exporter(self):
        def intervene(*args, **_kwargs):
            if args[0] == "stop":
                self.make_archive(timestamp=True, extra={"other/recovery": b"preserve"})

        self.docker.side_effect = intervene
        for previously_present in (True, False):
            with self.subTest(previously_present=previously_present):
                if not previously_present:
                    self.archive.unlink()
                self.docker.reset_mock()
                with (patch.object(remote, "recovery_files", return_value=({}, {}, [])),
                      self.assertRaisesRegex(ValueError, "archive changed")):
                    remote.export(DEVICE["name"], True, self.catalog)
                self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["stop", "start"])
                self.assertIn(b"preserve", self.archive.read_bytes())

    def test_failed_full_refresh_preserves_the_original_stopped_state(self):
        previous = self.archive.read_bytes()

        def fail(*args, **_kwargs):
            if args[0] == "run":
                raise ValueError("Simulated export failure")

        self.docker.side_effect = fail
        self.container["State"]["Running"] = False
        with (patch.object(remote, "recovery_files", return_value=({}, {}, [])),
              self.assertRaisesRegex(ValueError, "Simulated export failure")):
            remote.export(DEVICE["name"], True, self.catalog)
        self.assertEqual([call.args[:2] for call in self.docker.call_args_list], [("run", "--rm")])
        self.assertEqual(self.archive.read_bytes(), previous)

    def test_full_refresh_operates_on_the_verified_exporter_even_if_its_name_is_reused(self):
        def generate(*args, **_kwargs):
            if args[:2] == ("run", "--rm"):
                self.make_archive(timestamp=True)

        self.docker.side_effect = generate
        with patch.object(remote, "recovery_files", return_value=({}, {}, [])):
            result = remote.export(DEVICE["name"], True, self.catalog)
        self.assertTrue(result["refreshed"])
        lifecycle = [call.args for call in self.docker.call_args_list if call.args[0] in {"stop", "rm"}]
        self.assertEqual(lifecycle, [("stop", self.container["Id"]), ("rm", self.container["Id"])])

    def test_unlabeled_exporter_and_failed_initial_generation_never_start_a_replacement(self):
        with patch.object(remote, "recovery_files", return_value=({}, {}, [])):
            with patch.dict(self.container["Config"], {"Labels": {}}), self.assertRaisesRegex(ValueError, "outside Onboardrr"):
                remote.export(DEVICE["name"], True, self.catalog)
            for fields in ({"Id": None}, {"Id": "a" * 12}, {"State": {"Running": "false"}}):
                with patch.dict(self.container, fields), self.assertRaisesRegex(ValueError, "identity and state"):
                    remote.export(DEVICE["name"], True, self.catalog)
            self.docker.assert_not_called()
            with patch.object(remote, "container", return_value=None), self.assertRaisesRegex(ValueError, "fresh"):
                remote.export(DEVICE["name"], True, self.catalog)
            self.docker.assert_called_once()
            self.assertEqual(self.docker.call_args.args[:2], ("run", "--rm"))

    def test_existing_hub_copy_requires_its_own_managed_archive_mount(self):
        mount = {"Type": "bind", "Destination": "/archive", "Source": str(self.archive.parent), "RW": True}
        hub = {"Config": {"Labels": {"io.onboardrr.zerobyte-pull": "b" * 64}}, "Mounts": [mount]}
        with patch.object(remote, "container", return_value=hub):
            self.assertTrue(remote.managed_hub_copy("lab-pi", self.archive, self.sources))
            mount["Source"] += "-other"
            self.assertFalse(remote.managed_hub_copy("lab-pi", self.archive, self.sources))

    def test_unknown_unsafe_and_previously_covered_archives_are_preserved(self):
        files = {".onboardrr/platform/roles.json": b'{"openbao-raft":["compose.openbao-raft.yml"]}',
                 ".onboardrr/platform/compose.openbao-raft.yml": b"approved"}
        self.make_archive(timestamp=True, extra=files)
        self.assertTrue(remote.compatible_archive(self.archive, self.sources,
                                                 roles={"openbao-raft": {"files": ["compose.openbao-raft.yml"]}}))
        for extra in (files, {"other/data": b"x"}, {"periphery-data/../other": b"x"}):
            self.make_archive(timestamp=True, extra=extra)
            self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
            with patch.object(remote, "recovery_files", return_value=({}, {}, [])):
                self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        self.make_archive()
        self.archive.chmod(0o644)
        self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        self.archive.chmod(0o600)
        self.archive.write_bytes(self.archive.read_bytes()[:512])
        self.assertTrue(remote.export(DEVICE["name"], False, self.catalog)["blocked"])
        self.docker.assert_not_called()

    def test_changed_archive_during_stop_restarts_previous_exporter_without_running_a_new_one(self):
        def stop(*args):
            if args[0] == "stop":
                self.make_archive(extra={"unexpected": b"fixture"})
        self.docker.side_effect = stop
        with self.assertRaisesRegex(ValueError, "archive changed"):
            remote.export(DEVICE["name"], True, self.catalog, standard_only=self.container["Id"])
        self.assertEqual([call.args[0] for call in self.docker.call_args_list], ["stop", "start"])
