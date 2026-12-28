#!/usr/bin/env python3
"""Start a Compose project or update an existing one on its Docker host."""

import argparse
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]*")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
IMAGE = re.compile(r"[A-Za-z0-9._/-]+(?::[0-9]+/[A-Za-z0-9._/-]+)?(?::[A-Za-z0-9_.-]+)?(?:@sha256:[a-f0-9]{64})?")
UPDATE_JOURNAL = ".onboardrr-compose-update.json"
MAX_COMPOSE_BYTES = 256 * 1024
MAX_BATCH_BYTES = 512 * 1024
COMPOSE_FILENAME = re.compile(r"(?:docker-)?compose(?:[.-][^.]+)*\.ya?ml|[^.]+-compose\.ya?ml")
KOMODO_DOCUMENTDB = "komodo-postgres"
KOMODO_FERRETDB = "komodo-ferretdb"
KOMODO_DATABASE_SERVICES = (KOMODO_DOCUMENTDB, KOMODO_FERRETDB)
DOCUMENTDB_IMAGE = re.compile(r"ghcr\.io/ferretdb/postgres-documentdb:(\d+)-(\d+\.\d+\.\d+)-ferretdb-(2\.\d+\.\d+)")
FERRETDB_IMAGE = re.compile(r"ghcr\.io/ferretdb/ferretdb:(2\.\d+\.\d+)")
DOCKER_CLI = "docker"
COMPOSE_CLI = None
NAS_DOCKER = False
AGENT_STATE = Path("/var/lib/onboardrr")
INSPECT_FORMAT = '[{{json .Id}},{{json .Config.Image}},' + ",".join(
    '{{json (index .Config.Labels "com.docker.compose.' + label + '")}}'
    for label in ("service", "project.working_dir", "project.config_files", "project.environment_file")
) + "]"


def docker_environment():
    environment = os.environ.copy()
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "COMPOSE_FILE", "HOSTNAME"):
        environment.pop(name, None)
    if NAS_DOCKER:
        environment["DOCKER_HOST"] = "unix:///var/run/docker.sock"
        environment.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    environment["COMPOSE_REMOVE_ORPHANS"] = "false"
    return environment


def docker_command(arguments):
    if COMPOSE_CLI and arguments[:1] == ["compose"]:
        return [COMPOSE_CLI, *arguments[1:]]
    return [DOCKER_CLI, *arguments]


