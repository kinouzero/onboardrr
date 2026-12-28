import io
import json
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from onboardrr.goku_retirement import retire_goku_files
from onboardrr.inventory import NAS_PROFILE, PROFILE, Inventory
from onboardrr.periphery import (
    AGENT_ENV,
    COMPOSE,
    LEGACY_AGENT_ENV,
    PERIPHERY_ROOT,
    TEMPLATE,
    GokuPeripheryError,
    goku_periphery,
    has_nas_bind,
    render_files,
    render_reference,
    stage_files,
    stage_goku_files,
    verify_goku_data,
)
from onboardrr.primary_storage import StorageEndpoint
from onboardrr.reconcile import reconcile, verified_staged_resources
from onboardrr.remote import periphery_identity
from onboardrr.runs import Ownership, Resource, ResourceKind, RunStore

REFERENCE_COMPOSE = """services:
  komodo-agent:
    image: ghcr.io/moghtech/komodo-periphery:2.3.4
    environment:
      PERIPHERY_PASSKEYS: ${KOMODO_PASSKEY}
      PERIPHERY_ROOT_DIRECTORY: ${KOMODO_PERIPHERY_ROOT_DIRECTORY}
    labels:
      monitor: ${DOCKER_HOSTNAME}:${NARUTO_IP}:2380
volumes:
  komodo_data:
    driver_opts:
      device: :/docker/komodo/data/${DOCKER_HOSTNAME}
"""

REFERENCE_TEMPLATE = """DOCKER_HOSTNAME='naruto'
DOCKER_API_PORT=2380
{{__HOSTS}}
DOMAIN={{__DOMAIN}}
KOMODO_PERIPHERY_ROOT_DIRECTORY=/share/docker/komodo/data/${DOCKER_HOSTNAME}
{{_KOMODO_SECRETS}}
"""


