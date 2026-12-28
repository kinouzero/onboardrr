"""Check editable Compose templates without contacting any host or registry."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from onboardrr import compose_templates as templates


class ComposeTemplateTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_COMPOSE_TEMPLATES_DIR": str(self.directory)}))
        self.override = self.directory / "baseline.yml"

    def test_missing_or_malformed_override_never_falls_back_to_the_packaged_template(self):
        for contents, expected in (
            (None, "Could not read"),
            (b"\xff", "Could not read"),
            (b"services: [", "Invalid YAML"),
            (b"services: {[invalid]: {image: test}}", "Invalid YAML"),
            (b"services: {db: !!map [x]}", "Invalid YAML"),
            (b"services: {db: {environment: {TOKEN: !!bool private-fixture}}}", "Invalid YAML"),
            (b"services: {db: {!!seq x: a}}", "Invalid YAML"),
            (b"services: {}", "services"),
            (b"services: [docker-api]", "services"),
            (b"services:\n  docker-api: invalid", "services"),
        ):
            with self.subTest(contents=contents):
                if contents is not None:
                    self.override.write_bytes(contents)
                with self.assertRaisesRegex(ValueError, expected):
                    templates.load_template("baseline")

    def test_duplicate_services_and_nested_labels_fail_without_revealing_their_contents(self):
        for content in (
            "  db: {image: one}\n  'db': {image: two}",
            "  db:\n    labels: {kuma.__docker: socket, kuma.__docker: tcp}",
            "  db:\n    environment: {PASSWORD: private-fixture, PASSWORD: replacement}",
            "  db: {<<: {image: one, image: two}}",
            "  db: {labels: {true: one, True: two}}",
            "  db: {labels: {=: one, '=': two}}",
        ):
            with self.subTest(content=content):
                self.override.write_text("services:\n" + content)
                with self.assertRaisesRegex(ValueError, "Duplicate Compose template key on line") as caught:
                    templates.load_template("baseline")
                self.assertNotIn("private-fixture", str(caught.exception))

    def test_yaml_merge_allows_explicit_overrides_and_edits_take_effect_immediately(self):
        for tag in ("v1", "v2"):
            self.override.write_text("x-base: &base {image: base, restart: always}\n"
                                     "x-db: &db {<<: *base, image: old}\n"
                                     f"services:\n  db: {{<<: *db, image: db:{tag}}}\n")
            self.assertEqual(templates.load_template("baseline")["services"]["db"],
                             {"image": f"db:{tag}", "restart": "always"})

    def test_merged_services_can_be_configured_independently(self):
        self.override.write_text(
            "services:\n"
            "  server: &server\n"
            "    environment: {MODE: active}\n"
            "    volumes: [{source: /data, target: /app}]\n"
            "  worker: {<<: *server, command: [worker]}\n"
        )
        services = templates.load_template("baseline")["services"]
        services["worker"]["environment"].pop("MODE")
        services["worker"]["volumes"][0]["source"] = "/standby"
        self.assertEqual(services["server"]["environment"], {"MODE": "active"})
        self.assertEqual(services["server"]["volumes"][0]["source"], "/data")

    def test_pangolin_upstreams_keep_separate_private_origins(self):
        os.environ.pop("ONBOARDRR_COMPOSE_TEMPLATES_DIR")
        model = templates.load_template("pangolin-upstreams")
        self.assertTrue(model["networks"]["default"]["external"])
        self.assertEqual(set(model["services"]), {"authentik-upstream", "openbao-upstream"})
        for app, port in (("authentik", 18480), ("openbao", 18280)):
            with self.subTest(app=app):
                name = f"{app}-upstream"
                service = model["services"][name]
                self.assertNotIn("ports", service)
                self.assertEqual(service["labels"]["wud.display.name"], name)
                self.assertIn(f"--entrypoints.origin.address=:${{{app.upper()}_UPSTREAM_PORT:-{port}}}",
                              service["command"])
                mount, = service["volumes"]
                self.assertTrue(mount["source"].endswith(f"/.config/docker/{app}-ingress/pangolin"))
                self.assertTrue(mount["read_only"])
                self.assertFalse(mount["bind"]["create_host_path"])
                self.assertEqual(mount["target"], f"/etc/traefik/{name}")
                self.assertIn(f"--providers.file.directory={mount['target']}/dynamic", service["command"])

    def test_overridden_manifest_cannot_replace_the_bundled_filter(self):
        self.override.write_text(
            "services:\n  docker-api:\n    command: [python, -c, '${ONBOARDRR_DOCKER_PROXY_CODE}']\n"
            "  beszel-proxy:\n    command: [custom]\n"
        )
        (self.directory / "docker_monitor_proxy.py").write_text("untrusted")
        services = templates.load_template("baseline")["services"]
        self.assertEqual(services["beszel-proxy"]["command"], ["custom"])
        self.assertEqual(services["docker-api"]["command"][-1],
                         (templates.COMPOSE_TEMPLATES / "docker_monitor_proxy.py").read_text())
        empty = self.directory / "bundled"
        empty.mkdir()
        with patch.object(templates, "COMPOSE_TEMPLATES", empty):
            with self.assertRaisesRegex(ValueError, "bundled Docker"):
                templates.load_template("baseline")
            (empty / "docker_monitor_proxy.py").write_text(" \n")
            with self.assertRaisesRegex(ValueError, "empty"):
                templates.load_template("baseline")

    def test_nas_templates_keep_compose_escaping_and_host_labels_isolated_between_devices(self):
        os.environ.pop("ONBOARDRR_COMPOSE_TEMPLATES_DIR")
        first = templates.nas_openbao_template("alpha", "https://bao.example/$group", "192.0.2.1")
        second = templates.nas_openbao_template("beta", "https://bao.example", "192.0.2.2")
        for name, service in first["services"].items():
            self.assertEqual(service["labels"]["homepage.href"], "https://bao.example/$$group")
            self.assertEqual(service["labels"]["kuma.__docker"], '"alpha", "192.0.2.1"')
            self.assertEqual(second["services"][name]["labels"]["kuma.__docker"], '"beta", "192.0.2.2"')
            self.assertEqual(service["user"], "${PUID}:${PGID}")

    def test_resolution_keeps_runtime_placeholders_and_exact_value_types(self):
        original = {"port": "${PORT}", "arguments": ["$${PORT}", "tcp:${PORT}", "${OTHER}", "${PORT:-8080}", False]}
        self.assertEqual(templates.resolve_values(original, {"PORT": 8081}),
                         {"port": 8081, "arguments": ["$${PORT}", "tcp:8081", "${OTHER}", "${PORT:-8080}", False]})
        self.assertEqual(original["port"], "${PORT}")

    def test_missing_agent_sections_report_editable_template_errors(self):
        self.override.write_text("name: baseline\nservices:\n  newt:\n    image: example/newt:1\n")
        for select in (templates.periphery_template, templates.openbao_agent_template):
            with self.subTest(select=select.__name__), self.assertRaisesRegex(ValueError, "baseline.yml"):
                select()

    def test_core_extension_is_required_only_for_the_core_variant(self):
        self.override.write_text("services:\n  komodo-agent:\n    image: example/agent:1\nvolumes: {}\n")
        self.assertIn("komodo-agent", templates.periphery_template()["services"])
        with self.assertRaisesRegex(ValueError, "x-onboardrr-core-periphery"):
            templates.core_periphery_template("1.0.0")

    def test_nas_rejects_malformed_agent_labels_before_rendering(self):
        self.override.write_text(
            "services:\n  openbao-agent-compose: {image: example/agent, labels: invalid}\n"
            "  openbao-agent-komodo: {image: example/agent}\n"
        )
        with self.assertRaisesRegex(ValueError, "label mappings"):
            templates.nas_openbao_template("lab", "https://bao.example", "192.0.2.1")

    def test_filter_injection_is_scoped_to_the_baseline(self):
        manifest = self.directory / "fixture.yml"
        manifest.write_text("services:\n  docker-api:\n    command: ['${ONBOARDRR_DOCKER_PROXY_CODE}']\n")
        service = templates.load_template("fixture")["services"]["docker-api"]
        self.assertEqual(service["command"], [templates.DOCKER_PROXY_SOURCE])