def docker(arguments, stage, *, directory=None, payload=None, timeout=15):
    try:
        result = subprocess.run(
            docker_command(arguments), cwd=directory, input=payload, capture_output=True,
            text=True, env=docker_environment(), timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Docker could not complete {stage}.") from error
    if result.returncode:
        raise ValueError(f"Docker failed during {stage} (exit {result.returncode}).")
    return result.stdout


def agent_environment(project, directory, env_files):
    manifest = AGENT_STATE / "compose-agent-projects.json"
    legacy = AGENT_STATE / "compose-secrets" / f"{project}.env"
    try:
        info = manifest.lstat()
    except FileNotFoundError:
        if NAS_DOCKER:
            rendered = Path.home() / ".config/docker/openbao/compose/cache" / f"{project}.env"
            if os.path.lexists(rendered):
                verify_rendered_environment(rendered, os.getuid(), 0o600)
                env_files = env_files or ([str(directory / ".env")] if (directory / ".env").is_file() else [])
                return [*[file for file in env_files if file != str(rendered)], str(rendered)]
        return env_files
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("The OpenBao Compose project manifest has invalid ownership or permissions.")
    try:
        data = json.loads(manifest.read_text())
    except (UnicodeError, ValueError):
        raise ValueError("The OpenBao Compose project manifest is invalid.") from None
    managed, uid, mode = legacy, 0, 0o640
    previous_agent_files = {str(legacy)}
    projects = data
    if isinstance(data, dict):
        path = data.get("cache")
        uid = data.get("uid")
        if not isinstance(path, str) or type(uid) is not int or uid < 0:
            raise ValueError("The OpenBao Compose project manifest is invalid.")
        cache = Path(path)
        if not cache.is_absolute() or ".." in cache.parts:
            raise ValueError("The OpenBao Compose cache path is invalid.")
        if cache.parts[-5:] == (".config", "docker", "openbao", "compose", "cache"):
            previous_agent_files.add(str(cache.parent.parent / "cache" / f"{project}.env"))
        elif cache.parts[-4:] != (".config", "docker", "openbao", "cache"):
            raise ValueError("The OpenBao Compose cache path is invalid.")
        managed, mode = cache / f"{project}.env", 0o600
        projects = data.get("projects")
    if not isinstance(projects, list) or not all(isinstance(name, str) and PROJECT.fullmatch(name) for name in projects):
        raise ValueError("The OpenBao Compose project manifest is invalid.")
    previous_agent_files.add(str(managed))
    if project not in projects:
        if previous_agent_files.intersection(env_files):
            raise ValueError("OpenBao Agent no longer manages this Compose project's environment.")
        return env_files
    verify_rendered_environment(managed, uid, mode)
    previous = [file for file in env_files if file not in previous_agent_files]
    if not env_files and (directory / ".env").is_file():
        previous.append(str(directory / ".env"))
    return [*previous, str(managed)]


def verify_rendered_environment(path, uid, mode, *, single_link=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError("OpenBao Agent has not rendered a Compose environment for this project.") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != mode
            or (single_link and info.st_nlink != 1) or not info.st_size or not os.access(path, os.R_OK)):
        raise ValueError("The OpenBao Compose environment is not private and readable by the operator.")


def dcu_project_name(compose, env_files, directory, *, interpolate):
    command = [*compose]
    for path in env_files:
        command.extend(["--env-file", path])
    command.extend(["config", "--no-consistency", "--format", "json"])
    if not interpolate:
        command.append("--no-interpolate")
    model = json.loads(docker(command, "Compose project name detection", directory=directory))
    project = model.get("name") if isinstance(model, dict) else None
    if not isinstance(project, str) or not PROJECT.fullmatch(project):
        raise ValueError("Specify the Compose project with dcu --project-name NAME.")
    return project


def named_compose_file(directory, name):
    if not PROJECT.fullmatch(name):
        return None
    file = directory / f"compose.{name}.yml"
    return file if file.is_file() else None


def installed_periphery_source(canonical):
    rows = inspect_compose_containers("komodo", running_only=False)
    if not rows or any(service != "komodo-agent" or not files or Path(files).resolve() != canonical
                       for _, _, service, _, files, _ in rows):
        return None
    groups = group_sources("komodo", rows, *source_environment())
    if len(groups) != 1:
        raise ValueError("The installed Komodo agent has conflicting Compose sources.")
    (_, _, environment), = groups
    return canonical.parent, (str(canonical),), environment


def topology_environment(name):
    home = Path.home()
    settings = home / ".config/onboardrr/platform" / f"{name}.env"
    if not os.path.lexists(settings):
        return []
    verify_rendered_environment(settings, os.getuid(), 0o600)
    values = dict(line.split("=", 1) for line in settings.read_text().splitlines() if "=" in line)
    if "ONBOARDRR_TOPOLOGY" not in values:
        return []
    roots = (home / ".config/docker/openbao/compose/cache", home / ".config/docker/compose-openbao/cache",
             home / ".config/docker/openbao/bootstrap")
    try:
        paths = [Path(path) for path in json.loads(json.loads(values["ONBOARDRR_COMPOSE_ENV_FILES"]))]
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid platform topology environment references.") from None
    for path in paths:
        if path.parent not in roots or path.suffix != ".env":
            raise ValueError("Invalid platform topology environment path.")
        verify_rendered_environment(path, os.getuid(), 0o600)
    return [*(str(path) for path in paths), str(settings)]


def recovery_environment(name, manifest):
    recovery = Path.home() / ".config/onboardrr/recovery-env" / f"{name}.env"
    if not os.path.lexists(recovery):
        return None
    if recovery.parent.is_symlink():
        raise ValueError("The recovery environment directory cannot be a symbolic link.")
    verify_rendered_environment(manifest, os.getuid(), 0o600, single_link=True)
    verify_rendered_environment(recovery, os.getuid(), 0o600, single_link=True)
    return recovery


def local_project_environment(name, manifest, options):
    """Resolve local recovery inputs and baselines without an agent registry."""
    home = Path.home()
    if recovery := recovery_environment(name, manifest):
        if name == "komodo-standby" and "recovery" not in options.profile:
            raise ValueError("The Komodo standby requires an explicit --profile recovery.")
        return options.env_file or [str(recovery)]

    settings = home / ".config/onboardrr/platform/baseline.env"
    if (name != "baseline" or options.env_file or not os.path.lexists(settings)
            or os.path.lexists(AGENT_STATE / "compose-agent-projects.json")):
        return []
    verify_rendered_environment(manifest, os.getuid(), 0o600, single_link=True)
    verify_rendered_environment(settings, os.getuid(), 0o600, single_link=True)
    default = manifest.parent / ".env"
    files = [str(default)] if default.is_file() else []
    roots = (home / ".config/docker/openbao/compose/cache", home / ".config/docker/compose-openbao/cache")
    for project in dict.fromkeys(("config", platform.node().lower(), "komodo", "baseline")):
        if not PROJECT.fullmatch(project):
            continue
        for root in roots:
            rendered = root / f"{project}.env"
            if os.path.lexists(rendered):
                verify_rendered_environment(rendered, os.getuid(), 0o600, single_link=True)
                files.append(str(rendered))
                break
    return [*files, str(settings)]


def dcu_command(arguments, directory):
    parser = argparse.ArgumentParser(
        prog="dcu", description="Start the local Compose project with its OpenBao Agent environment.",
        epilog="Additional arguments are passed to docker compose up.", allow_abbrev=False,
    )
    parser.add_argument("-p", "--project-name")
    parser.add_argument("-f", "--file", action="append", default=[])
    parser.add_argument("--project-directory")
    parser.add_argument("--env-file", action="append", default=[])
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true")
    options, up_options = parser.parse_known_args(arguments)
    named_project = None
    installed_source = None
    local_files = []
    local = False
    default_directory = directory / options.project_directory if options.project_directory else directory
    if up_options and not options.file:
        name = up_options[0]
        file = named_compose_file(default_directory, name)
        workspace = Path.home() / ".docker/compose"
        local = file is not None and default_directory.resolve() == workspace.resolve()
        if local:
            local_files = local_project_environment(name, workspace / file.name, options)
        if (local and name == "komodo" and not local_files and options.project_name in (None, name)
                and not options.project_directory):
            installed_source = installed_periphery_source(file.resolve())
        if installed_source or file:
            named_project = up_options.pop(0)
            if installed_source:
                source_directory, files, environment = installed_source
                options.project_directory = str(source_directory)
                options.file = list(files)
                options.env_file = options.env_file or list(environment)
            elif local_files or (local and name == "baseline" and not file.is_symlink()):
                # Preserve the logical workspace in Docker labels on NAS hosts.
                options.file.append(str(workspace / file.name))
            else:
                options.file.append(str(file.resolve()))

    compose = ["compose"]
    if options.project_directory:
        compose.extend(["--project-directory", options.project_directory])
    for path in options.file:
        compose.extend(["--file", path])
    for profile in options.profile:
        compose.extend(["--profile", profile])

    env_files = options.env_file
    project = options.project_name or ("secrets" if named_project == "openbao" and not local_files else named_project)
    topology_files = local_files
    if named_project and named_project != "baseline" and not topology_files and not env_files:
        topology_files = topology_environment(named_project)
    if topology_files:
        env_files = topology_files
    nas_cache = Path.home() / ".config/docker/openbao/compose/cache"
    if named_project == "openbao" and not env_files:
        agent_env = Path.home() / ".config/docker/openbao/compose.env"
        if not os.path.lexists(agent_env):
            agent_env = Path.home() / ".config/docker/compose-openbao/agent-compose.env"
        verify_rendered_environment(agent_env, os.getuid(), 0o600)
        env_files = [str(agent_env)]
    if named_project != "openbao" and not installed_source and not topology_files and (os.path.lexists(AGENT_STATE / "compose-agent-projects.json")
                                 or (NAS_DOCKER and nas_cache.is_dir())):
        if not project:
            if "-" in options.file:
                raise ValueError("Specify --project-name when reading the Compose file from stdin.")
            project = dcu_project_name(compose, env_files, directory, interpolate=False)
        elif not PROJECT.fullmatch(project):
            raise ValueError("Invalid Compose project name.")
        default_directory = directory
        if not (directory / ".env").is_file():
            if options.project_directory:
                default_directory = directory / options.project_directory
            elif options.file and options.file[0] != "-":
                default_directory = (directory / options.file[0]).parent
        if named_project:
            env_files = agent_environment("config", default_directory, env_files)
            platform_env = Path.home() / ".config/onboardrr/platform" / f"{named_project}.env"
            use_settings = ((named_project in {"authentik", "komodo", "pangolin"}
                             or (named_project == "baseline" and local)) and os.path.lexists(platform_env))
            if use_settings:
                verify_rendered_environment(platform_env, os.getuid(), 0o600)
                env_files = agent_environment(platform.node().lower(), default_directory, env_files)
                if named_project == "baseline":
                    env_files = agent_environment("komodo", default_directory, env_files)
            elif named_project == "komodo":
                env_files = agent_environment("periphery", default_directory, env_files)
        env_files = agent_environment(project, default_directory, env_files)
        if named_project and use_settings:
            env_files = [*env_files, str(platform_env)]
        if (not (options.project_name or named_project) and env_files != options.env_file
                and dcu_project_name(compose, env_files, directory, interpolate=True) != project):
            raise ValueError("The OpenBao environment changed the Compose project name. Use dcu --project-name NAME.")

    if options.project_name or named_project or env_files != options.env_file:
        compose.extend(["--project-name", project])
    for path in env_files:
        compose.extend(["--env-file", path])
    if options.dry_run:
        compose.insert(1, "--dry-run")
    return [*compose, "up", "--detach", *up_options]


def projects_on_host():
    output = docker(["ps", "--format", '{{.Label "com.docker.compose.project"}}'], "project discovery")
    return sorted({name for name in output.splitlines() if PROJECT.fullmatch(name)})


def source_environment():
    layout = Path.home() / ".config/onboardrr/compose-sources.json"
    try:
        info = layout.lstat()
    except FileNotFoundError:
        return {}, {}
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("The host's Compose source settings must be a private operator-owned file.")
    data = json.loads(layout.read_text())
    if not isinstance(data, dict) or data.keys() - {"replace_env", "append_env"}:
        raise ValueError("Invalid host Compose source settings.")
    result = []
    for mode in ("replace_env", "append_env"):
        values = data.get(mode, {})
        if not isinstance(values, dict) or not all(
            Path(key).is_absolute() and isinstance(files, list) and files
            and all(isinstance(file, str) and Path(file).is_absolute() for file in files)
            for key, files in values.items()
        ):
            raise ValueError("Compose source settings require absolute file paths.")
        result.append(values)
    return tuple(result)


def inspect_compose_containers(project=None, *, running_only):
    label = "label=com.docker.compose.project"
    arguments = [
        "ps", "--quiet", "--no-trunc",
        "--filter", f"{label}={project}" if project else label,
        "--filter", "label=com.docker.compose.oneoff=False",
    ]
    if not running_only:
        arguments.append("--all")
    ids = sorted(docker(arguments, "project discovery").split())
    if not ids:
        return []
    template = INSPECT_FORMAT
    if project is None:
        template = template[:-1] + ',{{json (index .Config.Labels "com.docker.compose.project")}}]'
    data = docker(["inspect", "--format", template, *ids], "container inspection")
    rows = [json.loads(line) for line in data.splitlines()]
    fields = 6 if project else 7
    for row in rows:
        if (not isinstance(row, list) or len(row) != fields
                or not all(isinstance(value, str) and value for value in row[:2])
                or any(value is not None and not isinstance(value, str) for value in row[2:])):
            raise ValueError("Docker returned invalid Compose container metadata.")
    discovered = set(ids)
    if len(rows) != len(ids) or len(discovered) != len(ids) or {row[0] for row in rows} != discovered:
        raise ValueError("The selected Compose project changed during discovery.")
    return rows


def discover(project, *, running_only):
    rows = inspect_compose_containers(project, running_only=running_only)
    if not rows:
        raise ValueError("The selected Compose project has no existing containers.")
    return group_sources(project, rows, *source_environment())


def group_sources(project, rows, replacements, supplements):
    groups = {}
    managed_name = re.compile(rf"\.onboardrr-{re.escape(project)}(?:-[0-9a-f]{{12}})?\.images\.yml")
    for identifier, image, service, working_dir, sources, environment in rows:
        directory = Path(working_dir or "")
        raw_sources = tuple(file for file in (sources or "").split(",") if file)
        managed = tuple(file for file in raw_sources if Path(file).parent == directory
                        and managed_name.fullmatch(Path(file).name))
        if len(managed) > 1:
            raise ValueError("An existing Compose service uses multiple Onboardrr overrides.")
        files = tuple(file for file in raw_sources if file not in managed)
        env_files = []
        for file in (environment or "").split(","):
            if file:
                env_files.extend(replacements.get(file, [file]) if not Path(file).is_file() else [file])
        for file in files:
            env_files.extend(supplements.get(file, ()))
        env_files = tuple(dict.fromkeys(env_files))
        group = groups.setdefault((directory, files, env_files), {"containers": [], "overrides": set()})
        group["containers"].append({"id": identifier, "image": image, "service": service})
        group["overrides"].update(managed)
    return groups


def source_command(project, key):
    directory, files, environment = key
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("The recorded Compose working directory is unavailable.")
    env_files = agent_environment(project, directory, list(environment))
    if not files or not all(Path(file).is_absolute() and Path(file).is_file() for file in (*files, *env_files)):
        raise ValueError("A recorded Compose or environment file is missing. Check the source mount.")
    command = ["compose", "--project-name", project, "--project-directory", str(directory)]
    for file in env_files:
        command.extend(["--env-file", file])
    for file in files:
        command.extend(["--file", file])
    return command


def source_group(project, key, group, *, isolated):
    directory, files, environment = key
    if len(group["overrides"]) > 1:
        raise ValueError("The running services disagree on the managed Compose override.")
    suffix = ""
    if isolated:
        context = json.dumps([files, environment]).encode()
        suffix = "-" + hashlib.sha256(context).hexdigest()[:12]
    existing = next(iter(group["overrides"]), None)
    override = Path(existing) if existing else directory / f".onboardrr-{project}{suffix}.images.yml"
    command = source_command(project, key)
    images = configured_images(command, directory)
    saved = read_pins(override, project)
    pins = {name: pinned for name, (base, pinned) in saved.items() if images.get(name) == base}
    return directory, override, command, images, pins


def configured_images(command, directory, *, include_profiles=False, unprofiled_only=False):
    profiles = ["--profile", "*"] if include_profiles else []
    data = docker(command + profiles + ["config", "--format", "json"], "Compose validation", directory=directory)
    try:
        model = json.loads(data)
    except json.JSONDecodeError:
        raise ValueError("Docker returned invalid Compose configuration.") from None
    services = model.get("services") if isinstance(model, dict) else None
    if not isinstance(services, dict) or any(
        not isinstance(service, dict) or not isinstance(service.get("image", ""), str)
        for service in services.values()
    ):
        raise ValueError("Docker returned invalid Compose service metadata.")
    return {name: service["image"] for name, service in services.items()
            if service.get("image") and not (unprofiled_only and service.get("profiles"))}


def tag_reference(image, tag):
    if not isinstance(tag, str) or not TAG.fullmatch(tag):
        raise ValueError("WUD returned an invalid image tag.")
    if not isinstance(image, str) or "@" in image:
        raise ValueError("Version overrides require tag-based registry image references.")
    repository = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
    return f"{repository}:{tag}"


def komodo_database_images(images):
    pair = {name: images.get(name, "") for name in KOMODO_DATABASE_SERVICES}
    if any(image.startswith("ghcr.io/ferretdb/") for image in pair.values()):
        return pair
    return {}


def validate_komodo_database_update(current, desired):
    postgres = DOCUMENTDB_IMAGE.fullmatch(desired[KOMODO_DOCUMENTDB])
    ferret = FERRETDB_IMAGE.fullmatch(desired[KOMODO_FERRETDB])
    if not postgres or not ferret or postgres[3] != ferret[1]:
        raise ValueError("Wait for matching DocumentDB and FerretDB release tags before updating Komodo.")
    previous = DOCUMENTDB_IMAGE.fullmatch(current[KOMODO_DOCUMENTDB])
    if not previous or postgres[1] != previous[1]:
        raise ValueError("A PostgreSQL major upgrade requires a separate migration.")
    previous_ferret = FERRETDB_IMAGE.fullmatch(current[KOMODO_FERRETDB])
    if not previous_ferret:
        raise ValueError("The running FerretDB version must be a pinned release.")
    extensions = [tuple(map(int, tag.split("."))) for tag in (postgres[2], previous[2])]
    ferrets = [tuple(map(int, tag.split("."))) for tag in (ferret[1], previous_ferret[1])]
    if extensions[0] < extensions[1] or ferrets[0] < ferrets[1]:
        raise ValueError("A Komodo database downgrade requires a separate recovery.")


def komodo_database_checkpoint(directory):
    return directory / ".onboardrr-komodo-database-update.json"


def read_komodo_database_checkpoint(directory):
    path = komodo_database_checkpoint(directory)
    if path.is_symlink():
        raise ValueError("The Komodo database update checkpoint is a symlink.")
    if not path.exists():
        return {}
    pair = json.loads(path.read_text())
    if not isinstance(pair, dict) or set(pair) != set(KOMODO_DATABASE_SERVICES) or not all(
        isinstance(image, str) for image in pair.values()
    ):
        raise ValueError("Invalid Komodo database update checkpoint.")
    validate_komodo_database_update(pair, pair)
    return pair


def read_pins(override, project):
    if override.is_symlink():
        raise ValueError("The reserved Compose override path is a symlink.")
    if not override.exists():
        return {}
    try:
        data = json.loads(override.read_text())
        images = data["x-onboardrr-base-images"]
        services = data["services"]
        if data["x-onboardrr-project"] != project or images.keys() != services.keys():
            raise ValueError
        pins = {}
        for name, base in images.items():
            service = services[name]
            if service.keys() != {"image"} or not isinstance(service["image"], str):
                raise ValueError
            image = service["image"]
            if tag_reference(base, image.rsplit(":", 1)[-1]) != image:
                raise ValueError
            pins[name] = (base, image)
        return pins
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("The reserved Compose override is not an Onboardrr version file.") from error


def publish(path, content):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def update_source(project, source, versions, *, targeted, files_only):
    directory, override, command, images, pins = source
    current = {**images, **pins}
    if project == "komodo" and komodo_database_images(current) and versions.keys() & set(KOMODO_DATABASE_SERVICES):
        raise ValueError("Select compose.komodo.yml with Update Compose files via WUD for ordered database updates.")
    for name, tag in versions.items():
        pins[name] = tag_reference(current[name], tag)
    targets = ["--", *sorted(versions)] if targeted else []
    if pins or override.exists():
        desired = json.dumps({
            "x-onboardrr-project": project,
            "x-onboardrr-base-images": {name: images[name] for name in pins},
            "services": {name: {"image": image} for name, image in pins.items()},
        }, indent=2, sort_keys=True) + "\n"
        proposed = command + ["--file", "-"]
        docker(proposed + ["config", "--quiet"], "version override validation",
               directory=directory, payload=desired)
        if targeted and not files_only:
            docker(proposed + ["pull", *targets], "image pull",
                   directory=directory, payload=desired, timeout=600)
        if not override.exists() or override.read_text() != desired:
            publish(override, desired)
        command.extend(["--file", str(override)])
    if files_only:
        return {**images, **pins}, str(override)
    pull = "never" if targeted else "always"
    scope = ["--no-deps"] if targeted else []
    docker(command + ["up", "--detach", "--pull", pull, "--no-build",
                      "--wait", "--wait-timeout", "120", *scope, *targets],
           "Compose update and health verification", directory=directory, timeout=240 if targeted else 840)
    return {**images, **pins}, str(override) if pins or override.exists() else None


def update(request):
    if request.get("list"):
        return {"projects": projects_on_host()}
    project = request["project"]
    if not PROJECT.fullmatch(project):
        raise ValueError("Invalid Compose project name.")
    use_wud = request.get("wud", False)
    files_only = request.get("files_only", False)
    if files_only and not use_wud:
        raise ValueError("File-only updates require WUD versions.")
    groups = discover(project, running_only=use_wud)
    if not use_wud and len(groups) > 1:
        raise ValueError("This project uses multiple Compose sources. Use WUD to update individual services.")
    names = set()
    current = {}
    sources = []
    skipped = {}
    containers = []
    for key, group in groups.items():
        services = {row["service"] for row in group["containers"]}
        if not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) for name in services):
            raise ValueError("The project has an invalid Compose service label.")
        if names & services:
            raise ValueError("Replicas of a service use different Compose sources.")
        names.update(services)
        containers.extend(group["containers"])
        try:
            source = source_group(project, key, group, isolated=sum(k[0] == key[0] for k in groups) > 1)
        except ValueError as error:
            if not use_wud:
                raise
            skipped.update(dict.fromkeys(sorted(services), str(error)))
            continue
        _, _, _, images, pins = source
        skipped.update(dict.fromkeys(sorted(services - images.keys()), "No image in the recorded Compose source."))
        current.update({name: pins.get(name, images[name]) for name in services & images.keys()})
        sources.append((services, source))
    snapshot = {"containers": sorted(containers, key=lambda item: item["id"]), "images": current}
    if skipped:
        snapshot["skipped"] = skipped
    if not request.get("apply"):
        return snapshot

    if request.get("expected") != snapshot:
        raise ValueError("The deployed Compose project changed. Run a new preview.")
    versions = request.get("versions", {})
    if not versions.keys() <= current.keys():
        raise ValueError("A selected service has no configured registry image.")
    if (project == "komodo" and not files_only and (versions or not use_wud)
            and any(read_komodo_database_checkpoint(source[0]) for _, source in sources)):
        raise ValueError("Resume the saved database upgrade with compose.komodo.yml before restarting Komodo.")
    if (project == "komodo" and not use_wud and (pair := komodo_database_images(current))
            and any(container["service"] in pair and container["image"] != pair[container["service"]]
                    for container in containers)):
        raise ValueError("Select compose.komodo.yml with Update Compose files via WUD for ordered database updates.")
    if len({source[1] for _, source in sources}) != len(sources):
        raise ValueError("Independent Compose sources must use separate image overrides.")
    overrides = []
    for services, source in sources:
        selected = {name: tag for name, tag in versions.items() if name in services}
        if selected or not use_wud:
            changed, override = update_source(project, source, selected, targeted=use_wud, files_only=files_only)
            current.update({name: changed[name] for name in services & changed.keys()})
            if override:
                overrides.append(override)
    status = ("files-updated" if files_only else "updated") if versions or not use_wud else "no-updates"
    return {"status": status, "images": current, "overrides": overrides}


