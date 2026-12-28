"""Select concrete image versions for a Compose deployment."""

import re
from urllib.parse import urlencode

from . import ssh
from .http_json import HttpStatusError, JsonService
from .image_versions import (
    ARCHITECTURES,
    TAG,
    compatible_tag,
    docker_hub_tags,
    hub_repository,
    labels_dict,
    tag_filter,
    tag_transform,
    version_order,
    version_parts,
)
from .stack_update import configured_wud, image_repository, watched_repository
from .validation import require_type

GHCR = JsonService("GitHub Container Registry", "https://ghcr.io")
HUB_REGISTRY = JsonService("Docker Registry", "https://registry-1.docker.io")
HUB_AUTH = JsonService("Docker Registry authentication", "https://auth.docker.io")
MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)
FILTERS = {"includeTags": "include", "excludeTags": "exclude", "transformTags": "transform"}


def deployment_observations():
    service, headers = configured_wud()
    if service is None:
        return []
    rows = service.request("GET", "/api/containers", headers=headers, operation="read deployment versions")
    return require_type(rows, list, "WUD did not return its container list.")


def target_architecture(client):
    status, output = ssh.command(client, "uname -m", timeout=10, max_output=128)
    machine = output.decode().strip()
    if status or not re.fullmatch(r"[A-Za-z0-9_]+", machine):
        raise ValueError("Could not determine the target Docker architecture.")
    return {**ARCHITECTURES, "armv7l": "arm/v7", "armv6l": "arm/v6"}.get(machine, machine)


def github_tags(repository):
    return oci_tags(repository, GHCR, GHCR, "ghcr.io")


def oci_object(value):
    if isinstance(value, dict):
        return value
    raise ValueError("The registry returned invalid image metadata.")


def oci_tags(repository, registry, auth, audience):
    if not re.fullmatch(r"[a-z0-9._-]+(?:/[a-z0-9._-]+)+", repository):
        raise ValueError("Invalid OCI image repository.")
    scope = urlencode({"service": audience, "scope": f"repository:{repository}:pull"})
    authorization = auth.request("GET", f"/token?{scope}", headers={}, operation="authorize public image")
    token = oci_object(authorization).get("token")
    if not isinstance(token, str) or not token:
        raise ValueError("The registry did not return a pull token.")
    headers = {"Authorization": f"Bearer {token}"}
    prefix = f"/v2/{repository}"
    tags = {}
    last = ""
    for _ in range(20):
        query = urlencode({"n": 1000, **({"last": last} if last else {})})
        page = registry.request("GET", f"{prefix}/tags/list?{query}", headers=headers, operation="list tags")
        names = oci_object(page).get("tags")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("The registry returned an invalid tag list.")
        tags.update(dict.fromkeys(names))
        if len(names) < 1000:
            break
        if names[-1] == last:
            raise ValueError("The registry did not advance tag pagination.")
        last = names[-1]
    else:
        raise ValueError("The registry tag pagination limit was reached.")
    return tags, prefix, headers


def oci_tag_matches(prefix, headers, tag, platform, *, registry=GHCR):
    document = registry.request("GET", f"{prefix}/manifests/{tag}", headers={**headers, "Accept": MANIFEST_TYPES},
                                operation="inspect image platform")
    manifests = oci_object(document).get("manifests", [])
    if not isinstance(manifests, list) or not all(isinstance(entry, dict) for entry in manifests):
        raise ValueError("The registry returned an invalid image manifest list.")
    images = [oci_object(entry.get("platform", {})) for entry in manifests]
    if not images:
        digest = oci_object(document.get("config", {})).get("digest", "")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            return False
        config = registry.request("GET", f"{prefix}/blobs/{digest}", headers=headers, operation="inspect image config")
        images = [oci_object(config)]
    return compatible_tag({"images": images}, platform)


def tag_order(tag, labels, current=""):
    transform = tag_transform(labels.get("wud.tag.transform"))
    version = transform(tag)
    parts = version_parts(version)
    # Some images (for example socat) use a fourth numeric component.
    expanded = re.fullmatch(r"(v?\d+\.\d+\.\d+)(\.\d+)(?:-[a-z0-9][a-z0-9.-]*)?", version)
    if not parts and expanded:
        parts = version_parts(expanded[1])
    if not parts or not TAG.fullmatch(tag) or tag.endswith(".sig"):
        return None
    baseline = version_parts(current) or version_parts(transform(current)) or parts
    for filter_key, reject_matches in (("include", False), ("exclude", True)):
        rule = tag_filter(labels.get(f"wud.tag.{filter_key}"), current or tag, baseline)
        if rule and bool(rule.search(tag)) == reject_matches:
            return None
    rank = version_order(parts)
    if not rank[1]:
        return None
    natural = tuple((0, int(value)) if value.isdecimal() else (1, value) for value in re.findall(r"\d+|[^\d]+", tag))
    return rank, natural


def watched_tags(target, labels, platform, hostname, observations, *, template_tag="", suffix="", excluded=()):
    candidates = []
    for row in observations:
        if not isinstance(row, dict):
            continue
        image = row.get("image") or {}
        if not isinstance(image, dict) or not isinstance(image.get("registry"), dict):
            continue
        repository = watched_repository(image["registry"].get("url"), image.get("name"))
        if repository != target or not compatible_tag({"images": [image]}, platform):
            continue
        if any(str(labels.get(f"wud.tag.{label}") or "").replace("$$", "$") != (row.get(field) or "")
               for field, label in FILTERS.items()):
            continue
        watched, update = image.get("tag"), row.get("result")
        current = watched.get("value") if isinstance(watched, dict) else None
        if not isinstance(current, str) or not TAG.fullmatch(current):
            continue
        result = update.get("tag") if isinstance(update, dict) and row.get("updateAvailable") is True else None
        for tag in (current, result):
            if (isinstance(tag, str) and tag not in excluded and tag.endswith(suffix)
                    and (order := tag_order(tag, labels, template_tag or current))):
                candidates.append((order, str(row.get("watcher", "")).casefold() == hostname.casefold(), tag))
    return max(candidates)[2] if candidates else None


