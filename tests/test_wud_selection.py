"""Verify WUD selection and credential handling without making requests."""

import base64
import json
import os
import unittest
from unittest.mock import patch

from onboardrr import stack_update
from onboardrr.deployment_images import watched_tags
from onboardrr.http_json import HttpStatusError
from onboardrr.results import command_failed


class WudOriginTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.bao = self.enterContext(patch.object(stack_update, "configured_openbao")).return_value
        self.token = self.enterContext(patch.object(stack_update, "integration_credentials", return_value=("fixture",)))
        self.record = {"url": "https://wud.example.org"}
        self.bao.fields_with_version.return_value = (self.record, 1)

    def test_environment_token_follows_its_configured_origin_only(self):
        os.environ.update(ONBOARDRR_WUD_URL="https://monitor.example.org", ONBOARDRR_WUD_TOKEN="override")
        for override in ("https://monitor.example.org:8443", "https://monitor.example.org:0",
                         "https://other.example.org", self.record["url"]):
            with self.subTest(override=override):
                self.assertEqual(stack_update.configured_wud(override)[1], {})
        self.assertEqual(stack_update.configured_wud("https://monitor.example.org:443")[1],
                         {"Authorization": "Bearer override"})
        del os.environ["ONBOARDRR_WUD_URL"]
        self.assertEqual(stack_update.configured_wud()[1], {"Authorization": "Bearer override"})
        self.assertEqual(stack_update.configured_wud("https://other.example.org")[1], {})
        self.token.assert_not_called()

    def test_cli_only_origin_is_anonymous_even_with_a_token_in_the_environment(self):
        self.bao.fields_with_version.side_effect = HttpStatusError("OpenBao", "read", 404)
        os.environ["ONBOARDRR_WUD_TOKEN"] = "override"
        self.assertEqual(stack_update.configured_wud(), (None, {}))
        service, headers = stack_update.configured_wud("https://other.example.org")
        self.assertEqual(service.host, "other.example.org")
        self.assertEqual(headers, {})
        self.token.assert_not_called()

    def test_openbao_credentials_are_scoped_to_the_vault_origin(self):
        os.environ["ONBOARDRR_WUD_URL"] = "https://alternate.example.org"
        self.assertEqual(stack_update.configured_wud()[1], {})
        self.token.assert_not_called()
        self.assertEqual(stack_update.configured_wud(self.record["url"])[1], {"Authorization": "Bearer fixture"})
        self.record["username"] = "operator"
        self.bao.read.return_value = ("fixture",)
        self.assertEqual(stack_update.configured_wud("https://wud.example.org:8443")[1], {})
        self.bao.read.assert_not_called()
        _, headers = stack_update.configured_wud("https://wud.example.org:443")
        self.assertEqual(base64.b64decode(headers["Authorization"].removeprefix("Basic ")), b"operator:fixture")
        self.bao.read.assert_called_once_with("wud/PASSWORD", "value")
        self.record["username"] = "invalid:username"
        with self.assertRaisesRegex(ValueError, "username"):
            stack_update.configured_wud(self.record["url"])

    def test_controller_origin_is_the_fallback_for_credentials_without_a_vault_url(self):
        self.record.clear()
        os.environ["ONBOARDRR_WUD_URL"] = "https://monitor.example.org"
        self.assertEqual(stack_update.configured_wud("https://other.example.org")[1], {})
        self.token.assert_not_called()
        self.assertEqual(stack_update.configured_wud()[1], {"Authorization": "Bearer fixture"})

    def test_permission_error_never_falls_back_to_anonymous_access(self):
        self.bao.fields_with_version.side_effect = HttpStatusError("OpenBao", "read", 403)
        with self.assertRaisesRegex(HttpStatusError, "403"):
            stack_update.configured_wud("https://wud.example.org")
        self.token.assert_not_called()

    def test_invalid_origin_in_the_vault_stops_before_reading_any_credentials(self):
        for value in (["fixture"], {"url": "fixture"}, 443):
            self.record["url"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "WUD") as failure:
                stack_update.configured_wud()
            self.assertNotIn("fixture", str(failure.exception))
        self.bao.read.assert_not_called()
        self.token.assert_not_called()


def offer(tag, *, watcher="lab", variant="v7", filter_value="^v.*$"):
    return {
        "id": "container", "updateAvailable": True, "watcher": watcher, "includeTags": filter_value,
        "image": {"name": "library/example", "registry": {"url": "registry-1.docker.io"},
                  "tag": {"value": "v1"}, "os": "linux", "architecture": "arm", "variant": variant},
        "result": {"tag": tag},
    }