def configure_nas_docker():
    result = subprocess.run(
        ["/sbin/getcfg", "container-station", "Install_Path", "-d", "", "-f", "/etc/config/qpkg.conf"],
        text=True, capture_output=True, timeout=10, check=False,
    )
    station = Path(result.stdout.strip())
    docker_path = station / "bin/docker"
    if result.returncode or not station.is_absolute() or not os.access(docker_path, os.X_OK):
        raise ValueError("The QNAP Container Station Docker CLI is unavailable.")
    return str(docker_path)


def configure_nas_launcher():
    global DOCKER_CLI, COMPOSE_CLI, NAS_DOCKER
    DOCKER_CLI = configure_nas_docker()
    NAS_DOCKER = True
    try:
        docker(["compose", "version", "--short"], "Container Station Compose version")
    except ValueError:
        standalone = Path(DOCKER_CLI).with_name("docker-compose")
        if not os.access(standalone, os.X_OK):
            raise
        COMPOSE_CLI = str(standalone)
        docker(["compose", "version", "--short"], "Container Station Compose version")


def compose_workspace(host):
    if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host):
        raise ValueError("Invalid host name for the Compose workspace.")
    workspace = Path.home() / ".docker/compose"
    if not workspace.is_dir():
        raise ValueError("The Compose workspace ~/.docker/compose is unavailable on this host.")
    return workspace.resolve(strict=True)


