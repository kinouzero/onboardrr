import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from onboardrr import deployment_images as images
from onboardrr.deployment_images import resolve_deployment_images
from onboardrr.http_json import HttpStatusError
from onboardrr.platform_stacks import stack_template


class DeploymentImagesTest(unittest.TestCase):
    @patch.object(images.ssh, "command")
    def test_selects_target_architecture_from_ssh_and_rejects_failed_probes(self, command):
        for machine, expected in (("x86_64", "amd64"), ("aarch64", "arm64"), ("armv7l", "arm/v7")):
            command.return_value = (0, (machine + "\n").encode())
            self.assertEqual(images.target_architecture(None), expected)
        for response in ((1, b"aarch64"), (0, b"linux/arm64"), (0, b"")):
            command.return_value = response
            with self.assertRaisesRegex(ValueError, "architecture"):
                images.target_architecture(None)

    @patch.object(images, "configured_wud")
    def test_missing_wud_is_optional_but_invalid_responses_are_reported(self, configured):
        configured.return_value = (None, {})
        self.assertEqual(images.deployment_observations(), [])
        service = Mock()
        configured.return_value = (service, {})
        service.request.return_value = {"error": "unavailable"}
        with self.assertRaisesRegex(ValueError, "container list"):
            images.deployment_observations()
        service.request.return_value = [{"image": {}}]
        self.assertEqual(images.deployment_observations(), service.request.return_value)

    def test_oci_pagination_and_platform_fallback_select_the_newest_armv7_image(self):
        digest = "sha256:" + "a" * 64
        page = [f"0.0.{i}" for i in range(1000)]
        replies = [
            {"token": "fixture"}, {"tags": page}, {"tags": ["1.0.0", "2.0.0", "latest"]},
            {"manifests": [{"platform": {"os": "linux", "architecture": "arm", "variant": "v6"}}]},
            {"config": {"digest": digest}}, {"os": "linux", "architecture": "arm", "variant": "v7"},
        ]
        model = {"services": {"app": {"image": "ghcr.io/example/app"}}}
        with patch.object(images.GHCR, "request", side_effect=replies) as registry:
            updates = resolve_deployment_images(model, "arm/v7", "lab", observations=[])
        self.assertEqual(updates["app"]["to"], "ghcr.io/example/app:1.0.0")
        requests = registry.call_args_list
        self.assertEqual(parse_qs(urlsplit(requests[0].args[1]).query)["scope"], ["repository:example/app:pull"])
        self.assertEqual(parse_qs(urlsplit(requests[2].args[1]).query)["last"], [page[-1]])
        self.assertEqual(requests[-1].args[1], "/v2/example/app/blobs/" + digest)

    def test_registry_rejects_missing_authorization_malformed_and_repeated_pages(self):
        page = {"tags": ["1.0.0"] * 1000}
        for replies, error in (([{}], "token"), ([{"token": "ok"}, {"tags": [None]}], "invalid tag"),
                               ([{"token": "ok"}, page, page], "pagination")):
            with (self.subTest(error=error), patch.object(images.GHCR, "request", side_effect=replies),
                  self.assertRaisesRegex(ValueError, error)):
                images.github_tags("example/app")

    @patch.object(images, "docker_hub_tags")
    def test_hub_rate_limit_falls_back_to_public_registry_but_other_failures_propagate(self, hub):
        hub.side_effect = HttpStatusError("Hub", "tags", 429)
        with (patch.object(images.HUB_AUTH, "request", return_value={"token": "fixture"}),
              patch.object(images.HUB_REGISTRY, "request", side_effect=[
                  {"tags": ["1.0.0", "1.1.0"]}, {"config": {"digest": "unknown"}},
                  {"manifests": [{"platform": {"os": "linux", "architecture": "arm64"}}]},
              ])):
            self.assertEqual(images.registry_tag(("docker.io", "example/app"), {}, ["linux", "arm64"], {}), "1.0.0")
        hub.side_effect = HttpStatusError("Hub", "tags", 500)
        with self.assertRaises(HttpStatusError):
            images.registry_tag(("docker.io", "example/app"), {}, ["linux", "arm64"], {})

    @patch.object(images, "docker_hub_tags", return_value=[
        {"name": "1.10.2.3", "images": [{"architecture": "arm64", "os": "linux"}]},
    ])
    def test_render_updates_only_literal_tags_and_preserves_comments_and_formatting(self, hub):
        compose = """services:
  app:
    image: 'example/app:1.0.0' # pin for this platform
  worker:
    image: example/app:1.0.0
  static:
    image: example/app:3.0.0
    labels: {wud.watch: 'false'}
  manual:
    image: example/app:$TAG
"""
        cache = {}
        result, changes = images.render_deployment_images(compose, "arm64", "lab", observations=[], cache=cache)
        self.assertEqual(result, compose.replace("app:1.0.0", "app:1.10.2.3"))
        self.assertEqual(set(changes), {"app", "worker"})
        self.assertEqual(images.render_deployment_images(result, "arm64", "lab", observations=[], cache=cache),
                         (result, {}))
        hub.assert_called_once()

    def test_no_matching_database_pair_keeps_both_original_references(self):
        model = {"services": {
            "komodo-ferretdb": {"image": "ghcr.io/ferretdb/ferretdb:2.5.0"},
            "komodo-postgres": {"image": "ghcr.io/ferretdb/postgres-documentdb"},
        }}
        entries = {"2.6.0": {"images": [{"os": "linux", "architecture": "arm64"}]}}
        with (patch.object(images, "github_tags", return_value=(entries, None, None)),
              self.assertRaisesRegex(ValueError, "release pair")):
            resolve_deployment_images(model, "arm64", "lab", observations=[])
        self.assertEqual(model["services"]["komodo-ferretdb"]["image"], "ghcr.io/ferretdb/ferretdb:2.5.0")
        self.assertEqual(model["services"]["komodo-postgres"]["image"], "ghcr.io/ferretdb/postgres-documentdb")

    @patch("onboardrr.deployment_images.oci_tag_matches", side_effect=[False, True, True])
    @patch("onboardrr.deployment_images.github_tags", return_value=({"2.1.0", "2.0.0"}, "/image", {}))
    def test_platform_checks_are_reused_only_for_the_same_image_tag_and_platform(self, tags, matches):
        image = "ghcr.io/example/image"
        services = {name: {"image": image} for name in ("web", "worker", "other")}
        services["other"]["platform"] = "linux/amd64"
        resolve_deployment_images({"services": services}, "arm64", "lab", observations=[])
        tags.assert_called_once()
        self.assertEqual(matches.call_count, 3)
        self.assertEqual([service["image"] for service in services.values()],
                         [image + ":2.0.0", image + ":2.0.0", image + ":2.1.0"])

    def test_standalone_postgres_tracks_minor_releases_with_versioned_data_directories(self):
        tags = ("16.16-bookworm", "17-alpine3.24", "18.7-bookworm", "18.8-bookworm",
                "19.0-bookworm", "19.1-bookworm", "19.1-alpine3.24", "20.0-bookworm", "20.0-alpine3.24")
        entries = {tag: {"images": [{"os": "linux", "architecture": "arm64"}]} for tag in tags}
        for stack, expected in (("authentik", "18.8-bookworm"), ("openbao", "19.1-bookworm"),
                                ("pangolin", "19.1-alpine3.24")):
            with self.subTest(stack=stack):
                name = stack + "-postgres"
                service = stack_template(stack)["services"][name]
                model = {"services": {name: service}}
                with patch("onboardrr.deployment_images.oci_tags", return_value=(entries, None, None)):
                    resolve_deployment_images(model, "arm64", "lab", observations=[])
                self.assertEqual(service["image"], "postgres:" + expected)
                self.assertIn(f"${{HOME}}/.config/docker/{stack}/db:/var/lib/postgresql", service["volumes"])

    def test_wud_prefers_the_newest_compatible_tag_on_the_requested_update_channel(self):
        model = {"services": {"agent": {"image": "ghcr.io/example/agent",
                                        "labels": {"wud.tag.include": r"^2\.\d+\.\d+$$"}}}}
        def observation(architecture, update, pattern=r"^2\.\d+\.\d+$"):
            return {"image": {"name": "example/agent", "registry": {"url": "https://ghcr.io"},
                              "tag": {"value": "2.1.0"}, "os": "linux", "architecture": architecture},
                    "updateAvailable": True, "result": {"tag": update}, "includeTags": pattern}
        rows = [observation("amd64", "2.4.0"), observation("arm64", "2.2.0"),
                observation("arm64", "2.9.0", ".*"), observation("arm64", "2.3.0")]
        with patch("onboardrr.deployment_images.registry_tag") as registry:
            updates = resolve_deployment_images(model, "arm64", "lab", observations=rows)
        self.assertEqual(updates["agent"]["to"], "ghcr.io/example/agent:2.3.0")
        registry.assert_not_called()

    @patch("onboardrr.deployment_images.docker_hub_tags")
    def test_first_deploy_pins_a_stable_tag_matching_the_rule_and_architecture(self, tags):
        def entry(name, architecture="arm64"):
            return {"name": name, "images": [{"os": "linux", "architecture": architecture}]}
        tags.return_value = [entry("latest"), entry("2.9.0-beta"), entry("3.0.0"), entry("2.8.0", "amd64"),
                             entry("2.1.0"), entry("2.3.0")]
        model = {"services": {"db": {"image": "example/db", "labels": {"wud.tag.include": r"^2\.\d+\.\d+$$"}}}}
        resolve_deployment_images(model, "arm64", "lab", observations=[])
        self.assertEqual(model["services"]["db"]["image"], "example/db:2.3.0")

    @patch("onboardrr.deployment_images.oci_tag_matches", return_value=True)
    @patch("onboardrr.deployment_images.github_tags")
    def test_documentdb_uses_the_tag_for_the_selected_ferretdb_release(self, tags, _match):
        tags.side_effect = [
            (dict.fromkeys(("2.7.0", "2.8.0")), "/ferretdb", {}),
            (dict.fromkeys(("17-0.109.0-ferretdb-2.7.0", "17-0.108.0-ferretdb-2.8.0")), "/documentdb", {}),
        ]
        model = {"services": {
            "komodo-ferretdb": {"image": "ghcr.io/ferretdb/ferretdb"},
            "komodo-postgres": {"image": "ghcr.io/ferretdb/postgres-documentdb",
                                "labels": {"wud.tag.transform": r"^\d+-(\d+\.\d+\.\d+)-ferretdb-.*$$ => $$1"}},
        }}
        resolve_deployment_images(model, "arm64", "lab", observations=[])
        self.assertTrue(model["services"]["komodo-postgres"]["image"].endswith("17-0.108.0-ferretdb-2.8.0"))

    @patch("onboardrr.deployment_images.docker_hub_tags", return_value=[])
    def test_missing_version_fails_without_emitting_latest(self, _tags):
        model = {"services": {"db": {"image": "example/db"}}}
        with self.assertRaisesRegex(ValueError, "No versioned image tag"):
            resolve_deployment_images(model, "arm64", "lab", observations=[])
        self.assertEqual(model["services"]["db"]["image"], "example/db")


