import http.client
import ipaddress
import json
import os
import re
import socket
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingUnixStreamServer
from urllib.parse import parse_qsl, urlsplit

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
INSPECT_PATH = re.compile(r"/containers/[A-Za-z0-9][A-Za-z0-9_.-]*/json")
LIST_PATHS = {"/containers/json", "/containers/json?all=true", "/containers/json?limit=1"}
LIST_FIELDS = ("Id", "ImageID", "Names", "State", "Status")
DISCOVERY_FIELDS = (*LIST_FIELDS, "Image")
STATE_FIELDS = ("Paused", "Restarting", "Running", "Status")
VERSIONED_PATH = re.compile(r"/v[0-9]+\.[0-9]+(/[^%?#]+)")
IMAGE_PATH = re.compile(r"/images/(?:sha256:)?[a-f0-9]{12,64}/json")
STATS_PATH = re.compile(r"/containers/[a-f0-9]{12,64}/stats")
STATS_FIELDS = ("read", "preread", "cpu_stats", "precpu_stats", "memory_stats", "networks", "blkio_stats", "pids_stats")
LIST_QUERY = {"all": {"0", "1"}, "limit": {"-1"}, "size": {"0"}, "trunc_cmd": {"0"}}


def select(data, fields):
    return {field: data[field] for field in fields if field in data}


def inspect_state(data):
    state = data["State"]
    result = select(state, STATE_FIELDS)
    if "Health" in state:
        result["Health"] = select(state["Health"], ("Status",))
    return {"State": result}


def inspect_glances(data):
    result = select(data, ("Id", "Name", "Image", "Created"))
    result.update(inspect_state(data))
    result["State"].update(select(data["State"], ("StartedAt", "FinishedAt")))
    result["HostConfig"] = select(data.get("HostConfig", {}), ("NanoCpus", "CpuQuota", "CpuPeriod"))
    result["NetworkSettings"] = select(data.get("NetworkSettings", {}), ("Ports",))
    # Glances expects a command list. Real arguments may contain credentials.
    result["Config"] = {"Cmd": ["[redacted]"]}
    return result


def glances_route(target):
    if target == "/version":
        return "version", False
    parsed = urlsplit(target)
    if target != parsed.path + ("?" + parsed.query if parsed.query else ""):
        return None, False
    match = VERSIONED_PATH.fullmatch(parsed.path)
    if not match or parsed.netloc or parsed.scheme or parsed.fragment:
        return None, False
    path = match[1]
    if not parsed.query and INSPECT_PATH.fullmatch(path):
        return "inspect", False
    if not parsed.query and IMAGE_PATH.fullmatch(path):
        return "image", False
    query = parse_qsl(parsed.query, strict_parsing=True, max_num_fields=4)
    if len(query) != len(dict(query)):
        return None, False
    if path == "/containers/json" and all(value in LIST_QUERY.get(key, ()) for key, value in query):
        return "list", False
    if STATS_PATH.fullmatch(path):
        if not query or dict(query) in ({"stream": "1"}, {"stream": "True"}):
            return "stats", True
        options = dict(query)
        if (options.get("stream") in ("0", "False") and set(options) <= {"stream", "one-shot"}
                and options.get("one-shot", "0") in ("0", "1", "False", "True")):
            return "stats", False
    return None, False


def discovery_route(target):
    path, _, query = target.partition("?")
    match = VERSIONED_PATH.fullmatch(path)
    normalized = match[1] if match else path
    if normalized == "/info" and not query:
        return "info"
    if normalized == "/version" and not query:
        return "version"
    discovery_query = query == "all=true&size=false" or (match and query in ("", "all=true", "all=1"))
    if normalized == "/containers/json" and discovery_query:
        return "discovery"
    return None


def discovery_container(container):
    result = select(container, DISCOVERY_FIELDS)
    result["Labels"] = {
        key: value for key, value in (container.get("Labels") or {}).items() if key.startswith("kuma.")
    }
    return result


def beszel_container(container):
    result = select(container, ("Id", "Names", "State", "Status", "Image"))
    result["Health"] = select(container.get("Health") or {}, ("Status",))
    result["Ports"] = [select(port, ("IP", "PublicPort")) for port in container.get("Ports") or ()]
    result["Labels"] = select(container.get("Labels") or {}, ("com.docker.compose.project", "com.docker.stack.namespace"))
    return result


class DockerConnection(http.client.HTTPConnection):
    def __init__(self, unix_path):
        super().__init__("docker", timeout=4)
        self.unix_path = unix_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