def compose_file(directory, name):
    path = Path(name)
    if name != path.name or not COMPOSE_FILENAME.fullmatch(name):
        raise ValueError("Select a Compose file directly in the host's workspace.")
    entry = directory / path
    if entry.resolve(strict=True) != entry or not entry.is_file():
        raise ValueError("Select a regular Compose file within the host's workspace.")
    return entry


def deployment_key(command, targets):
    return hashlib.sha256(json.dumps([command, targets], sort_keys=True).encode()).hexdigest()


def deployment_command(project, key, group):
    command = source_command(project, key)
    if len(group["overrides"]) > 1:
        raise ValueError(f"Running services in {project} disagree on their Compose override.")
    for path in sorted(group["overrides"]):
        command.extend(["--file", path])
    return command


def missing_service_source(project, service, saved, siblings, by_path, sources):
    identity, item = saved
    for row in siblings:
        if item["complete"] or row[2] == service or not isinstance(row[2], str) or not SERVICE.fullmatch(row[2]):
            continue
        try:
            (key, group), = group_sources(project, [row], *sources).items()
            paths = {Path(file).resolve() for file in key[1] if Path(file).is_absolute()} & by_path.keys()
            if not paths or any({by_path[path][name] for path in paths if name in by_path[path]} != {image}
                                for name, image in item["targets"].items()):
                continue
            command = deployment_command(project, key, group)
        except (OSError, ValueError):
            continue
        if deployment_key(command, item["targets"]) == identity:
            # Only supply source metadata for planning. Running image checks
            # always use the original Docker inventory, never this missing row.
            previous = item["before"][service] or [item["targets"][service]]
            return [None, previous[0], service, *row[3:], project]
    raise ValueError(f"Restore {project}/{service} manually. No matching Compose source can be verified.")