class WudChannelTest(unittest.TestCase):
    def test_bad_registry_in_one_observation_does_not_hide_a_valid_update(self):
        source = "services: {app: {image: example:v1}}"
        offers = [offer("v2", filter_value="")]
        for origin in ("https://[", "https://user@registry-1.docker.io", "https://registry-1.docker.io:0"):
            invalid = offer("v3", filter_value="")
            invalid["image"]["registry"]["url"] = origin
            offers.insert(0, invalid)
        updated, report = stack_update.plan_compose_file(source, "armv7l", "lab", offers)
        self.assertEqual(updated, source.replace(":v1", ":v2"))
        self.assertFalse(report["skipped"])
        self.assertEqual(watched_tags(("docker.io", "library/example"), {}, ("linux", "arm", "v7"), "lab", offers), "v2")

    def test_invalid_services_cannot_report_a_successful_empty_update(self):
        for source in ("name: demo", "services: []", "services: {app: bad}",
                       "services: {2025-01-02: {image: example:v1}}"):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "Compose service"):
                stack_update.plan_compose_file(source, "armv7l", "lab", [])

    def test_deployment_preview_skips_nonliteral_images_even_without_offers(self):
        source = "services:\n  app: {image: &image example:v1}\n  copy: {image: *image}\n  block:\n    image: >-\n      example:v1\n"
        targets = {}
        text, report = stack_update.plan_compose_file(source, "armv7l", "lab", [], deployment_images=targets)
        self.assertEqual(text, source)
        self.assertEqual((targets, report["updates"], report["skipped"]), ({}, {}, {}))

    def test_malformed_offers_are_ignored_and_replicas_stay_independent(self):
        rows = [None, {}, {"id": "app", "updateAvailable": True}, offer("v2")]
        self.assertEqual(list(stack_update.wud_tag_changes(rows)), [("container", "v1", "v2")])
        with self.assertRaisesRegex(ValueError, "container list"):
            stack_update.wud_versions({"images": {}, "containers": []}, {})

    def test_prefers_local_observations_and_filters_by_variant_and_escaped_channel(self):
        original = "services:\n  app:\n    image: example:v1\n    labels: {wud.tag.include: '^v.*$$'}\n"
        observations = [
            None, {"updateAvailable": True}, {"updateAvailable": True, "image": {}, "result": {}},
            {**offer("v5"), "image": {"name": "example", "registry": {}, "tag": {}}},
            offer("v5", filter_value="^test"), offer("v4", variant="v6"), offer("v3", watcher="other"),
            offer("v2", watcher="LAB"),
        ]
        updated, report = stack_update.plan_compose_file(original, "armv7l", "lab", observations)
        self.assertEqual(updated, original.replace("v1", "v2"))
        self.assertEqual(report["updates"]["app"]["to"], "example:v2")
        unchanged, report = stack_update.plan_compose_file(original, "armv7l", "lab", [*observations, offer("v6")])
        self.assertEqual(unchanged, original)
        self.assertIn("conflicting", report["skipped"]["app"])

    def test_ambiguous_scalars_and_unsupported_services_never_enter_a_deployment(self):
        source = """services:
  app: {image: &image example:v1}
  shared: {image: *image}
  multiline:
    image: >-
      example:v1
  unknown: {image: example:v1, platform: invalid}
  ignored: {image: example:v1, labels: {wud.watch: 'false'}}
  built: {build: .}
"""
        images = {}
        text, report = stack_update.plan_compose_file(source, "armv7l", "lab", [offer("v2", filter_value="")],
                                                       deployment_images=images)
        self.assertEqual(text, source)
        self.assertFalse(images)
        self.assertEqual(set(report["skipped"]), {"app", "shared", "multiline", "unknown"})

    def test_invalid_mode_combinations_fail_before_ssh(self):
        for project, options in (("../invalid", {}), ("lab", {"refresh": True, "files_only": True}),
                                 (None, {"refresh": True}), ("lab", {"refresh": True, "wud_url": "https://wud.example.org"}),
                                 (None, {}), ("lab", {"files_only": True})):
            with (self.subTest(project=project, options=options),
                  patch.object(stack_update, "configured_wud", return_value=(None, {})),
                  self.assertRaises(ValueError)):
                stack_update.update_stack(None, {}, project, None, None, apply=True, **options)


