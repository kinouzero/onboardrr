"""OpenBao configuration and KV v2 boundaries with an isolated controller."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr import secrets


class OpenBaoBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.request = self.enterContext(patch.object(secrets.JsonService, "request"))
        self.bao = secrets.OpenBao("https://bao.example", "hosts", "fixture-controller")

    def test_invalid_stored_ipv4_never_appears_in_diagnostics(self):
        self.request.return_value = {"data": {"data": {"value": "fixture-private-value"}, "metadata": {"version": 1}}}
        with patch.object(secrets, "configured_openbao", return_value=self.bao), self.assertRaises(ValueError) as error:
            secrets.stored_host_ipv4("lab")
        self.assertNotIn("fixture-private-value", str(error.exception))
        self.assertIn("hosts/lab/IP", str(error.exception))

    def test_host_lookup_rejects_subpaths_before_loading_a_token(self):
        with patch.object(secrets, "configured_openbao", return_value=None) as configured:
            with self.assertRaisesRegex(ValueError, "DNS label"):
                secrets.stored_host_ipv4("lab/nested")
            configured.assert_not_called()

    def test_non_address_values_cannot_be_published_as_integer_encoded_ipv4(self):
        self.request.return_value = {"data": {"data": {"value": "0.0.0.1"}, "metadata": {"version": 1}}}
        for address, nas in ((True, None), (1, None), ("192.0.2.10", False)):
            with self.subTest(address=address, nas=nas), self.assertRaises(ValueError):
                secrets.publish_host_ipv4(self.bao, "lab", address, nas_client=nas)
        self.request.assert_not_called()

    def test_invalid_revision_never_reaches_a_conditional_patch(self):
        for version in (None, True, 0, -1, "1"):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "version"):
                self.bao.patch("lab/IP", {"value": "192.0.2.2"}, version=version)
        self.request.assert_not_called()

    def test_unrecognized_layout_cannot_silently_route_a_delete_to_the_legacy_mount(self):
        with self.assertRaisesRegex(ValueError, "layout|LAYOUT"):
            secrets.OpenBao("https://bao.example", "legacy", "fixture", layout="splti").delete_secret("deployments/goku")
        self.request.assert_not_called()

    def test_invalid_layout_and_mount_do_not_generate_template_paths(self):
        for mount, layout in (("hosts", "split-typo"), ("other/path", "legacy")):
            with self.subTest(mount=mount), self.assertRaises(ValueError):
                secrets.deployment_kv_path(mount, "deployments/periphery/lab", layout=layout)

    def test_missing_and_invalid_kv_fields_never_return_a_partial_credential_pair(self):
        for record in ({"username": "fixture-user"}, {"username": "fixture-user", "token": ""},
                       {"username": "fixture-user", "token": {"nested": "fixture-private"}}):
            self.request.return_value = {"data": {"data": record}}
            with self.subTest(record=record):
                with self.assertRaisesRegex(ValueError, "KV fields") as error:
                    self.bao.read("lab/auth", "username", "token")
                self.assertNotIn("fixture", str(error.exception))

    def test_metadata_versions_only_authorize_updates_to_selected_fields(self):
        self.request.return_value = {"data": {"data": {"enabled": False, "port": 0, "private": "fixture"},
                                               "metadata": {"version": 7}}}
        fields, version = self.bao.fields_with_version("lab/config", "enabled", "port", "missing")
        self.assertEqual(fields, {"enabled": False, "port": 0})
        self.bao.patch("lab/config", {"enabled": True}, version=version)
        request = self.request.call_args
        self.assertEqual(request.args, ("PATCH", "/v1/hosts/data/lab/config"))
        self.assertEqual(request.kwargs["headers"]["Content-Type"], "application/merge-patch+json")
        self.assertEqual(request.kwargs["data"], {"options": {"cas": 7}, "data": {"enabled": True}})

    def test_no_controller_means_no_host_override_or_integration_credentials(self):
        self.assertIsNone(secrets.stored_host_ipv4("lab"))
        self.assertEqual(secrets.integration_credentials("komodo"), ("", ""))
        self.request.assert_not_called()

    def test_unchanged_published_addresses_preserve_the_revision_and_skip_writes(self):
        fields = {"value": "192.0.2.10", "nas_client_ipv4": "192.0.2.20", "other": "untouched"}
        self.request.return_value = {"data": {"data": fields, "metadata": {"version": 2}}}
        secrets.publish_host_ipv4(self.bao, "lab", "192.0.2.10", nas_client="192.0.2.20")
        self.assertEqual([call.args for call in self.request.call_args_list], [("GET", "/v1/hosts/data/lab/IP")])


class ControllerTokenTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "private-token"
        self.path.write_bytes(b"fixture-controller\n")
        self.path.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))
        self.request = self.enterContext(patch.object(secrets.JsonService, "request"))

    def test_token_length_and_character_errors_are_redacted_for_the_selected_service(self):
        self.path.write_bytes(b"x" * 8192)
        self.assertEqual(len(secrets.token_file(self.path)), 8192)
        for data in (b"\n", b"x" * 8193, b"fixture token", b"fixture\ntoken", b"fixture\xff"):
            self.path.write_bytes(data)
            with self.subTest(size=len(data)):
                with self.assertRaisesRegex(ValueError, "Example token file") as error:
                    secrets.token_file(self.path, service="Example")
                self.assertNotIn("fixture", str(error.exception))

    def test_symlinks_nonregular_and_foreign_owned_files_are_never_read(self):
        link = self.root / "link"
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            secrets.token_file(link)
        pipe = self.root / "pipe"
        os.mkfifo(pipe, mode=0o600)
        with self.assertRaisesRegex(ValueError, "private file"):
            secrets.token_file(pipe)
        with patch.object(secrets.os, "geteuid", return_value=-1), self.assertRaisesRegex(ValueError, "private file"):
            secrets.token_file(self.path)

    def test_invalid_controller_configuration_prevents_integration_requests(self):
        os.environ["ONBOARDRR_BAO_URL"] = "https://bao.example"
        with self.assertRaisesRegex(ValueError, "BAO_TOKEN_FILE"):
            secrets.configured_openbao()
        os.environ["ONBOARDRR_BAO_TOKEN_FILE"] = "~/private-token"
        for key, value in (("ONBOARDRR_BAO_LAYOUT", "unknown"), ("ONBOARDRR_BAO_MOUNT", "two/segments")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                secrets.integration_credentials("komodo")
        self.request.assert_not_called()

    def test_newt_requires_its_own_token_and_limits_mounts_even_in_split_mode(self):
        os.environ.update(ONBOARDRR_BAO_URL="https://bao.example", ONBOARDRR_BAO_LAYOUT="split",
                          ONBOARDRR_BAO_TOKEN_FILE="~/private-token")
        with self.assertRaisesRegex(ValueError, "KOMODO_BAO_TOKEN_FILE"):
            secrets.configured_newt_openbao()
        dedicated = self.root / "newt-token"
        dedicated.write_bytes(b"fixture-newt\r\n")
        dedicated.chmod(0o400)
        os.environ["ONBOARDRR_KOMODO_BAO_TOKEN_FILE"] = "~/newt-token"
        with patch.dict(os.environ, {"ONBOARDRR_NEWT_BAO_MOUNT": "hosts"}), self.assertRaisesRegex(ValueError, "mount|MOUNT"):
            secrets.configured_newt_openbao()
        self.request.return_value = {"data": {"data": {"field": "fixture"}}}
        for mount in ("komodo", "services"):
            if mount == "services":
                os.environ["ONBOARDRR_NEWT_BAO_MOUNT"] = "services"
            secrets.configured_newt_openbao().read("newt/lab", "field")
            self.assertEqual(self.request.call_args.args, ("GET", f"/v1/{mount}/data/newt/lab"))
            self.assertEqual(self.request.call_args.kwargs["headers"], {"X-Vault-Token": "fixture-newt"})