def recovery_sources(paths):
    workspace = (Path.home() / ".docker/compose").resolve()
    sources = {}
    for path in paths:
        match = re.fullmatch(r"compose\.([a-z0-9][a-z0-9_-]*)\.yml", path.name)
        if match and path.parent == workspace and (environment := recovery_environment(match[1], path)):
            sources[match[1]] = (path, environment)
    return sources


def recovery_labels_match(project, row, manifest, environment):
    """An adopted container retains its original Komodo labels until its next deployment."""
    directory, source, env = row[3:6]
    workspace = Path.home() / ".docker/compose"
    for folder in (workspace, manifest.parent):
        if directory == str(folder) and source == str(folder / manifest.name):
            return env in (None, "", str(environment))
    host = platform.node().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host):
        return False
    stack = project if project.startswith(f"{host}-") else f"{host}-{project}"
    old = Path("/share/docker/komodo/data") / host / "stacks" / stack
    return (directory == str(old) and source == str(old / "compose.yaml")
            and env in (None, "", str(old / ".env")))


def deployment_plan(originals, deployment, *, rows=None, saved=None):
    by_path = {originals[name][0]: images for name, images in deployment["images"].items()}
    recovery = recovery_sources(by_path)
    recovery_paths = {path for path, _ in recovery.values()}
    projects = {"openbao": "secrets", "komodo": "komodo", "authentik": "authentik", "pangolin": "pangolin"}
    canonical = {projects[name]: path for path in by_path
                 if (match := re.fullmatch(r"compose\.([a-z0-9-]+)\.yml", path.name))
                 and (name := match[1]) in projects and path not in recovery_paths}
    pending = {(originals[name][0], service) for name, services in deployment["updated"].items()
               for service in services}
    komodo = canonical.get("komodo")
    checkpoint = read_komodo_database_checkpoint(komodo.parent) if komodo else {}
    if checkpoint and any(by_path[komodo].get(name) != image for name, image in checkpoint.items()):
        raise ValueError("Resume the saved Komodo database update before changing either image tag again.")
    matched = set()
    watched = {}
    for identifier, old, new in deployment["wud_tags"]:
        watched.setdefault((identifier, old), set()).add(new)
    by_project = {}
    affected = set()
    rows = list(rows) if rows is not None else inspect_compose_containers(running_only=True)
    resuming = {(item["project"], name): (identity, item) for identity, item in (saved or {}).items()
                for name in item["targets"]}
    # A failed Compose up may leave a stopped container. Reuse its source
    # labels only for a service explicitly selected before the interruption.
    missing = set(resuming) - {(row[-1], row[2]) for row in rows}
    if any(project in recovery for project, _ in missing):
        raise ValueError("A recovery service stopped. Review its role before resuming the update.")
    if checkpoint:
        missing.update(("komodo", service) for service in checkpoint
                       if not any(row[-1] == "komodo" and row[2] == service for row in rows))
    sources = source_environment() if missing else None
    for project in sorted({project for project, _ in missing}):
        siblings = inspect_compose_containers(project, running_only=False)
        for row in siblings:
            key = project, row[2]
            if key not in missing:
                continue
            if key in resuming:
                _, item = resuming[key]
                before = item["before"][row[2]]
                if before and row[1] not in [*before, item["targets"][row[2]]]:
                    raise ValueError("A stopped Compose image changed outside the pending update. Review the host.")
            rows.append([*row, project])
        removed = {name for owner, name in missing & resuming.keys() if owner == project} - {row[2] for row in siblings}
        for service in sorted(removed):
            rows.append(missing_service_source(project, service, resuming[project, service], siblings, by_path, sources))
    for *row, project in rows:
        if not isinstance(project, str) or not PROJECT.fullmatch(project):
            continue
        target = canonical.get(project)
        if project in recovery:
            path, environment = recovery[project]
            if row[2] in by_path[path]:
                if not recovery_labels_match(project, row, path, environment):
                    raise ValueError("The running recovery service has unexpected Compose sources.")
                row[3:6] = [str(path.parent), str(path), str(environment)]
        elif (target is not None and row[2] in by_path[target]
              and not (row[4] or "").startswith("/share/docker/komodo/data/")):
            row[3:5] = [str(target.parent), str(target)]
        by_project.setdefault(project, []).append(row)
        files = (row[4] or "").split(",")
        selected = {Path(file).resolve() for file in files if Path(file).is_absolute()} & by_path.keys()
        if selected & recovery_paths and (project not in recovery or selected != {recovery[project][0]}):
            raise ValueError("A local recovery manifest belongs to a different Compose project.")
        if selected:
            affected.add(project)
    if not affected and not pending:
        if checkpoint:
            raise ValueError("The saved Komodo database upgrade has no matching Compose containers.")
        return []
    sources = sources or source_environment()
    plan = []
    for project in sorted(affected):
        groups = group_sources(project, by_project[project], *sources)
        service_sources = {}
        for key, group in groups.items():
            for container in group["containers"]:
                service_sources.setdefault(container["service"], set()).add(key)
        for key, group in groups.items():
            directory, files, _ = key
            paths = {Path(file).resolve() for file in files if Path(file).is_absolute()} & by_path.keys()
            if not paths:
                continue
            targets = {}
            for container in group["containers"]:
                service, running = container["service"], container["image"]
                for path in paths:
                    desired = by_path[path].get(service)
                    if not desired or service.startswith("-"):
                        continue
                    changed = (path, service) in pending
                    if changed:
                        matched.add((path, service))
                    resume = (project, service) in resuming or (path == komodo and service in checkpoint)
                    if not changed and not resume and not pending_wud_upgrade(
                        container["id"], running, desired, watched
                    ):
                        continue
                    if targets.setdefault(service, desired) != desired:
                        raise ValueError(f"Selected Compose files disagree on {project}/{service}.")
            if targets:
                if project == "komodo" and targets.keys() & set(KOMODO_DATABASE_SERVICES):
                    current = komodo_database_images({item["service"]: item["image"] for item in group["containers"]})
                    desired = komodo_database_images(by_path.get(komodo, {}))
                    if current or desired or komodo_database_images(targets):
                        if not desired or not current or not all(current.values()):
                            raise ValueError("Select the running Komodo Compose file that defines both database services.")
                        validate_komodo_database_update(current, desired)
                        targets.update(desired)
                if ambiguous := sorted(name for name in targets if len(service_sources[name]) > 1):
                    raise ValueError(f"Running instances of {project}/{ambiguous[0]} use different Compose files.")
                if project in recovery:
                    path, environment = recovery[project]
                    if project == "komodo-standby":
                        raise ValueError("The Komodo standby requires an explicit recovery operation.")
                    command = ["compose", "--project-name", project, "--project-directory", str(path.parent),
                               "--env-file", str(environment), "--file", str(path)]
                    if not targets.keys() <= configured_images(command, directory, unprofiled_only=True).keys():
                        raise ValueError("Recovery updates require active services outside Compose profiles.")
                else:
                    command = deployment_command(project, key, group)
                plan.append((project, directory, command, targets))
    if missing := sorted(pending - matched):
        path, service = missing[0]
        raise ValueError(f"No running local Compose service matches {path.name}/{service}.")
    if checkpoint and not any(project == "komodo" and targets.keys() >= checkpoint.keys()
                              for project, _, _, targets in plan):
        raise ValueError("The saved Komodo database upgrade has no matching Compose containers.")
    return plan