class PeripheryRenderTest(unittest.TestCase):
    def test_nas_files_are_staged_on_primary_storage_and_only_secondary_has_an_export(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        share = root / "compose"
        share.mkdir()
        script = Path("onboardrr/remote/goku_periphery.sh").read_text()
        script = script.replace("/share/compose", str(share)).replace("/share/docker/komodo/data", str(root / "data"))
        host = StorageEndpoint("keeper.local", "192.168.1.20", "keeper", "operator")
        database = root / "inventory.sqlite3"
        inventory, runs = Inventory(database), RunStore(database)

        def shell(destination, name, action, payload=None):
            self.assertEqual(destination, host)
            result = subprocess.run(["/bin/sh", "-c", script, "--", action, name], input=payload or b"",
                                    capture_output=True, check=True)
            return result.stdout

        def prepare_local(storage, name, address, *, local=False):
            self.assertEqual(storage, host)
            self.assertEqual(local, name == "keeper")
            (root / "data" / name).mkdir(parents=True)
            return "created-directory"

        with (patch("onboardrr.periphery.goku_periphery", side_effect=shell),
              patch("onboardrr.goku_export.ensure_goku_export", side_effect=prepare_local) as prepare):
            for name, address in (("keeper", "192.168.1.20"), ("luffy", "192.168.1.21")):
                with self.subTest(name=name):
                    device = inventory.add(name, name + ".local", "operator", 22, NAS_PROFILE)
                    run_id = runs.open(name)["id"]
                    for step in ("ssh", "nas-prepare", "komodo-registration"):
                        runs.complete_step(run_id, step)
                    export = f"/onboardrr-{name}" if name != "keeper" else None
                    result = stage_goku_files(device, address, host, runs, nfs_export=export)
                    self.assertEqual(result.get("nfs_export"), export)
                    self.assertFalse((share / name / COMPOSE).exists())
                    self.assertEqual(result["files"], [])
                    report = reconcile(device, runs, None, compose_root=None, data_root=None, known_hosts=None,
                                       public_key=None, cifs_source=None, nfs_source=None, apply=True,
                                       goku_host=host, only="goku-files")
                    self.assertEqual(report["next_step"], "linux")
            self.assertEqual(prepare.call_count, 2)
        self.assertTrue((root / "data" / "luffy").is_dir())

    def test_remote_staging_uses_nas_paths_and_preserves_existing_files(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        share = root / "compose"
        share.mkdir()
        (root / "data" / "lab").mkdir(parents=True)
        script = Path("onboardrr/remote/goku_periphery.sh").read_text()
        script = script.replace("/share/compose", str(share)).replace("/share/docker/komodo/data", str(root / "data"))
        database = root / "inventory.sqlite3"
        device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
        runs = RunStore(database)
        run = runs.open("lab")["id"]
        runs.complete_step(run, "ssh")
        runs.complete_step(run, "komodo-registration")

        def shell(host, name, action, payload=None):
            result = subprocess.run(["/bin/sh", "-c", script, "--", action, name], input=payload or b"",
                                    capture_output=True, check=False)
            if result.returncode:
                raise ValueError("Fixture denied the stage.")
            return result.stdout

        with (
            patch("onboardrr.periphery.goku_periphery", side_effect=shell),
            patch("onboardrr.goku_export.ensure_goku_export", side_effect=("created-directory", "ready")) as export,
        ):
            staged = stage_goku_files(device, "192.0.2.8", "goku.local", runs, nfs_export="/onboardrr-lab")
            self.assertEqual(staged["files"], [])
            self.assertFalse((share / "lab").exists())
            self.assertEqual(stage_goku_files(device, "192.0.2.8", "goku.local", runs, nfs_export="/onboardrr-lab"), staged)
            self.assertEqual(staged["nfs_export"], "/onboardrr-lab")
            self.assertEqual(export.call_count, 2)
            export.assert_called_with("goku.local", "lab", "192.0.2.8")
            saved = runs.show(run)
            self.assertEqual(saved["next_step"], "goku-files")
            self.assertIn({"kind": "goku-directory", "reference": "/share/docker/komodo/data/lab",
                           "ownership": "created", "step": "goku-files", "backup_id": None}, saved["resources"])
            self.assertEqual(len(saved["resources"]), 1)
            (share / "lab").mkdir()
            legacy = share / "lab" / TEMPLATE
            legacy.write_text("operator edit")
            export.side_effect = None
            export.return_value = "ready"
            stage_goku_files(device, "192.0.2.8", "goku.local", runs, nfs_export="/onboardrr-lab")
            self.assertEqual(legacy.read_text(), "operator edit")

    def test_staged_files_retire_by_digest_without_removing_other_files(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reference, share = root / "reference", root / "share"
        reference.mkdir()
        share.mkdir()
        (reference / COMPOSE).write_text(REFERENCE_COMPOSE)
        (reference / TEMPLATE).write_text(REFERENCE_TEMPLATE)
        database = root / "inventory.sqlite3"
        device = Inventory(database).add("lab", "192.0.2.8", "operator", 22, PROFILE)
        runs = RunStore(database)
        run = runs.open("lab")["id"]
        for step in ("ssh", "komodo-registration"):
            runs.complete_step(run, step)
        stage_files(device, "192.0.2.8", reference, share, runs)
        stage_files(device, "192.0.2.8", reference, share, runs)
        records = runs.show(run)["resources"]
        self.assertEqual(len(records), 2)
        self.assertTrue(all(item.get("content_sha256") and item["ownership"] == "created" for item in records))
        target = share / "lab"
        unrelated = target / ".env"
        unrelated.write_text("DOCKER_HOSTNAME=lab\n")
        rendered = (target / TEMPLATE).read_bytes()

        def retire(apply=False):
            return retire_goku_files(database, device, None, compose_root=share, known_hosts=None,
                                     public_key=Path("operator.pub"), apply=apply)["files"]

        self.assertEqual([item["status"] for item in retire()], ["eligible", "eligible"])
        with (
            patch("onboardrr.goku_retirement.ensure_stacks_detached") as detached,
            patch("onboardrr.goku_retirement.check_host_mounts", return_value=True),
        ):
            (target / TEMPLATE).write_bytes(rendered + b"# local edit\n")
            self.assertEqual([item["status"] for item in retire(True)], ["eligible", "changed"])
            detached.assert_not_called()
            (target / TEMPLATE).unlink()
            (target / TEMPLATE).symlink_to(unrelated)
            self.assertEqual([item["status"] for item in retire(True)], ["eligible", "changed"])
            detached.assert_not_called()
            (target / TEMPLATE).unlink()
            (target / TEMPLATE).write_bytes(rendered)
            self.assertEqual([item["status"] for item in retire(True)], ["removed", "removed"])
            self.assertEqual([item["status"] for item in retire(True)], ["absent", "absent"])
        self.assertEqual(unrelated.read_text(), "DOCKER_HOSTNAME=lab\n")
        self.assertTrue(target.is_dir())

    def test_staging_does_not_claim_existing_files_and_legacy_records_remain_unverified(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        share = root / "share"
        share.mkdir()
        (root / COMPOSE).write_text(REFERENCE_COMPOSE)
        (root / TEMPLATE).write_text(REFERENCE_TEMPLATE)
        database = root / "inventory.sqlite3"
        device = Inventory(database).add("lab", "192.0.2.8", "operator", 22, PROFILE)
        runs = RunStore(database)
        run = runs.open("lab")["id"]
        for step in ("ssh", "komodo-registration"):
            runs.complete_step(run, step)
        render_files(device, "192.0.2.8", root, share / "lab")
        stage_files(device, "192.0.2.8", root, share, runs)
        self.assertEqual(runs.show(run)["resources"], [])
        runs.record_resource(run, "goku-files", Resource(
            ResourceKind.GOKU_FILE, f"/share/compose/lab/{COMPOSE}", Ownership.CREATED,
        ))
        report = retire_goku_files(database, device, None, compose_root=share, known_hosts=None,
                                  public_key=None, apply=True)
        self.assertEqual(report["files"][0]["status"], "unverified")
        self.assertTrue((share / "lab" / COMPOSE).is_file())

    def test_changes_identity_and_monitoring_variable_and_preserves_secret_markers(self):
        result = render_reference("ichigo", "192.0.2.9", REFERENCE_COMPOSE, REFERENCE_TEMPLATE)
        self.assertIn("${DOCKER_HOST_IP}", result[COMPOSE])
        self.assertNotIn("${NARUTO_IP}", result[COMPOSE])
        self.assertIn("HOSTNAME='ichigo'\nDOCKER_HOST_IP='192.0.2.9'", result[TEMPLATE])
        self.assertIn("{{_KOMODO_SECRETS}}", result[TEMPLATE])
        self.assertIn("/share/docker/komodo/data/${HOSTNAME}", result[TEMPLATE])
        self.assertNotIn("DOCKER_HOSTNAME", result[COMPOSE] + result[TEMPLATE])

    def test_rejects_expanded_credentials_and_non_ipv4_addresses(self):
        with self.assertRaisesRegex(ValueError, "unexpanded"):
            render_reference("lab", "192.0.2.8", REFERENCE_COMPOSE,
                             REFERENCE_TEMPLATE + "KOMODO_PASSKEY=fixture\n")
        with self.assertRaises(ValueError):
            render_reference("lab", "2001:db8::1", REFERENCE_COMPOSE, REFERENCE_TEMPLATE)

    def test_safe_rerun_and_rejection_of_conflicting_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / COMPOSE).write_text(REFERENCE_COMPOSE)
            (root / TEMPLATE).write_text(REFERENCE_TEMPLATE)
            destination = root / "out"
            first = render_files({"name": "lab"}, "192.0.2.8", root, destination)
            self.assertEqual(first, render_files({"name": "lab"}, "192.0.2.8", root, destination))
            self.assertEqual((destination / TEMPLATE).stat().st_mode & 0o077, 0)
            with self.assertRaisesRegex(ValueError, "different template.env"):
                render_files({"name": "lab"}, "192.0.2.9", root, destination)
            self.assertIn("192.0.2.8", (destination / TEMPLATE).read_text())

    def test_can_render_a_dedicated_export_without_changing_the_container_path(self):
        result = render_reference(
            "lab", "192.0.2.8", REFERENCE_COMPOSE, REFERENCE_TEMPLATE, nfs_export="/onboardrr-lab",
        )
        self.assertIn("device: :/onboardrr-lab", result[COMPOSE])
        self.assertIn("/share/docker/komodo/data/${HOSTNAME}", result[TEMPLATE])
        with self.assertRaisesRegex(ValueError, "absolute NFS"):
            render_reference("lab", "192.0.2.8", REFERENCE_COMPOSE, REFERENCE_TEMPLATE, nfs_export="/lab/../other")

    def test_secret_assignments_with_dotenv_spacing_are_rejected_before_render_and_reconcile(self):
        files = render_reference("lab", "192.0.2.8", REFERENCE_COMPOSE, REFERENCE_TEMPLATE)
        for setting in ("KOMODO_PASSKEY = fixture", "  export PERIPHERY_PRIVATE_KEY\t=fixture"):
            with self.subTest(setting=setting, stage="render"), self.assertRaisesRegex(ValueError, "unexpanded"):
                render_reference("lab", "192.0.2.8", REFERENCE_COMPOSE, REFERENCE_TEMPLATE + setting)
            with self.subTest(setting=setting, stage="reconcile"), self.assertRaisesRegex(ValueError, "unexpanded"):
                verified_staged_resources("lab", {**files, TEMPLATE: files[TEMPLATE] + setting})

    def test_primary_nas_render_converts_only_the_periphery_nfs_volume_and_keeps_agent_secrets_external(self):
        reference = yaml.safe_load(REFERENCE_COMPOSE.replace("${NARUTO_IP}", "${HOST_IP}"))
        agent = reference["services"]["komodo-agent"]
        del agent["environment"]["PERIPHERY_PASSKEYS"]
        agent["env_file"] = [LEGACY_AGENT_ENV]
        mount = {"type": "volume", "source": "komodo_data", "target": PERIPHERY_ROOT}
        agent["volumes"] = [mount, "/var/run/docker.sock:/var/run/docker.sock"]
        reference["volumes"]["komodo_data"]["driver_opts"]["type"] = "nfs"
        for extra in ({}, {"other": {}}):
            config = {**reference, "volumes": {**reference["volumes"], **extra}}
            files = render_reference("keeper", "192.0.2.8", yaml.safe_dump(config), REFERENCE_TEMPLATE, nas=True)
            result = yaml.safe_load(files[COMPOSE])
            self.assertEqual(result.get("volumes", {}), extra)
            service = result["services"]["komodo-agent"]
            self.assertEqual(service["env_file"], [AGENT_ENV])
            self.assertIn("${DOCKER_HOST_IP}", service["labels"]["monitor"])
            self.assertEqual(service["volumes"], [
                {"type": "bind", "source": PERIPHERY_ROOT, "target": PERIPHERY_ROOT,
                 "bind": {"create_host_path": False}},
                "/var/run/docker.sock:/var/run/docker.sock",
            ])
            verified_staged_resources("keeper", files, nas=True)
        agent["volumes"].append(mount)
        with self.assertRaisesRegex(ValueError, "expected Periphery volume"):
            render_reference("keeper", "192.0.2.8", yaml.safe_dump(reference), REFERENCE_TEMPLATE, nas=True)
        self.assertFalse(has_nas_bind(REFERENCE_COMPOSE))
        self.assertFalse(has_nas_bind("services: ["))

    def test_rejects_mismatched_identity_or_template_before_output(self):
        for compose, template, reason in (
            (REFERENCE_COMPOSE.replace("${KOMODO_PASSKEY}", "unset"), REFERENCE_TEMPLATE, "expected Periphery"),
            (REFERENCE_COMPOSE, REFERENCE_TEMPLATE + "HOSTNAME=foreign\n", "exactly one"),
            (REFERENCE_COMPOSE, REFERENCE_TEMPLATE + "DOCKER_HOST_IP=192.0.2.1\n", "exactly one"),
            (REFERENCE_COMPOSE.replace(":/docker", ":/other"), REFERENCE_TEMPLATE, "one Periphery NFS"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                render_reference("lab", "192.0.2.8", compose, template, nfs_export="/onboardrr-lab")

    def test_staging_waits_for_registration_and_never_follows_the_device_directory_symlink(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = root / "inventory.sqlite3"
        device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
        runs = RunStore(database)
        share, other = root / "share", root / "other"
        share.mkdir()
        other.mkdir()
        (share / "lab").symlink_to(other, target_is_directory=True)
        (root / COMPOSE).write_text(REFERENCE_COMPOSE)
        (root / TEMPLATE).write_text(REFERENCE_TEMPLATE)
        with self.assertRaisesRegex(ValueError, "share root"):
            stage_files(device, "192.0.2.8", root, root / COMPOSE, runs)
        with self.assertRaisesRegex(ValueError, "Komodo registration"):
            stage_files(device, "192.0.2.8", root, share, runs)
        with self.assertRaisesRegex(ValueError, "Komodo registration"):
            stage_goku_files(device, "192.0.2.8", "keeper.local", runs)
        run_id = runs.open("lab")["id"]
        for step in ("ssh", "komodo-registration"):
            runs.complete_step(run_id, step)
        with self.assertRaisesRegex(ValueError, "real directory"):
            stage_files(device, "192.0.2.8", root, share, runs)
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(runs.show(run_id)["resources"], [])

    def test_failed_storage_check_can_resume_without_claiming_an_existing_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database = root / "inventory.sqlite3"
        device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
        runs = RunStore(database)
        run_id = runs.open("lab")["id"]
        for step in ("ssh", "komodo-registration"):
            runs.complete_step(run_id, step)
        endpoint = StorageEndpoint("keeper.local", "192.168.1.20", "keeper", "operator", 2222)

        def check():
            return reconcile(device, runs, None, compose_root=None, data_root=None, known_hosts=None, public_key=None,
                             cifs_source=None, nfs_source=None, goku_host=endpoint, apply=True, only="goku-files")

        replies = [subprocess.CompletedProcess([], code, stdout=b"", stderr=b"sensitive") for code in (11, 0)]
        with patch("onboardrr.periphery.subprocess.run", side_effect=replies) as ssh:
            failed = check()
            self.assertEqual(failed["status"], "incomplete")
            self.assertIn("NFS export", failed["blockers"][0])
            self.assertEqual(runs.show(run_id)["resources"], [])
            self.assertEqual(check()["next_step"], "linux")
            command = ssh.call_args.args[0]
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertEqual(command[-6:-1], ["-p", "2222", "-l", "operator", "keeper.local"])
        resource, = runs.show(run_id)["resources"]
        self.assertEqual(resource["ownership"], "reused")

    def test_goku_errors_identify_the_missing_resource_without_exposing_ssh_output(self):
        with patch("onboardrr.periphery.subprocess.run") as ssh:
            with self.assertRaisesRegex(ValueError, "device name"):
                verify_goku_data("keeper.local", "../lab")
            ssh.assert_not_called()
            for code, action, reason in ((11, "verify-local-data", "primary storage NAS"),
                                         (12, "verify", "Stage both"), (255, "verify", "share access")):
                ssh.return_value = subprocess.CompletedProcess([], code, stderr=b"sensitive")
                with self.subTest(code=code), self.assertRaisesRegex(GokuPeripheryError, reason) as error:
                    goku_periphery("keeper.local", "lab", action)
                self.assertNotIn("sensitive", str(error.exception))
            ssh.side_effect = subprocess.TimeoutExpired("ssh", 35)
            with self.assertRaisesRegex(GokuPeripheryError, "over SSH"):
                verify_goku_data("keeper.local", "lab", local=True)


class PeripheryIdentityTest(unittest.TestCase):
    def setUp(self):
        self.container = {
            "Id": "fixture-id", "State": {"Running": True},
            "Config": {"Image": "ghcr.io/moghtech/komodo-periphery:2.3.4", "Env": [
                "PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key",
                "PERIPHERY_PASSKEYS=previous, current", "PERIPHERY_CONNECT_AS=lab", "PERIPHERY_SERVER_ENABLED=false",
            ]},
        }
        self.command = self.enterContext(patch("subprocess.check_output"))

    def probe(self, **request):
        with patch("sys.stdin", io.StringIO(json.dumps(request))), patch("sys.stdout", new_callable=io.StringIO) as out:
            runpy.run_path(periphery_identity.__file__, run_name="__main__")
        return json.loads(out.getvalue())

    def test_nas_text_addresses_and_rotated_passkey_return_only_the_public_key(self):
        addresses = "    inet 192.0.2.9/24 scope global eth0\n    inet6 2001:db8::1/64 scope global\n"
        for target in ("192.0.2.9", "2001:db8:0::1"):
            self.command.side_effect = [addresses, json.dumps([self.container]), b"public-key"]
            self.assertEqual(self.probe(nas=True, address=target, passkey="current"), {"public_key": "cHVibGljLWtleQ=="})
            self.assertEqual(self.command.call_args.args[0], [
                "docker", "exec", "fixture-id", "openssl", "pkey", "-in", "/config/keys/periphery.key",
                "-pubout", "-outform", "DER",
            ])
        self.command.reset_mock()
        self.command.side_effect = [addresses]
        self.assertIn("does not match", self.probe(nas=True, address="192.0.2.90", passkey="current")["error"])
        self.assertEqual(self.command.call_count, 1)

    def test_outbound_identity_requires_matching_agent_and_disabled_inbound_server(self):
        self.command.side_effect = [json.dumps([self.container]), b"public-key"]
        self.assertEqual(self.probe(outbound="lab"), {"public_key": "cHVibGljLWtleQ=="})
        for name in ("other", "lab"):
            if name == "lab":
                self.container["Config"]["Env"][-1] = "PERIPHERY_SERVER_ENABLED=true"
            self.command.side_effect = [json.dumps([self.container])]
            self.assertIn("outbound settings", self.probe(outbound=name)["error"])

    def test_untrusted_or_unavailable_container_fails_before_public_key_extraction(self):
        cases = [
            {"State": {"Running": False}},
            {"Config": {**self.container["Config"], "Image": "other:1"}},
            {"Config": {**self.container["Config"], "Env": [
                "PERIPHERY_PRIVATE_KEY=file:/config/../outside", "PERIPHERY_PASSKEYS=current"]}},
        ]
        for response in [*(json.dumps([{**self.container, **case}]) for case in cases),
                         subprocess.CalledProcessError(1, ["docker"], stderr=b"private diagnostics")]:
            self.command.reset_mock()
            self.command.side_effect = [response]
            result = self.probe(passkey="current")
            self.assertIn("Could not verify", result["error"])
            self.assertNotIn("private diagnostics", result["error"])
            self.assertEqual(self.command.call_count, 1)

    def test_linux_probe_never_extracts_a_key_when_inbound_credentials_are_missing(self):
        interfaces = [{"ifname": "eth0"}, {"ifname": "wlan0", "addr_info": [{"local": "192.0.2.9"}]}]
        self.command.side_effect = [json.dumps(interfaces), json.dumps([self.container])]
        result = self.probe(address="192.0.2.9")
        self.assertIn("Could not verify", result["error"])
        self.assertEqual(self.command.call_count, 2)