class ComposeControllerTest(unittest.TestCase):
    def setUp(self):
        self.device = {"name": "lab", "profile": "raspberry-pi"}
        self.enterContext(patch("onboardrr.stack_update.device_lock"))
        self.enterContext(patch("onboardrr.ssh.load_public_key"))
        self.enterContext(patch("onboardrr.ssh.agent_identity"))
        self.enterContext(patch("onboardrr.ssh.connect"))
        self.remote = self.enterContext(patch("onboardrr.ssh.script"))
        self.api = self.enterContext(patch("onboardrr.stack_update.JsonService")).return_value
        self.api.request.return_value = [offer("v2", filter_value="")]
        self.enterContext(patch.object(stack_update, "configured_openbao", return_value=None))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.source = {"workspace": "/srv/compose", "architecture": "armv7l", "files": {
            "compose.yml": {"text": "services: {app: {image: example:v1}}", "digest": "fixture"},
        }}

    def files(self, *, apply=True):
        return stack_update.manage_compose_files(None, self.device, None, None, files=["compose.yml"],
                                                 apply=apply, wud_url="https://wud.example")

    def project(self, name=None):
        return stack_update.update_stack(None, self.device, name, None, None, apply=True,
                                         wud_url="https://wud.example", token="fixture")

    def test_file_selection_must_match_the_snapshot_before_contacting_wud(self):
        for invalid in (None, {}, {**self.source, "files": {}},
                        {**self.source, "files": {"other.yml": self.source["files"]["compose.yml"]}},
                        {**self.source, "recovery": {"deploy": True}},
                        {**self.source, "files": {"compose.yml": {"digest": "fixture"}}}):
            self.remote.reset_mock()
            self.remote.return_value = json.dumps(invalid)
            with self.subTest(snapshot=invalid), self.assertRaisesRegex(ValueError, "Compose"):
                self.files()
            self.remote.assert_called_once()
            self.api.request.assert_not_called()

    def test_preview_includes_file_errors_without_writing_anything(self):
        self.source["files"]["compose.yml"]["text"] = "services: []"
        self.remote.return_value = json.dumps(self.source)
        report = self.files(apply=False)
        self.assertEqual(report["status"], "preview")
        self.assertIn("compose.yml", report["blockers"][0])
        self.remote.assert_called_once()

    def test_remote_errors_and_missing_confirmation_cannot_pass_as_a_completed_write(self):
        for receipt in (None, {}, {"error": "Compose interrupted."}, {"status": "deployed"}):
            self.remote.side_effect = map(json.dumps, [self.source, receipt])
            with self.subTest(receipt=receipt), self.assertRaisesRegex(ValueError, "Compose"):
                self.files()

    def test_invalid_or_repeated_projects_do_not_start_partial_updates(self):
        for projects in ("app", ["app", "app"], ["app", "../other"], [None]):
            self.remote.reset_mock()
            self.remote.return_value = json.dumps({"projects": projects})
            with self.subTest(projects=projects), self.assertRaisesRegex(ValueError, "project"):
                self.project()
            self.remote.assert_called_once()

    def test_invalid_wud_response_cannot_pass_even_on_an_empty_host(self):
        self.api.request.return_value = {"containers": []}
        self.remote.return_value = '{"projects": []}'
        with self.assertRaisesRegex(ValueError, "container list"):
            self.project()
        self.remote.assert_not_called()

    def test_manual_refresh_rejects_repeated_container_ids_before_applying(self):
        row = {"id": "container", "service": "web", "image": "example:v1"}
        self.remote.return_value = json.dumps({"images": {}, "containers": [row, row]})
        with self.assertRaisesRegex(ValueError, "repeated"):
            stack_update.update_stack(None, self.device, "app", None, None, apply=True, refresh=True)
        self.remote.assert_called_once()
        self.api.request.assert_not_called()

    def test_skipped_project_sources_are_not_deployment_failures(self):
        self.remote.side_effect = map(json.dumps, [
            {"projects": ["app"]}, {"images": {}, "containers": [], "skipped": {"web": "No source."}},
        ])
        result = self.project()
        self.assertEqual(result["status"], "partial")
        self.assertFalse(command_failed("compose-update", result, apply=True))

    def test_project_error_is_propagated_and_partial_apply_returns_failure(self):
        self.remote.return_value = json.dumps({"error": "Compose path unavailable."})
        with self.assertRaisesRegex(ValueError, "path unavailable"):
            self.project("app")
        self.assertEqual(self.api.request.call_args.kwargs["headers"], {"Authorization": "Bearer fixture"})
        self.remote.side_effect = map(json.dumps, [
            {"projects": ["app", "worker"]}, {"error": "Compose path unavailable."},
            {"images": {}, "containers": []},
        ])
        result = self.project()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["projects"]["worker"]["status"], "no-updates")
        self.assertTrue(command_failed("compose-update", result, apply=True))

    def test_invalid_project_snapshot_or_receipt_never_counts_as_success(self):
        snapshot = {"containers": [{"id": "container", "service": "web", "image": "example:v1"}],
                    "images": {"web": "example:v1"}}
        for replies in ([{}], [{"containers": [None], "images": {}}], [snapshot, {}],
                        [snapshot, {"status": "unexpected"}]):
            self.remote.side_effect = map(json.dumps, replies)
            with self.subTest(replies=replies), self.assertRaisesRegex(ValueError, "Compose"):
                self.project("app")