def pending_wud_upgrade(identifier, running, desired, watched):
    image_name, _, tag = running.rpartition(":")
    if not image_name or "@" in running:
        return False
    candidates = watched.get((identifier, tag), set())
    return len(candidates) == 1 and tag_reference(running, next(iter(candidates))) == desired


def wait_for_services(command, directory, services):
    docker(command + ["up", "--detach", "--pull", "never", "--no-build", "--wait", "--wait-timeout", "120",
                      "--no-deps", "--", *services],
           "Compose deployment and health verification", directory=directory, timeout=240)


def deploy_komodo_database(command, directory, pair):
    checkpoint = komodo_database_checkpoint(directory)
    existing = read_komodo_database_checkpoint(directory)
    if existing and existing != pair:
        raise ValueError("A different Komodo database upgrade must be resumed first.")
    publish(checkpoint, json.dumps(pair) + "\n")
    docker(command + ["stop", "--", "komodo", KOMODO_FERRETDB], "pause Komodo database clients",
           directory=directory, timeout=120)
    wait_for_services(command, directory, [KOMODO_DOCUMENTDB])
    sql = """
BEGIN;
ALTER EXTENSION documentdb UPDATE;
DO $verify$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_available_extensions
        WHERE name = 'documentdb' AND installed_version = default_version) THEN
        RAISE EXCEPTION 'DocumentDB extension does not match the image default';
    END IF;
    IF NOT string_to_array(replace(current_setting('shared_preload_libraries'), ' ', ''), ',')
        @> ARRAY['pg_cron', 'pg_documentdb_core', 'pg_documentdb']
        OR current_setting('cron.database_name', true) IS DISTINCT FROM current_database() THEN
        RAISE EXCEPTION 'DocumentDB preload libraries or pg_cron database need review';
    END IF;
END
$verify$;
COMMIT;
"""
    docker(command + ["exec", "-T", KOMODO_DOCUMENTDB, "sh", "-ec",
                      'exec psql -Xw -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres'],
           "DocumentDB extension upgrade and verification", directory=directory, payload=sql, timeout=240)
    wait_for_services(command, directory, [KOMODO_FERRETDB])
    wait_for_services(command, directory, ["komodo"])
    checkpoint.unlink()


def check_deployment_files(sources):
    # Docker's resolved image names alone cannot detect changes to settings or volumes.
    for source, (path, expected) in sources.items():
        if source.resolve() != path:
            raise ValueError("A Compose source changed during deployment. Review it before resuming.")
        with compose_file(path.parent, path.name).open("rb") as stream:
            digest = hashlib.sha256(stream.read(MAX_COMPOSE_BYTES + 1)).hexdigest()
        if digest != expected:
            raise ValueError("A selected Compose file changed during deployment. Review it before resuming.")


