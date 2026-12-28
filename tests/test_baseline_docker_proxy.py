import http.client
import ipaddress
import json
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

import yaml

from onboardrr.baseline import SERVICES, docker_proxy_clients, harden_periphery
from onboardrr.compose_templates import (
    COMPOSE_TEMPLATES,
    core_periphery_template,
    load_template,
    periphery_template,
)
from onboardrr.platform_stacks import stack_payload
from onboardrr.remote.platform_stack import BASELINE_SERVICES, docker_socket_group
from provisioning.templates.compose import docker_monitor_proxy as proxy


class BaselineDockerProxyTest(unittest.TestCase):
    def test_monitoring_alone_has_a_private_proxy_and_no_raw_socket_in_beszel(self):
        model = load_template("baseline")
        model["services"] = {name: model["services"][name] for name in SERVICES["monitoring"]}
        request = stack_payload(model, "baseline", "lab", False)
        services = yaml.safe_load(request["compose"])["services"]
        self.assertTrue(set(services) <= BASELINE_SERVICES)
        self.assertNotIn("docker-api", services)
        self.assertIn("DOCKER_SOCKET_GID", request["required"])
        self.assertNotIn("KUMA_DOCKER_ALLOWED_IPS", request["required"])
        agent = services["beszel-agent"]
        self.assertNotIn("/var/run/docker.sock", str(agent))
        self.assertEqual(agent["environment"]["DOCKER_HOST"], "unix:///run/beszel/docker.sock")
        self.assertIn("beszel_socket:/run/beszel:ro", agent["volumes"])
        self.assertEqual(agent["depends_on"]["beszel-proxy"]["condition"], "service_healthy")
        sidecar = services["beszel-proxy"]
        self.assertEqual(sidecar["network_mode"], "none")
        self.assertNotIn("ports", sidecar)
        self.assertEqual(sidecar["environment"], {"BESZEL_DOCKER_PROXY": "1"})
        self.assertEqual(sidecar["command"][-1], (COMPOSE_TEMPLATES / "docker_monitor_proxy.py").read_text())
        self.assertEqual(sidecar["cap_drop"], ["ALL"])
        self.assertTrue(sidecar["read_only"])
        self.assertEqual(model["volumes"]["beszel_socket"]["driver_opts"]["type"], "tmpfs")

    def test_periphery_keeps_local_control_with_read_only_host_binds_in_both_modes(self):
        for project in (periphery_template(), core_periphery_template("2.4.0")):
            agent = project["services"]["komodo-agent"]
            self.assertNotIn("beszel_socket", project["volumes"])
            self.assertIn("no-new-privileges:true", agent["security_opt"])
            self.assertIn("NET_RAW", agent["cap_drop"])
            self.assertFalse(any("/proc" in str(mount) for mount in agent["volumes"]))
            socket_mount, = [mount for mount in agent["volumes"] if isinstance(mount, dict)
                             and mount.get("target") == "/var/run/docker.sock"]
            self.assertEqual(socket_mount["source"], "/var/run/docker.sock")
            self.assertTrue(socket_mount["read_only"])
            self.assertFalse(socket_mount["bind"]["create_host_path"])
            if "PERIPHERY_PRIVATE_KEY" in agent["environment"]:
                self.assertIn("${PERIPHERY_KEYS_DIR}:/config/keys:ro", agent["volumes"])

    def test_imported_periphery_binds_are_hardened_without_changing_its_data_mount(self):
        data = {"type": "volume", "source": "local_data", "target": "/data"}
        agent = {"volumes": [dict(data), "/srv/keys:/config/keys", "/var/run/docker.sock:/var/run/docker.sock",
                             "/proc:/proc"]}
        harden_periphery(agent)
        harden_periphery(agent)
        self.assertEqual(agent["volumes"][0], data)
        self.assertEqual(agent["volumes"][1], "/srv/keys:/config/keys:ro")
        self.assertTrue(agent["volumes"][2]["read_only"])
        self.assertEqual(len(agent["volumes"]), 3)
        self.assertEqual(agent["security_opt"], ["no-new-privileges:true"])

    def test_imported_procfs_bind_is_removed_without_touching_other_bind_destinations(self):
        for proc in ("/proc:/proc:ro", {"type": "bind", "source": "/proc", "target": "/proc", "read_only": True}):
            with self.subTest(proc=proc):
                agent = {"volumes": [proc, "/data:/data", "/proc/cpuinfo:/cpuinfo:ro"]}
                harden_periphery(agent)
                self.assertEqual(agent["volumes"], ["/data:/data", "/proc/cpuinfo:/cpuinfo:ro"])

    def test_baseline_transports_the_bundled_filter_without_a_second_file_on_target(self):
        with patch.dict(os.environ, {"ONBOARDRR_COMPOSE_TEMPLATES_DIR": str(COMPOSE_TEMPLATES)}):
            model = load_template("baseline")
        model["services"] = {"docker-api": model["services"]["docker-api"]}
        request = stack_payload(model, "baseline", "lab", False)
        proxy = yaml.safe_load(request["compose"])["services"]["docker-api"]
        source = (COMPOSE_TEMPLATES / "docker_monitor_proxy.py").read_text()
        self.assertEqual(proxy["command"], ["python", "-I", "-B", "-c", source])
        compile(source, "docker_monitor_proxy.py", "exec")
        self.assertEqual(proxy["user"], "65534:65534")
        self.assertTrue(proxy["read_only"])
        self.assertTrue(proxy["volumes"][0]["read_only"])
        self.assertFalse(proxy["volumes"][0]["bind"]["create_host_path"])
        self.assertEqual(proxy["environment"]["GLANCES_DOCKER_CLIENT_IP"],
                         "${HOST_IP:?Set the LAN address of the host}")
        self.assertTrue({"AUTOKUMA_DOCKER_CLIENT_IPS", "KUMA_DOCKER_ALLOWED_IPS", "DOCKER_SOCKET_GID"}
                        <= set(request["required"]))

    def test_proxy_clients_require_both_configured_private_ipv4_addresses(self):
        for invalid in (None, "8.8.8.8", "::1", "192.168.1.0/24"):
            with (
                self.subTest(invalid=invalid),
                patch("onboardrr.baseline.stored_host_ipv4", side_effect=["10.20.30.10", invalid]),
                self.assertRaisesRegex(ValueError, "hosts/goku/IP"),
            ):
                docker_proxy_clients()

    def test_socket_group_requires_a_unix_socket_without_opening_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "docker.sock"
            with self.assertRaisesRegex(ValueError, "requires a Unix socket"):
                docker_socket_group(path)
            path.touch()
            with self.assertRaisesRegex(ValueError, "requires a Unix socket"):
                docker_socket_group(path)
            path.unlink()
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(path))
                self.assertEqual(docker_socket_group(path), str(path.stat().st_gid))


class MonitoringFilterTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        path = str(directory / "proxy.sock")
        self.unix = self.serve(proxy.BeszelServer(path, "unused"))
        self.client = proxy.DockerConnection(path)
        self.addCleanup(self.client.close)
        self.engine = self.enterContext(patch.object(proxy, "DockerConnection")).return_value
        self.reply = self.engine.getresponse.return_value
        self.reply.status = 200

    def serve(self, server):
        self.enterContext(server)
        worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def get(self, path, data):
        self.reply.read.return_value = json.dumps(data).encode()
        self.client.request("GET", path)
        response = self.client.getresponse()
        self.assertEqual(response.status, 200)
        self.engine.request.assert_called_with("GET", path)
        return json.loads(response.read())

    def test_unix_filter_limits_metadata_and_preserves_metrics(self):
        source = {
            "Id": "a" * 64, "Names": ["/app"], "Image": "test:1", "Command": "sensitive",
            "Labels": {"com.docker.compose.project": "lab", "private": "sensitive"},
            "Health": {"Status": "healthy", "Log": ["sensitive"]},
            "Ports": [{"PublicPort": 443, "IP": "127.0.0.1", "PrivatePort": 8443}],
        }
        for path in ("/containers/json", "/containers/json?all=1"):
            item, = self.get(path, [source])
            self.assertNotIn("sensitive", str(item))
            self.assertEqual(item["Labels"], {"com.docker.compose.project": "lab"})
            self.assertEqual(item["Health"], {"Status": "healthy"})
            self.assertEqual(item["Ports"], [{"IP": "127.0.0.1", "PublicPort": 443}])
        self.assertEqual(self.get("/version", {"Version": "29", "Components": []}), {"Version": "29"})
        self.assertEqual(self.get("/info", {"NCPU": 4, "Name": "sensitive"}), {"NCPU": 4})
        metrics = {"cpu_stats": {}, "networks": {}, "read": "now", "memory_stats": {}}
        self.assertEqual(self.get("/containers/aaaaaaaaaaaa/stats?stream=0&one-shot=1",
                                  {**metrics, "private": "sensitive"}), metrics)

    def test_unix_filter_rejects_unneeded_reads_and_writes_before_the_engine(self):
        for method, path in (("GET", "/containers/aaaaaaaaaaaa/json"), ("GET", "/containers/aaaaaaaaaaaa/logs"),
                             ("GET", "/containers/aaaaaaaaaaaa/stats?stream=1"),
                             ("GET", "/containers/aaaaaaaaaaaa/stats?stream=0&one-shot=1&stream=1"),
                             ("GET", "/containers/json?filters=anything"), ("HEAD", "/_ping"),
                             ("POST", "/containers/create"), ("DELETE", "/containers/aaaaaaaaaaaa")):
            with self.subTest(method=method, path=path):
                self.client.request(method, path)
                response = self.client.getresponse()
                self.assertIn(response.status, {404, 501})
                response.read()
        self.engine.request.assert_not_called()

    def test_beszel_routes_and_metadata_stay_off_the_existing_lan_listener(self):
        local = ipaddress.IPv4Address("127.0.0.1")
        server = self.serve(proxy.ProxyServer(("127.0.0.1", 0), {local}, "unused", glances_client=local))
        self.assertFalse(server.verify_request(None, ("192.0.2.1", 80)))
        client = http.client.HTTPConnection(*server.server_address, timeout=2)
        self.addCleanup(client.close)
        for path in ("/containers/json?all=1", "/containers/aaaaaaaaaaaa/stats?stream=0&one-shot=1"):
            client.request("GET", path)
            response = client.getresponse()
            self.assertEqual(response.status, 404)
            response.read()
        self.engine.request.assert_not_called()
        self.reply.read.return_value = b'[{"Names":["/demo"],"Labels":{"private":"sensitive"}}]'
        client.request("GET", "/containers/json")
        self.assertEqual(json.loads(client.getresponse().read()), [{"Names": ["/demo"]}])

    def test_proxy_restart_never_replaces_regular_files_or_links(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        file = folder / "existing"
        file.write_text("unchanged")
        link = folder / "link"
        link.symlink_to(file)
        for path in (file, link):
            with self.assertRaisesRegex(ValueError, "Unexpected entry"):
                proxy.BeszelServer(str(path), "unused")
        self.assertTrue(link.is_symlink())
        self.assertEqual(file.read_text(), "unchanged")
