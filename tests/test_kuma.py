import unittest
from unittest.mock import patch

from onboardrr.http_json import HttpStatusError
from onboardrr.kuma import kuma_tcp_values


class KumaTcpValuesTest(unittest.TestCase):
    @patch("onboardrr.kuma.configured_openbao")
    def test_missing_port_uses_the_default_but_permission_errors_are_not_ignored(self, openbao):
        device = {"name": "lab", "host": "192.0.2.10"}
        openbao.return_value.read.side_effect = [
            HttpStatusError("OpenBao", "read", 404), HttpStatusError("OpenBao", "read", 403),
        ]
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(kuma_tcp_values(device)["DOCKER_API_PORT"], "2380")
            with self.assertRaisesRegex(HttpStatusError, "403"):
                kuma_tcp_values(device)

    @patch("onboardrr.kuma.configured_openbao")
    def test_explicit_port_override_uses_the_inventory_address_without_loading_the_vault(self, openbao):
        with patch.dict("os.environ", {"ONBOARDRR_DOCKER_API_PORT": "02375"}):
            self.assertEqual(kuma_tcp_values({"name": "lab", "host": "192.0.2.10"}),
                             {"HOST_IP": "192.0.2.10", "DOCKER_API_PORT": "2375"})
        openbao.assert_not_called()

    @patch("onboardrr.kuma.configured_openbao")
    def test_configured_port_and_ipv4(self, openbao):
        openbao.return_value.read.return_value = ("2380",)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                kuma_tcp_values({"name": "lab", "host": "192.0.2.10"}),
                {"HOST_IP": "192.0.2.10", "DOCKER_API_PORT": "2380"},
            )
        openbao.return_value.read.assert_called_once_with("docker/API_PORT", "value")

    def test_invalid_port_is_rejected(self):
        with (patch.dict("os.environ", {"ONBOARDRR_DOCKER_API_PORT": "65536"}),
              self.assertRaisesRegex(ValueError, "Docker API port")):
            kuma_tcp_values({"name": "lab", "host": "192.0.2.10"})