def deploy_selected(plan, *, expected_files=None):
    results = []
    for project, directory, command, targets in plan:
        selected = sorted(targets)
        result = {"project": project, "services": selected}
        try:
            sources = {}
            if expected_files:
                for index, option in enumerate(command):
                    if option != "--file":
                        continue
                    source = Path(command[index + 1])
                    path = source.resolve()
                    if path in expected_files:
                        sources[source] = (path, expected_files[path])
                if not sources:
                    raise ValueError("The Compose deployment no longer matches the selected sources.")
            recovery = str(Path.home() / ".config/onboardrr/recovery-env" / f"{project}.env") in command
            effective = configured_images(command, directory, include_profiles=not recovery, unprofiled_only=recovery)
            if masked := [name for name in selected if effective.get(name) != targets[name]]:
                raise ValueError(f"The active Compose configuration overrides the selected image for {masked[0]}.")
            docker(command + ["pull", "--", *selected], "image pull", directory=directory, timeout=600)
            effective = configured_images(command, directory, include_profiles=not recovery, unprofiled_only=recovery)
            if any(effective.get(name) != targets[name] for name in selected):
                raise ValueError("The selected Compose images changed during the pull. Run a new preview.")
            check_deployment_files(sources)
            if recovery:
                manifest = directory / f"compose.{project}.yml"
                environment = recovery_environment(project, manifest)
                if not environment or str(environment) not in command:
                    raise ValueError("The selected recovery environment changed during the pull.")
                running = inspect_compose_containers(project, running_only=True)
                if not targets.keys() <= {row[2] for row in running}:
                    raise ValueError("A recovery service stopped during the update. Review its role.")
                if any(not recovery_labels_match(project, row, manifest, environment)
                       for row in running if row[2] in targets):
                    raise ValueError("The running recovery service changed its Compose source during the pull.")
            pair = komodo_database_images(targets) if project == "komodo" else {}
            if pair:
                deploy_komodo_database(command, directory, pair)
                selected = [name for name in selected if name not in (*pair, "komodo")]
            if selected:
                wait_for_services(command, directory, selected)
        except ValueError as error:
            result.update(status="failed", error=str(error))
        else:
            result["status"] = "deployed"
        results.append(result)
    return results


@contextmanager
def locked_workspace(directory):
    # A controller lock cannot serialize two different operators' machines.
    import fcntl
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A Compose update is still running on this host.") from None
        yield descriptor
    finally:
        os.close(descriptor)


def save_batch(directory, descriptor, batch):
    content = json.dumps(batch, sort_keys=True) + "\n"
    if len(content) > 4 * 1024 * 1024:
        raise ValueError("The Compose update is too large. Select fewer files.")
    publish(directory / UPDATE_JOURNAL, content)
    os.fsync(descriptor)


def validate_edits(edits, files):
    if not isinstance(edits, dict) or not edits.keys() <= files.keys() or not all(
        isinstance(tags, dict) and all(SERVICE.fullmatch(name) and isinstance(tag, str) and TAG.fullmatch(tag)
                                       for name, tag in tags.items()) for tags in edits.values()
    ):
        raise ValueError("Invalid Compose update tag selection.")


def read_batch(directory, host, originals=None):
    path = directory / UPDATE_JOURNAL
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or info.st_size > 4 * 1024 * 1024):
        raise ValueError("The Compose update journal must be a private operator-owned file.")
    try:
        batch = json.loads(path.read_bytes())
        if (batch["host"] != host or type(batch["deploy"]) is not bool or not isinstance(batch["projects"], dict)
                or not re.fullmatch(r"[a-f0-9]{32}", batch["id"]) or type(batch["written"]) is not bool):
            raise ValueError
        files = batch["files"]
        validate_edits(batch["edits"], files)
        for item in batch["projects"].values():
            if (not PROJECT.fullmatch(item["project"]) or type(item["complete"]) is not bool
                    or not isinstance(item["targets"], dict) or not all(
                        SERVICE.fullmatch(name) and IMAGE.fullmatch(image)
                        for name, image in item["targets"].items())):
                raise ValueError
            for images in (item["before"], item["observed"]):
                if images.keys() != item["targets"].keys() or not all(
                    isinstance(values, list) and all(IMAGE.fullmatch(image) for image in values)
                    for values in images.values()
                ):
                    raise ValueError
        if batch["last_completed_project"] is not None and not PROJECT.fullmatch(batch["last_completed_project"]):
            raise ValueError
        for pair in files.values():
            if pair.keys() != {"old", "desired"} or not all(re.fullmatch(r"[a-f0-9]{64}", value)
                                                             for value in pair.values()):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Check the pending Compose update journal before continuing.") from None
    if originals is None:
        return batch
    if files.keys() != originals.keys():
        raise ValueError("Resume the pending Compose update with the original file selection.")
    for name, pair in files.items():
        allowed = {pair["desired"]} if batch["written"] else set(pair.values())
        if originals[name][2] not in allowed:
            raise ValueError("A selected Compose file changed outside the pending update. Review it before resuming.")
    return batch


def recovery_summary(batch, originals=None):
    return {
        "id": batch["id"], "deploy": batch["deploy"], "last_completed_project": batch["last_completed_project"],
        "pending_projects": sorted(item["project"] for item in batch["projects"].values() if not item["complete"]),
        "remaining_edits": {name: tags for name, tags in batch["edits"].items()
                            if originals and originals[name][2] != batch["files"][name]["desired"]},
    }


def observed_images(rows, targets):
    images = {name: sorted(row[1] for row in rows if row[2] == name) for name in targets}
    if any(not SERVICE.fullmatch(name) or not IMAGE.fullmatch(targets[name])
           or any(not IMAGE.fullmatch(image) for image in observed) for name, observed in images.items()):
        raise ValueError("Invalid Compose service or image reference.")
    return images


def deployment_entries(plan, rows):
    entries = {}
    for project, _, command, targets in plan:
        # Rebuild commands from Docker metadata on every attempt. Store only a
        # fingerprint so altered source paths cannot redirect a pending deployment.
        identity = deployment_key(command, targets)
        observed = observed_images([row for row in rows if row[-1] == project], targets)
        entries[identity] = {
            "project": project, "targets": targets, "before": observed, "observed": observed, "complete": False,
        }
    return entries


def at_target(item, observed):
    return all(observed[name] == [target] * max(1, len(item["before"][name]))
               for name, target in item["targets"].items())


def verify_resume(saved, entries):
    if saved.keys() != entries.keys():
        raise ValueError("The Compose deployment sources or targets changed. Review the pending update.")
    for key, item in saved.items():
        current = entries[key]
        if item["project"] != current["project"] or item["targets"] != current["targets"]:
            raise ValueError("The pending Compose deployment no longer matches the selected services.")
        observed = current["observed"]
        if item["complete"]:
            valid = at_target(item, observed)
        else:
            valid = all(set(images) <= {*item["before"][name], item["targets"][name]}
                        and len(images) <= max(1, len(item["before"][name])) for name, images in observed.items())
        if not valid:
            raise ValueError("Running Compose images changed outside the pending update. Review the host.")


def deploy_batch(directory, descriptor, batch, plan, entries):
    results = []
    expected = {directory / name: pair["desired"] for name, pair in batch["files"].items()}
    for key, entry in zip(entries, plan):
        item = batch["projects"][key]
        if item["complete"]:
            continue
        result, = deploy_selected([entry], expected_files=expected)
        project = item["project"]
        try:
            rows = inspect_compose_containers(project, running_only=True)
            item["observed"] = observed_images(rows, item["targets"])
            if result["status"] == "deployed" and not at_target(item, item["observed"]):
                raise ValueError("The running images do not match the saved Compose update.")
        except ValueError:
            result.update(status="failed", error="Unable to verify the running images after the Compose update.")
        if result["status"] == "deployed":
            item["complete"] = True
            batch["last_completed_project"] = project
        save_batch(directory, descriptor, batch)
        results.append(result)
        if not item["complete"]:
            break
    return results