def registry_tag(target, labels, platform, cache, *, current="", suffix="", excluded=()):
    registry, repository = target
    if target not in cache:
        if registry == "ghcr.io":
            cache[target] = github_tags(repository)
        elif registry == "docker.io":
            repository = hub_repository(repository)
            if repository == "library/postgres":
                cache[target] = oci_tags(repository, HUB_REGISTRY, HUB_AUTH, "registry.docker.io")
            else:
                try:
                    entries = {item["name"]: item for item in docker_hub_tags(repository)}
                except HttpStatusError as error:
                    if error.status not in (403, 429):
                        raise
                    cache[target] = oci_tags(repository, HUB_REGISTRY, HUB_AUTH, "registry.docker.io")
                else:
                    cache[target] = (entries, None, None)
        else:
            raise ValueError(f"No public tag resolver for registry {registry}. Configure WUD for this image.")
    tags, prefix, headers = cache[target]
    ranked = sorted(
        ((order, tag) for tag in tags
         if tag not in excluded and tag.endswith(suffix) and (order := tag_order(tag, labels, current))),
        reverse=True,
    )
    for _, tag in ranked:
        if not prefix:
            if compatible_tag(tags[tag], platform):
                return tag
            continue
        key = (target, tag, tuple(platform))
        if key not in cache:
            cache[key] = oci_tag_matches(prefix, headers, tag, platform,
                                         registry=GHCR if registry == "ghcr.io" else HUB_REGISTRY)
        if cache[key]:
            return tag
    return None


def resolve_deployment_images(model, architecture, hostname, *, observations=None, cache=None):
    services = model["services"]
    observations = deployment_observations() if observations is None else observations
    cache = {} if cache is None else cache
    updates = {}

    def choose(name, *, suffix="", excluded=()):
        service = services[name]
        image = service.get("image")
        if not isinstance(image, str) or "$" in image or "[[" in image or "@" in image:
            return image
        last = image.rsplit("/", 1)[-1]
        repository, current = image.rsplit(":", 1) if ":" in last else (image, "")
        labels = labels_dict(service.get("labels"))
        if str(labels.get("wud.watch", "")).lower() == "false" and tag_order(current, {}):
            return image
        platform = service.get("platform", f"linux/{architecture}")
        if not isinstance(platform, str) or not re.fullmatch(r"linux/[a-z0-9]+(?:/v[0-9]+)?", platform):
            raise ValueError(f"Use a concrete Linux image platform for {name}.")
        platform = platform.split("/")
        target = image_repository(repository)
        selected = watched_tags(target, labels, platform, hostname, observations,
                                template_tag=current, suffix=suffix, excluded=excluded)
        if selected is None:
            selected = registry_tag(target, labels, platform, cache, current=current, suffix=suffix, excluded=excluded)
        return f"{repository}:{selected}" if selected else None

    pair = {}
    if {"komodo-ferretdb", "komodo-postgres"} <= services.keys():
        excluded = set()
        while ferret := choose("komodo-ferretdb", excluded=excluded):
            tag = ferret.rsplit(":", 1)[-1]
            if tag in excluded:
                break
            postgres = choose("komodo-postgres", suffix="-ferretdb-" + tag)
            if postgres and postgres.endswith("-ferretdb-" + tag):
                pair = {"komodo-ferretdb": ferret, "komodo-postgres": postgres}
                break
            excluded.add(tag)
        if not pair:
            raise ValueError("No compatible FerretDB and DocumentDB release pair is available for the target platform.")

    for name, service in services.items():
        image = service.get("image")
        selected = pair[name] if name in pair else choose(name)
        if image and selected is None:
            raise ValueError(f"No versioned image tag matches the WUD rules and target platform for {name}.")
        if selected != image:
            updates[name] = {"from": image, "to": selected}
    for name, change in updates.items():
        services[name]["image"] = change["to"]
    return updates


def render_deployment_images(compose, architecture, hostname, *, observations, cache):
    import yaml

    from .image_versions import mapping_node

    model = yaml.safe_load(compose)
    updates = resolve_deployment_images(model, architecture, hostname, observations=observations, cache=cache)
    if not updates:
        return compose, updates
    nodes = mapping_node(yaml.compose(compose), "services")
    replacements = []
    for name, change in updates.items():
        node = mapping_node(mapping_node(nodes, name), "image")
        if not isinstance(node, yaml.ScalarNode) or node.style not in (None, "'", '"'):
            raise ValueError(f"Use an inline image reference in Compose service {name}.")
        start, end = node.start_mark.index, node.end_mark.index
        quote = node.style or ""
        if compose[start:end] != f"{quote}{change['from']}{quote}":
            raise ValueError(f"Use an inline image reference without a YAML anchor in service {name}.")
        replacements.append((start, end, f"{quote}{change['to']}{quote}"))
    if len({start for start, _, _ in replacements}) != len(replacements):
        raise ValueError("Use distinct inline images for services with WUD tag selection.")
    for start, end, image in sorted(replacements, reverse=True):
        compose = compose[:start] + image + compose[end:]
    return compose, updates
