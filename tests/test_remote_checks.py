import io
import json
import os
import runpy
import subprocess
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr.ssh import REMOTE


def run_script(script, request):
    stdout = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(request))), redirect_stdout(stdout):
        try:
            runpy.run_path(str(REMOTE / script), run_name="__main__")
        except SystemExit as error:
            if error.code:
                raise
    return json.loads(stdout.getvalue())


class RemoteChecksTest(unittest.TestCase):
    def test_zero_requires_the_shared_beszel_socket_to_be_read_only_for_the_agent(self):
        mounts = "/docker-api baseline /run/docker-monitor/beszel true\n/beszel-agent baseline /run/docker-monitor false"
        for actual, expected in ((mounts, True), (mounts.replace("false", "true"), False), ("", False)):
            with self.subTest(actual=actual), patch("subprocess.check_output", side_effect=[
                "27.1.0", "2.3.4", "first second", "docker-api running healthy\nbeszel-agent running healthy",
                "[]", "local null", actual,
            ]):
                result = run_script("verify.py", {"device": "zero", "projects": ["baseline"], "mounts": []})
                self.assertIs(result["beszel_shared_socket"], expected)

    def test_wifi_probe_reports_the_ssh_route_and_only_active_physical_links(self):
        connections = (
            "eth0:ethernet:connected (externally)\nwlan0:wifi:connected\n"
            "wlan1:wifi:disconnected\ndocker0:bridge:connected"
        )
        addresses = [
            {"ifname": name, "addr_info": [{"local": f"192.0.2.{i}"}]}
            for i, name in enumerate(("eth0", "wlan0", "wlan1", "docker0"), start=10)
        ]
        with (
            patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 54321 192.0.2.10 22"}, clear=True),
            patch("subprocess.check_output", side_effect=[
                '[{"dev":"eth0"}]', connections, json.dumps(addresses), "enabled\n",
            ]) as command,
        ):
            report = run_script("wifi_network.py", {})
        self.assertEqual(command.call_args_list[0].args[0],
                         ("ip", "-j", "route", "get", "192.0.2.1", "from", "192.0.2.10"))
        self.assertEqual(report, {
            "local": "192.0.2.10", "route": "eth0", "radio": "enabled",
            "links": {"eth0": {"type": "ethernet", "addresses": ["192.0.2.10"]},
                      "wlan0": {"type": "wifi", "addresses": ["192.0.2.11"]}},
        })

    def test_komodo_probe_requires_one_unambiguous_core(self):
        for listing in ("a ghcr.io/example/periphery:1", "a org/komodo-core:1\nb org/komodo-core:2"):
            with self.subTest(listing=listing), patch("subprocess.check_output", return_value=listing) as docker:
                report = run_script("komodo_host_ip.py", {"key": "LAB_IP", "address": "192.0.2.10"})
                self.assertEqual(report, {"ready": False})
                docker.assert_called_once()

    def test_komodo_probe_checks_that_core_loaded_the_current_rendered_address(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "core.config.toml"
        destination = "/run/komodo-openbao/rendered"
        setting = f"KOMODO_CONFIG_PATHS=/other,{destination}/core.config.toml"
        request = {"key": "LAB_IP", "address": "192.0.2.10"}
        valid = '[secrets]\nLAB_IP = "192.0.2.10"\nOTHER = "private-fixture"'
        for contents, started, running, env, expected in [
            (valid, "2024", True, [setting], True),
            (valid, "2019", True, [setting], False),
            (valid, "2024", False, [setting], False),
            (valid, "2024", True, [], False),
            (valid.replace(".10", ".11"), "2024", True, [setting], False),
            ("[broken", "2024", True, [setting], False),
        ]:
            with self.subTest(started=started, running=running, env=env, expected=expected):
                path.write_text(contents)
                os.utime(path, (1577836800, 1577836800))  # January 1, 2020 UTC
                core = {
                    "State": {"Running": running, "StartedAt": f"{started}-01-01T00:00:00Z"},
                    "Mounts": [{"Destination": "/unrelated"}, {"Destination": destination, "Source": str(root)}],
                    "Config": {"Env": env},
                }
                with patch("subprocess.check_output", side_effect=[
                    "a example/komodo-core:1@sha256:abcd", json.dumps([core]),
                ]):
                    self.assertEqual(run_script("komodo_host_ip.py", request), {"ready": expected})

    def test_baseline_requires_all_instances_healthy_and_a_complete_inspection(self):
        healthy = "newt running healthy"
        failed = "newt running unhealthy"
        for states, expected in (([failed, healthy], False), ([healthy, failed], False), ([healthy], False),
                                 ([healthy, "newt running none"], True)):
            with self.subTest(states=states), patch("subprocess.check_output", side_effect=[
                "27.1.0", "2.3.4", "first second", "\n".join(states),
            ]):
                result = run_script("verify.py", {"projects": ["baseline"], "mounts": []})
                self.assertEqual(result["projects"]["baseline"], expected)
                self.assertEqual(result["baseline"].get("newt", False), expected)

    @patch.dict(os.environ, {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "tcp://example.invalid:2375"}, clear=True)
    def test_partial_docker_failures_stay_local_and_do_not_validate_another_host(self):
        mount = "/share/docker/komodo/data/lab"
        request = {"device": "lab", "projects": ["baseline"], "mounts": [mount]}
        with patch("subprocess.check_output", side_effect=[
            "nfs4", "27.1.0", "2.3.4", "container", subprocess.TimeoutExpired("docker", 5),
            OSError("private-fixture"), "local null",
        ]) as probe:
            result = run_script("verify.py", request)
        self.assertEqual(result["mounts"], {mount: "nfs4"})
        self.assertFalse(result["projects"]["baseline"])
        self.assertFalse(result["periphery_local"])
        self.assertNotIn("private-fixture", str(result))
        for call in probe.call_args_list[1:]:
            self.assertEqual(call.args[0][0], "docker")
            env = call.kwargs.get("env", os.environ)
            self.assertNotIn("DOCKER_CONTEXT", env)
            self.assertEqual(env["DOCKER_HOST"], "unix:///var/run/docker.sock")

    def test_periphery_storage_checks_configured_destination_and_local_volume_options(self):
        mount = {"Name": "lab_periphery_data", "Type": "volume", "RW": True, "Destination": "/data"}
        default = "/share/docker/komodo/data/lab"
        for root, changes, options, expected in (
            ("/data", {}, "local null", True),
            (None, {"Destination": default}, "local {}", True),
            (None, {}, "local null", False),
            ("/data", {"Destination": "/other"}, "local null", False),
            ("/data", {"Name": "other_periphery_data"}, "local null", False),
            ("/data", {"RW": False}, "local null", False),
            ("/data", {}, 'local {"type":"nfs"}', False),
            ("/", {"Destination": "/"}, "local null", False),
        ):
            attached = json.dumps([{**mount, **changes}])
            if root is not None:
                attached += "\n" + json.dumps(f"PERIPHERY_ROOT_DIRECTORY={root}")
            with self.subTest(root=root, changes=changes, options=options), patch(
                "subprocess.check_output", side_effect=["27.1.0", "2.3.4", attached, options],
            ):
                result = run_script("verify.py", {"device": "lab", "projects": [], "mounts": []})
                self.assertEqual(result["periphery_local"], expected)
                self.assertNotIn("PERIPHERY_ROOT_DIRECTORY", str(result))

    def test_mount_detachment_requires_both_active_and_persistent_checks(self):
        with (patch("pathlib.Path.home", return_value=Path("/home/operator")),
              patch("subprocess.run", side_effect=[
                  subprocess.CompletedProcess([], 1, stderr=b""),
                  subprocess.CompletedProcess([], 0, stderr=b""),
                  subprocess.CompletedProcess([], 1, stderr=b"findmnt error"),
                  subprocess.CompletedProcess([], 1, stderr=b""),
              ]) as command):
            report = run_script("verify.py", {"mount_check_only": True, "include_compose": True,
                                               "mounts": ["/share/docker/data"]})
        self.assertEqual(report["detached"], {"/share/docker/data": False, "/home/operator/.docker/compose": False})
        self.assertEqual(sum("--fstab" in entry.args[0] for entry in command.call_args_list), 2)

    def test_mount_detachment_without_compose_only_checks_recorded_mounts_once(self):
        target = "/share/docker/komodo/data/lab"
        with (
            patch("pathlib.Path.home", side_effect=AssertionError("not requested")),
            patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stderr=b"")) as probe,
        ):
            result = run_script("verify.py", {"mount_check_only": True, "mounts": [target, target]})
        self.assertEqual(result, {"detached": {target: True}})
        self.assertEqual([item.args[0][-1] for item in probe.call_args_list], [target, "--fstab"])

    def test_verification_reports_unhealthy_services_and_the_correct_nas_storage(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        workspace = home / ".docker/compose"
        workspace.parent.mkdir()
        workspace.symlink_to("/share/compose")
        destination = "/share/docker/komodo/data/nas"
        for local in (True, False):
            with self.subTest(local=local):
                mount = {"Type": "bind", "Source": destination} if local else {
                    "Type": "volume", "Name": "komodo_onboardrr-periphery-data"
                }
                outputs = ["27.1.2-qnap8", "2.29.1-qnap2", "healthy-id", "fixture running healthy",
                           "unhealthy-id", "node-exporter running unhealthy",
                           json.dumps([{**mount, "Destination": destination, "RW": True}])]
                proc = (f"//host/compose {workspace.resolve()} cifs rw 0 0\n"
                        f"host:/data {Path(destination).resolve()} nfs4 rw 0 0\n")
                with (patch("pathlib.Path.home", return_value=home),
                      patch("pathlib.Path.read_text", return_value=proc),
                      patch("subprocess.check_output", side_effect=outputs)):
                    result = run_script("verify.py", {"mounts": [], "projects": ["healthy", "baseline"],
                                                      "nas_device": "nas", "local_storage": local})
                self.assertEqual(result["projects"], {"healthy": True, "baseline": False})
                self.assertEqual(result["baseline"], {"node-exporter": False})
                self.assertTrue(result["nas_storage"])
                self.assertTrue(result["nas_shares"])

    def test_preflight_distinguishes_unconfigured_endpoints_from_unreachable_ports(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        (home / ".docker" / "compose").mkdir(parents=True)
        with (patch("pathlib.Path.home", return_value=home),
              patch("pathlib.Path.read_text", return_value='ID=debian\nNAME="ignored"\nVERSION_ID="13"\n'),
              patch("shutil.which", return_value=None),
              patch("socket.create_connection", side_effect=[nullcontext(), OSError("fixture")]) as connect):
            result = run_script("preflight.py", {"goku": ["192.0.2.10", [445, 2049]], "pangolin": [None, [443]]})
        self.assertEqual(result["os"], {"ID": "debian", "VERSION_ID": "13"})
        self.assertEqual(result["services"], {"goku": {"445": True, "2049": False}, "pangolin": None})
        self.assertFalse(result["docker_present"])
        self.assertEqual(connect.call_count, 2)

    def test_pangolin_relay_uses_only_one_private_container_address_and_preserves_http_status(self):
        request = {"method": "POST", "path": "/integration", "headers": {"Authorization": "fixture"}, "data": {"id": 1}}
        with (patch("subprocess.check_output", return_value=b'{"network":{"IPAddress":"8.8.8.8"}}'),
              patch("http.client.HTTPConnection") as connect):
            with self.assertRaises(SystemExit):
                run_script("pangolin_api.py", request)
            connect.assert_not_called()
        for status, body, expected in ((201, b'{"ok":true}', {"ok": True}), (403, b"fixture", None)):
            with self.subTest(status=status):
                networks = b'{"network":{"IPAddress":"172.18.0.20"}}'
                with (patch("subprocess.check_output", return_value=networks),
                      patch("http.client.HTTPConnection") as connect):
                    connection = connect.return_value
                    response = connection.getresponse.return_value
                    response.status = status
                    response.read.return_value = body
                    self.assertEqual(run_script("pangolin_api.py", request), {"status": status, "response": expected})
                    connect.assert_called_once_with("172.18.0.20", 3003, timeout=10)
                    connection.close.assert_called_once()