def add_compose_size(total, data):
    total += len(data)
    if len(data) > MAX_COMPOSE_BYTES or total > MAX_BATCH_BYTES:
        raise ValueError("The selected Compose files exceed the size limit. Select a smaller batch.")
    return total


def read_originals(directory, selected):
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 100
            or not all(isinstance(name, str) for name in selected) or len(set(selected)) != len(selected)):
        raise ValueError("Select up to 100 distinct Compose files.")
    originals = {}
    total = 0
    for name in selected:
        path = compose_file(directory, name)
        with path.open("rb") as stream:
            original = stream.read(MAX_COMPOSE_BYTES + 1)
        total = add_compose_size(total, original)
        originals[name] = (path, original, hashlib.sha256(original).hexdigest())
    return originals


def compose_files(request):
    directory = compose_workspace(request["host"])
    if request.get("workspace") not in (None, str(directory)):
        raise ValueError("The default Compose workspace changed. Reload the file list.")
    if request["action"] == "list-files":
        files = sorted(path.name for path in directory.iterdir()
                       if COMPOSE_FILENAME.fullmatch(path.name) and not path.is_symlink() and path.is_file())
        batch = read_batch(directory, request["host"])
        result = {"workspace": str(directory), "files": files}
        if batch:
            result.update(pending_files=sorted(batch["files"].keys() & set(files)), pending_deploy=batch["deploy"])
        return result
    if request["action"] == "read-files":
        originals = read_originals(directory, request["files"])
        batch = read_batch(directory, request["host"], originals)
        return {
            "workspace": str(directory), "architecture": platform.machine(),
            **({"recovery": recovery_summary(batch, originals)} if batch else {}),
            "files": {name: {"text": original.decode("utf-8"), "digest": digest, **(
                {"resume_database": True} if name == "compose.komodo.yml"
                and read_komodo_database_checkpoint(directory) else {}
            )}
                      for name, (_, original, digest) in originals.items()},
        }
    if request["action"] != "write-files":
        raise ValueError("Unknown Compose file operation.")
    with locked_workspace(directory) as descriptor:
        originals = read_originals(directory, request["files"])
        try:
            return write_compose_files(request, directory, descriptor, originals)
        except OSError:
            if os.path.lexists(directory / UPDATE_JOURNAL):
                raise ValueError("Compose update interrupted. Check host storage and reapply the same files.") from None
            raise


def write_compose_files(request, directory, descriptor, originals):
    if request["expected"] != {name: data[2] for name, data in originals.items()}:
        raise ValueError("A selected Compose file changed. Preview the versions again.")
    changes = request["changes"]
    if (not isinstance(changes, dict) or not changes.keys() <= originals.keys()
            or not all(isinstance(value, str) for value in changes.values())):
        raise ValueError("Changes must belong to the selected Compose files.")
    replacements = {name: value.encode("utf-8") for name, value in changes.items()}
    deployment = request.get("deployment")
    batch = read_batch(directory, request["host"], originals)
    if request.get("recovery_id") != (batch["id"] if batch else None):
        raise ValueError("The pending Compose update changed. Run a new preview.")
    desired = {}
    total = 0
    for name, (_, original, digest) in originals.items():
        content = replacements.get(name, original)
        total = add_compose_size(total, content)
        desired[name] = hashlib.sha256(content).hexdigest() if name in replacements else digest
    if batch and (batch["deploy"] != bool(deployment)
                  or any(desired[name] != pair["desired"] for name, pair in batch["files"].items())):
        raise ValueError("The proposed files or deployment mode differ from the pending Compose update.")
    if deployment and request.get("nas"):
        configure_nas_launcher()
    rows = inspect_compose_containers(running_only=True) if deployment else []
    saved = batch["projects"] if batch else {}
    plan = deployment_plan(originals, deployment, rows=rows, saved=saved) if deployment else []
    entries = deployment_entries(plan, rows)
    for name, (_, original, _) in originals.items():
        if compose_file(directory, name).read_bytes() != original:
            raise ValueError("A selected Compose file changed. Preview the versions again.")
    if batch:
        verify_resume(batch["projects"], entries)
    elif changes or plan:
        edits = request.get("edits", {})
        validate_edits(edits, originals)
        batch = {
            "host": request["host"], "id": os.urandom(16).hex(), "deploy": bool(deployment),
            "files": {name: {"old": data[2], "desired": desired[name]} for name, data in originals.items()},
            "written": False, "edits": edits, "projects": entries, "last_completed_project": None,
        }
        save_batch(directory, descriptor, batch)
    staged = {}
    try:
        for name, content in replacements.items():
            path, original, _ = originals[name]
            with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
                staged[name] = Path(stream.name)
                stream.write(content)
                os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode))
                stream.flush()
                os.fsync(stream.fileno())
        for name, temporary in staged.items():
            path, original, _ = originals[name]
            if compose_file(directory, name).read_bytes() != original:
                raise ValueError("A selected Compose file changed during the pending update. Review it before resuming.")
            os.replace(temporary, path)
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)
    if batch and not batch["written"]:
        batch["written"] = True
        save_batch(directory, descriptor, batch)
    results = deploy_batch(directory, descriptor, batch, plan, entries) if plan else []
    blockers = [f"{item['project']}: {item['error']}" for item in results if item["status"] == "failed"]
    if batch and not blockers:
        (directory / UPDATE_JOURNAL).unlink()
        os.fsync(descriptor)
    if not deployment:
        return {"status": "files-updated", "files": list(changes)}
    status = "deployment-incomplete" if blockers else "deployed" if results else "no-updates"
    return {"status": status, "files": list(changes), "deployments": results, "blockers": blockers,
            **({"recovery": recovery_summary(batch)} if blockers else {})}


if __name__ == "__main__":
    if Path(sys.argv[0]).name == "onboardrr-dcu":
        try:
            arguments = sys.argv[1:]
            if len(arguments) == 2 and arguments[0] == "--workspace":
                print(compose_workspace(arguments[1]))
                sys.exit(0)
            if arguments[:1] == ["--nas"]:
                configure_nas_launcher()
                arguments = arguments[1:]
            command = docker_command(dcu_command(arguments, Path.cwd()))
            os.execvpe(command[0], command, docker_environment())
        except (OSError, KeyError, TypeError, ValueError) as error:
            detail = str(error) if type(error) is ValueError else "Could not resolve or start the Compose project."
            print(f"dcu: {detail}", file=sys.stderr)
            sys.exit(1)
    try:
        request = json.load(sys.stdin)
        if "action" in request:
            print(json.dumps(compose_files(request)))
            sys.exit(0)
        if request.get("nas"):
            configure_nas_launcher()
        print(json.dumps(update(request)))
    except (OSError, TypeError, KeyError, ValueError) as error:
        message = str(error) if type(error) is ValueError else "Invalid Docker project metadata or inaccessible source files."
        print(json.dumps({"error": message}))