class ImageSelectionSafetyTest(unittest.TestCase):
    def setUp(self):
        self.model = {"services": {"app": {"image": "example/app:2.1.0"}}}
        self.hub = self.enterContext(patch.object(images, "docker_hub_tags"))
        self.hub.return_value = [{"name": "2.3.0", "images": [{"os": "linux", "architecture": "arm64"}]}]

    def resolve(self, *rows):
        return resolve_deployment_images(self.model, "arm64", "lab", observations=rows)

    def test_wud_major_filter_uses_the_template_channel_even_if_another_major_is_watched(self):
        pattern = r"^${major}\.\d+\.\d+$"
        self.model["services"]["app"]["labels"] = {"wud.tag.include": pattern.replace("$", "$$")}
        row = {"image": {"name": "example/app", "registry": {"url": "docker.io"},
                         "tag": {"value": "3.0.0"}, "os": "linux", "architecture": "arm64"},
               "updateAvailable": True, "result": {"tag": "3.1.0"}, "includeTags": pattern}
        self.assertEqual(self.resolve(row)["app"]["to"], "example/app:2.3.0")

    def test_failed_service_resolution_preserves_the_original_model_for_retry(self):
        self.model["services"]["other"] = {"image": "private.example/org/other"}
        with self.assertRaisesRegex(ValueError, "registry"):
            self.resolve()
        self.assertEqual(self.model["services"]["app"]["image"], "example/app:2.1.0")

    def test_shared_yaml_service_cannot_rewrite_the_same_image_span_twice(self):
        compose = """services:
  app: &definition
    image: example/app:1
  worker: *definition
"""
        with self.assertRaises(ValueError):
            images.render_deployment_images(compose, "arm64", "lab", observations=[], cache={})

    def test_non_string_platform_is_rejected_before_fetching_tags(self):
        self.model["services"]["app"]["platform"] = ["linux/arm64"]
        with self.assertRaises(ValueError):
            self.resolve()
        self.hub.assert_not_called()

    def test_incomplete_wud_observations_cannot_supply_a_version(self):
        image = {"name": "example/app", "registry": {"url": "docker.io"},
                 "tag": {"value": 2}, "os": "linux", "architecture": "arm64"}
        incomplete = {"image": image, "updateAvailable": True, "result": {"tag": "4.0.0"}}
        updates = self.resolve(None, {"image": "example/app"}, {"image": {"registry": {}}}, incomplete)
        self.assertEqual(updates["app"]["to"], "example/app:2.3.0")
        self.hub.assert_called_once_with("example/app")

    def test_inactive_or_unstable_tags_cannot_override_the_matching_watched_version(self):
        image = {"name": "example/app", "registry": {"url": "docker.io"},
                 "tag": {"value": "2.2.0"}, "os": "linux", "architecture": "arm64"}
        rows = [
            {"image": image, "updateAvailable": False, "result": {"tag": "2.8.0"}},
            {"image": image, "updateAvailable": True, "result": {"tag": "2.9.0-beta.1"}},
            {"image": {**image, "status": "inactive", "tag": {"value": "2.7.0"}}},
        ]
        self.assertEqual(self.resolve(*rows)["app"]["to"], "example/app:2.2.0")
        self.hub.assert_not_called()

    def test_disabled_watchers_do_not_unlock_a_mismatched_database_pair(self):
        self.model["services"] = {
            "komodo-ferretdb": {"image": "example/ferret:2.8.0", "labels": ["wud.watch=false"]},
            "komodo-postgres": {"image": "example/pg:17-0.108.0-ferretdb-2.7.0", "labels": ["wud.watch=false"]},
        }
        with self.assertRaisesRegex(ValueError, "compatible FerretDB"):
            self.resolve()
        self.hub.assert_not_called()

    def test_documentdb_pair_falls_back_to_the_latest_available_compatible_release(self):
        self.model["services"] = {
            "komodo-ferretdb": {"image": "example/ferret"},
            "komodo-postgres": {"image": "example/pg"},
        }
        platform = [{"os": "linux", "architecture": "arm64"}]
        self.hub.side_effect = [
            [{"name": "2.8.0", "images": platform}, {"name": "2.7.0", "images": platform}],
            [{"name": "17-0.108.0-ferretdb-2.7.0", "images": platform}],
        ]
        changes = self.resolve()
        self.assertEqual(changes["komodo-ferretdb"]["to"], "example/ferret:2.7.0")
        self.assertEqual(changes["komodo-postgres"]["to"], "example/pg:17-0.108.0-ferretdb-2.7.0")
        self.assertEqual(self.hub.call_count, 2)

    def test_deployment_render_preserves_anchors_and_multiline_values_by_refusing_edits(self):
        for source in ("&source example/app:2.1.0", "|-\n      example/app:2.1.0"):
            compose = "services:\n  app:\n    image: " + source
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "inline image"):
                images.render_deployment_images(compose, "arm64", "lab", observations=[], cache={})

    @patch.object(images.GHCR, "request")
    def test_invalid_repo_is_rejected_locally_and_endless_paging_is_bounded(self, request):
        with self.assertRaisesRegex(ValueError, "repository"):
            images.github_tags("example/app?other")
        request.assert_not_called()
        pages = [{"tags": [f"1.0.{i}"] * 1000} for i in range(20)]
        request.side_effect = [{"token": "fixture"}, *pages]
        with self.assertRaisesRegex(ValueError, "pagination limit"):
            images.github_tags("example/app")

    def test_malformed_oci_responses_stop_resolution_without_leaking_credentials(self):
        token = {"token": "fixture-pull-credential"}
        page = {"tags": ["2.0.0"]}
        digest = "sha256:" + "f" * 64
        app = self.model["services"]["app"]
        app["image"] = "ghcr.io/example/app:1.0.0"
        for stage, replies in (
            ("authorization", [None]),
            ("tag page", [token, None]),
            ("manifest", [token, page, None]),
            ("manifest list", [token, page, {"manifests": None}]),
            ("manifest entry", [token, page, {"manifests": [None]}]),
            ("platform", [token, page, {"manifests": [{"platform": None}]}]),
            ("config", [token, page, {"config": None}]),
            ("digest", [token, page, {"config": {"digest": None}}]),
            ("platform metadata", [token, page, {"config": {"digest": digest}}, None]),
        ):
            with self.subTest(stage=stage), patch.object(images.GHCR, "request", side_effect=replies):
                with self.assertRaises(ValueError) as failure:
                    self.resolve()
                self.assertNotIn(token["token"], str(failure.exception))
                self.assertEqual(app["image"], "ghcr.io/example/app:1.0.0")
