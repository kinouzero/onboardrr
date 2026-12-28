import unittest
from unittest.mock import Mock, patch

from onboardrr.image_versions import docker_hub_tags, resolve_images, select_tag


def tag(name, architecture="arm64", *, variant=None):
    return {
        "name": name,
        "images": [{"os": "linux", "architecture": architecture, "variant": variant}],
    }


class ImageVersionsTest(unittest.TestCase):
    def test_compose_labels_filter_newer_compatible_versions_and_preserve_source(self):
        compose = r"""services:
  exporter:
    image: "prom/node-exporter:v1.2.0" # keep this
    labels:
      wud.tag.include: '^v$${major}\.\d+\.\d+$$'
      wud.tag.exclude: '^v1\.11\.0$$'
  latest:
    image: alpine/socat:latest
    labels: ['wud.tag.include=latest']
  disabled:
    image: prom/node-exporter:v1.2.0
    labels: ['wud.tag.include=.*', 'wud.watch=false']
  immutable:
    image: prom/node-exporter:v1.2.0@sha256:abc
    labels: ['wud.tag.include=.*']
"""
        entries = [tag(name) for name in ("v1.9.0", "v1.10.0", "v1.11.0", "v2.0.0", "v1.12.0-rc1")]
        entries.append(tag("v1.12.0", "amd64"))
        cache = {"prom/node-exporter": entries}
        host = Mock(return_value="arm64")
        resolved, updates = resolve_images(compose, host, cache)
        self.assertEqual(resolved, compose.replace('image: "prom/node-exporter:v1.2.0"',
                                                   'image: "prom/node-exporter:v1.10.0"'))
        self.assertEqual(updates, {"exporter": {"from": "prom/node-exporter:v1.2.0",
                                                "to": "prom/node-exporter:v1.10.0"}})
        host.assert_called_once()

    def test_transformed_tags_compare_versions_without_replacing_equal_builds(self):
        labels = {
            "wud.tag.include": r"^\d+\.\d+\.\d+-\d+-[a-z]+$$",
            "wud.tag.transform": r"^(\d+\.\d+\.\d+-\d+)-[a-z]+$$ => $$1",
        }
        self.assertEqual(select_tag([tag("1.0.0-9-b")], "1.0.0-9-a", labels, ["linux", "arm64"]), "1.0.0-9-a")
        self.assertEqual(select_tag([tag("1.0.0-10-c")], "1.0.0-9-a", labels, ["linux", "arm64"]), "1.0.0-10-c")

    def test_stable_release_does_not_change_to_prerelease_or_calendar_version(self):
        tags = [tag(name) for name in ("1.1.0", "2.0.0-beta2", "2026.11.20", "1.2.3.sig")]
        self.assertEqual(select_tag(tags, "1.2.0", {"wud.tag.include": ".*"}, ["linux", "arm64"]), "1.2.0")

    def test_explicit_platform_overrides_server_and_preserves_variant(self):
        host = Mock()
        compose = """services:
  service:
    image: ubuntu:1.0
    platform: linux/arm/v7
    labels: ['wud.tag.include=.*']
"""
        cache = {"library/ubuntu": [tag("1.2", "arm", variant="v6"), tag("1.1", "arm", variant="v7")]}
        result, _ = resolve_images(compose, host, cache)
        self.assertIn("image: ubuntu:1.1", result)
        host.assert_not_called()

    @patch("onboardrr.image_versions.DOCKER_HUB")
    def test_tag_listing_reads_all_pages_using_the_configured_origin(self, api):
        api.request.side_effect = [
            {"next": "https://other.example/anything", "results": [tag("1.0.0")]},
            {"next": None, "results": [tag("2.0.0")]},
        ]
        self.assertEqual(list(docker_hub_tags("library/alpine")), [tag("1.0.0"), tag("2.0.0")])
        self.assertEqual([call.args[1] for call in api.request.call_args_list], [
            "/v2/namespaces/library/repositories/alpine/tags?page_size=100&page=1",
            "/v2/namespaces/library/repositories/alpine/tags?page_size=100&page=2",
        ])

    @patch("onboardrr.image_versions.docker_hub_tags")
    def test_unsupported_registry_fails_without_network_request(self, tags):
        with self.assertRaisesRegex(ValueError, "public Docker Hub image"):
            resolve_images("services: {app: {image: private.example/dev/app:1.0.0, "
                           "labels: ['wud.tag.include=.*']}}", Mock(), {})
        tags.assert_not_called()

    @patch("onboardrr.image_versions.DOCKER_HUB")
    def test_incomplete_or_unbounded_hub_pages_are_never_cached_as_a_complete_listing(self, hub):
        compose = "services: {app: {image: alpine:3.18, labels: ['wud.tag.include=.*']}}"
        for response, error in (
            ({"results": [tag("3.19")]}, "invalid tag list"),
            ({"next": None, "results": [tag("3.19"), {"name": "3.20", "images": [None]}]}, "invalid tag metadata"),
            ({"next": "continue", "results": []}, "pagination limit"),
        ):
            cache = {}
            hub.request.return_value = response
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                resolve_images(compose, lambda: "arm64", cache)
            self.assertEqual(cache, {})

    @patch("onboardrr.image_versions.docker_hub_tags")
    def test_canonical_repositories_share_one_listing_but_filter_each_service_platform(self, tags):
        tags.return_value = [tag("1.2", "amd64"), tag("1.1"), tag("1.3", variant="v9"),
                             {**tag("1.4"), "tag_status": "inactive"}]
        compose = """services:
  app:
    image: 'docker.io/library/alpine:1.0'
    labels: ['wud.tag.include=.*']
    platform: linux/arm64/v8
  worker:
    image: index.docker.io/alpine:1.0
    labels: ['wud.tag.include=.*']
"""
        result, changes = resolve_images(compose, lambda: "amd64", {})
        self.assertEqual(result, compose.replace("library/alpine:1.0", "library/alpine:1.1")
                         .replace("index.docker.io/alpine:1.0", "index.docker.io/alpine:1.2"))
        self.assertEqual(set(changes), {"app", "worker"})
        tags.assert_called_once_with("library/alpine")

    def test_exclude_only_keeps_the_release_family_and_ignores_non_versions(self):
        tags = [tag(name) for name in ("v2.0-alpine", "1.9-alpine", "v2.1-debian", "v2.2.0-alpine", "edge")]
        labels = {"wud.tag.exclude": r"^v2\.0-"}
        self.assertEqual(select_tag(tags, "v1.0-alpine", labels, ["linux", "arm64"]), "v1.0-alpine")
        self.assertEqual(select_tag(tags, "latest", labels, ["linux", "arm64"]), "latest")

    def test_malformed_wud_rules_fail_before_an_image_can_be_selected(self):
        for key, rule, error in (
            ("include", "[", "regular expression"),
            ("exclude", r"^$${unsupported}", "filter variable"),
            ("transform", r"^(.*)$", "pattern => replacement"),
            ("transform", r"^(.*)$ => $$2", "missing capture group"),
        ):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, error):
                select_tag([tag("2.0")], "1.0", {"wud.tag." + key: rule}, ["linux", "arm64"])

    @patch("onboardrr.image_versions.docker_hub_tags")
    def test_invalid_or_untracked_yaml_never_fetches_tags(self, tags):
        host = Mock(return_value="arm64")
        untouched = "services: ["
        self.assertEqual(resolve_images(untouched, host, {}), (untouched, {}))
        for source, reason in (
            ("services: [", "Invalid YAML"),
            ("services: [app]", "Invalid services"),
            ("services: {app: {image: 12, labels: ['wud.tag.include=.*']}}", "string image"),
            ("services: {app: {image: app:1, platform: android, labels: ['wud.tag.include=.*']}}", "Linux platform"),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, reason):
                resolve_images(source + " # wud.tag.include", host, {})
        host.assert_not_called()
        tags.assert_not_called()

    def test_ambiguous_yaml_sources_are_not_rewritten_when_an_update_is_available(self):
        for body, reason in (
            ("    image: app:1\n    image: app:1", "Duplicate"),
            ("    image: &tag app:1", "anchor"),
            ("    image: |-\n      app:1", "inline"),
            ("    <<: {image: app:1}", "inline"),
            ("    image: app:1\n  worker: *shared", "distinct"),
        ):
            compose = "services:\n  web: &shared\n    labels: ['wud.tag.include=.*']\n" + body
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, reason):
                resolve_images(compose, lambda: "arm64", {"library/app": [tag("2")]})
        inherited = "services: {<<: {web: {image: app:1, labels: ['wud.tag.include=.*']}}}"
        with self.assertRaisesRegex(ValueError, "inline"):
            resolve_images(inherited, lambda: "arm64", {"library/app": [tag("2")]})

    def test_repeated_resolution_of_a_pinned_version_is_a_no_op(self):
        compose = "services: {app: {image: alpine:3.19, labels: ['wud.tag.include=.*']}}"
        cache = {"library/alpine": [tag("3.19"), tag("3.18")]}
        self.assertEqual(resolve_images(compose, lambda: "arm64", cache), (compose, {}))