class ProxyServer(ThreadingHTTPServer):
    def __init__(self, address, allowed_clients, docker_socket, glances_client=None, discovery_clients=()):
        self.allowed_clients = allowed_clients
        self.glances_client = glances_client
        self.discovery_clients = discovery_clients
        self.docker_socket = docker_socket
        super().__init__(address, Handler)

    def verify_request(self, request, client_address):
        client = ipaddress.IPv4Address(client_address[0])
        return client == self.glances_client or client in self.allowed_clients or client in self.discovery_clients


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def do_GET(self):
        target = self.path
        role = "list" if target in LIST_PATHS else "kuma" if INSPECT_PATH.fullmatch(target) else None
        streaming = False
        if self.is_discovery_client():
            if target == "/_ping":
                self.ping()
                return
            role = discovery_route(target) or role
        if role is None and ipaddress.IPv4Address(self.client_address[0]) == self.server.glances_client:
            try:
                role, streaming = glances_route(target)
            except ValueError:
                pass
        if role is None:
            self.respond(404, {"message": "Endpoint not found"})
            return
        self.forward(target, role, streaming)

    def forward(self, target, role, streaming=False):
        upstream = DockerConnection(self.server.docker_socket)
        try:
            upstream.request("GET", target)
            response = upstream.getresponse()
            if response.status != 200:
                status = 404 if response.status == 404 else 502
                self.respond(status, {"message": "Docker could not return container status"})
                return

            if streaming:
                self.stream_stats(response)
                return
            content = response.read(MAX_RESPONSE_BYTES + 1)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ValueError("Docker response is too large")
            data = json.loads(content)
            if role in ("list", "discovery", "beszel-list"):
                if not isinstance(data, list):
                    raise ValueError("Docker returned an invalid container list")
                if role == "beszel-list":
                    result = [beszel_container(item) for item in data]
                elif role == "discovery":
                    result = [discovery_container(item) for item in data]
                else:
                    result = [select(item, LIST_FIELDS) for item in data]
            elif role == "kuma":
                result = inspect_state(data)
            elif role == "inspect":
                result = inspect_glances(data)
            else:
                fields = {
                    "version": ("ApiVersion", "MinAPIVersion", "Version"),
                    "info": ("ID", "Name", "ServerVersion"),
                    "image": ("Id", "RepoTags"),
                    "stats": STATS_FIELDS,
                    "beszel-version": ("Version",),
                    "beszel-info": ("OperatingSystem", "KernelVersion", "NCPU", "MemTotal"),
                    "beszel-stats": ("read", "cpu_stats", "memory_stats", "networks"),
                }
                result = select(data, fields[role])
        except (OSError, ValueError, TypeError, AttributeError, KeyError, http.client.HTTPException):
            self.respond(502, {"message": "Docker state unavailable"})
            return
        finally:
            upstream.close()

        self.respond(200, result)

    def is_discovery_client(self):
        return ipaddress.IPv4Address(self.client_address[0]) in self.server.discovery_clients

    def do_HEAD(self):
        if self.path == "/_ping" and self.is_discovery_client():
            self.ping()
            return
        self.respond(404, {"message": "Endpoint not found"})

    def ping(self):
        upstream = DockerConnection(self.server.docker_socket)
        try:
            upstream.request("GET", "/_ping")
            result = upstream.getresponse()
            if result.status != 200 or result.read(3) != b"OK":
                raise ValueError("Docker is unavailable")
            api_version = result.getheader("API-Version")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            if api_version and re.fullmatch(r"[0-9]+\.[0-9]+", api_version):
                self.send_header("API-Version", api_version)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b"OK")
        except (OSError, ValueError, http.client.HTTPException):
            self.respond(502, {"message": "Docker state unavailable"})
        finally:
            upstream.close()

    def stream_stats(self, response):
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            while line := response.readline(MAX_RESPONSE_BYTES + 1):
                if len(line) > MAX_RESPONSE_BYTES:
                    return
                fields = select(json.loads(line), STATS_FIELDS)
                body = json.dumps(fields).encode() + b"\n"
                self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            # A closed client or stalled upstream ends this stream.
            return

    def respond(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, format, *args):
        # Kuma polls continuously. Never log client-controlled request targets.
        pass


class BeszelHandler(Handler):
    def do_GET(self):
        routes = {
            "/version": "beszel-version",
            "/info": "beszel-info",
            "/containers/json": "beszel-list",
            "/containers/json?all=1": "beszel-list",
        }
        role = routes.get(self.path)
        path, _, query = self.path.partition("?")
        if STATS_PATH.fullmatch(path) and query == "stream=0&one-shot=1":
            role = "beszel-stats"
        if not role:
            self.respond(404, {"message": "Endpoint not found"})
            return
        self.forward(self.path, role)

    def do_HEAD(self):
        self.respond(404, {"message": "Endpoint not found"})


class BeszelServer(ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, path, docker_socket):
        self.docker_socket = docker_socket
        if os.path.lexists(path):
            entry = os.lstat(path)
            if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid():
                raise ValueError("Unexpected entry at the private Beszel socket path")
            os.unlink(path)
        super().__init__(path, BeszelHandler)
        os.chmod(path, 0o660)


def main():
    if os.environ.get("BESZEL_DOCKER_PROXY") == "1":
        with BeszelServer("/run/beszel/docker.sock", "/var/run/docker.sock") as server:
            server.serve_forever()
        return
    clients = {
        ipaddress.IPv4Address(value.strip())
        for value in os.environ["KUMA_DOCKER_ALLOWED_IPS"].split(",")
    }
    clients.add(ipaddress.IPv4Address("127.0.0.1"))
    address = os.environ.get("GLANCES_DOCKER_CLIENT_IP")
    glances_client = ipaddress.IPv4Address(address) if address else None
    discovery_clients = {
        ipaddress.IPv4Address(value.strip())
        for value in os.environ.get("AUTOKUMA_DOCKER_CLIENT_IPS", "").split(",") if value.strip()
    }
    with ProxyServer(("0.0.0.0", 2380), clients, "/var/run/docker.sock", glances_client, discovery_clients) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
