import base64
import errno
import json
import os
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from onboardrr import host_resolution, ssh
from onboardrr.__main__ import main
from onboardrr.inventory import PROFILE, Inventory
from onboardrr.remote import install_key, preflight
from onboardrr.runs import RunStore


class TestServer(paramiko.ServerInterface):
    def __init__(self, public_key):
        self.public_key = public_key
        self.attempts = []

    def check_auth_password(self, username, password):
        self.attempts.append("password")
        if username == "operator" and password == "fixture-password":
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        self.attempts.append("key")
        if username == "operator" and key == self.public_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, channel_id):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        if command != b"fixture":
            return False

        def reply():
            with channel.makefile("rb") as stream:
                payload = stream.read()
            channel.sendall(payload.upper())
            channel.send_exit_status(0)
            channel.shutdown_write()

        threading.Thread(target=reply, daemon=True).start()
        return True


class RemotePreflightTest(unittest.TestCase):
    def test_service_probe_limits_connection_time_and_releases_the_socket(self):
        with patch.object(socket, "create_connection") as connect:
            self.assertTrue(preflight.reachable("storage.example", 445))
            connect.assert_called_once_with(("storage.example", 445), timeout=3)
            connect.return_value.__exit__.assert_called_once()
            connect.side_effect = TimeoutError
            self.assertFalse(preflight.reachable("storage.example", 445))


class RemoteKeyTest(unittest.TestCase):
    def test_archive_key_dispatch_restricts_reads_and_preserves_other_authorizations(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="lab operator "))).resolve()
        keys = home / ".ssh/authorized_keys"
        keys.parent.mkdir(mode=0o700)
        original = "ssh-ed25519 original\n"
        keys.write_text(original)
        key = "ssh-ed25519 fixture"
        archive = home / ".config/docker/zerobyte-sources/lab/critical.tar"
        restricted = f"""restrict,command="exec cat -- '{archive}'" {key}\n"""
        for remove, status in ((False, "created"), (False, "reused"), (True, "removed"), (True, "absent")):
            request = json.dumps({"device": "lab", "public_key": key, "remove": remove})
            with (self.subTest(status=status), patch.object(Path, "home", return_value=home),
                  patch("sys.argv", ["install_key.py"]), patch("sys.stdin", StringIO(request)),
                  redirect_stdout(StringIO()) as output):
                runpy.run_path(install_key.__file__, run_name="__main__")
                self.assertEqual(output.getvalue().strip(), status)
                self.assertEqual(keys.read_text(), original if remove else original + restricted)

    def test_key_changes_preserve_a_replacement_file_installed_while_the_original_is_locked(self):
        original_stat = os.stat
        for action in (install_key.install, install_key.remove):
            with self.subTest(action=action.__name__), tempfile.TemporaryDirectory() as home:
                root = Path(home)
                directory = root / ".ssh"
                directory.mkdir(mode=0o700)
                keys = directory / "authorized_keys"
                key = "ssh-ed25519 fixture"
                keys.write_text(f"{key}\n" if action is install_key.remove else "# original\n")
                replacement = directory / "next"
                replacement.write_text("# operator update\n")

                def replace_before_commit(path, source=replacement, target=keys, **kwargs):
                    if path == "authorized_keys" and kwargs.get("dir_fd") is not None:
                        source.replace(target)
                    return original_stat(path, **kwargs)

                with patch.object(install_key.os, "stat", side_effect=replace_before_commit), \
                        self.assertRaisesRegex(ValueError, "changed"):
                    action(key, root)
                self.assertEqual(keys.read_text(), "# operator update\n")
                self.assertEqual(list(directory.iterdir()), [keys])

    def test_key_removal_is_idempotent_and_rejects_writable_paths(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            directory = root / ".ssh"
            path = directory / "authorized_keys"
            key = "ssh-ed25519 fixture"
            self.assertEqual(install_key.remove(key, root), "absent")
            directory.mkdir(mode=0o700)
            self.assertEqual(install_key.remove(key, root), "absent")
            path.write_text(key + "\n")
            for entry in (directory, path):
                entry.chmod(0o770)
                with self.assertRaisesRegex(ValueError, "Unsafe"):
                    install_key.remove(key, root)
                self.assertEqual(path.read_text(), key + "\n")
                entry.chmod(0o700)

    def test_invalid_archive_identity_does_not_create_an_authorization(self):
        with tempfile.TemporaryDirectory() as home:
            for device, key in (("../lab", "ssh-ed25519 fixture"), ("lab", "ssh-ed25519 value\nextra")):
                with self.subTest(device=device), self.assertRaises(ValueError):
                    install_key.manage_backup_key({"device": device, "public_key": key}, Path(home))
            self.assertFalse((Path(home) / ".ssh").exists())

    def test_refuses_shared_writable_or_oversized_key_files_without_appending(self):
        for unsafe in ("directory", "file", "hardlink", "oversize"):
            with self.subTest(unsafe=unsafe), tempfile.TemporaryDirectory() as home:
                root = Path(home)
                directory = root / ".ssh"
                directory.mkdir(mode=0o700)
                path = directory / "authorized_keys"
                original = b"# existing" if unsafe != "oversize" else b"#" * (1024 * 1024 + 1)
                path.write_bytes(original)
                if unsafe == "hardlink":
                    os.link(path, root / "other")
                elif unsafe == "directory":
                    directory.chmod(0o770)
                elif unsafe == "file":
                    path.chmod(0o660)
                with self.assertRaises(ValueError):
                    install_key.install("ssh-ed25519 fixture", root)
                self.assertEqual(path.read_bytes(), original)

    def test_enrollment_preserves_comments_and_recognizes_options_after_a_malformed_entry(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            (root / ".ssh").mkdir(mode=0o700)
            path = root / ".ssh/authorized_keys"
            original = b'# comment\n\ncommand="unclosed\nrestrict,command="show status" ssh-ed25519 fixture account\n'
            path.write_bytes(original)
            self.assertEqual(install_key.install("ssh-ed25519 fixture", root), "reused")
            self.assertEqual(path.read_bytes(), original)

    def test_preserves_existing_content_and_deduplicates_matching_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".ssh").mkdir(mode=0o700)
            target = home / ".ssh" / "authorized_keys"
            original = b'# first line\nfrom="host with spaces" ssh-ed25519 existing other\nssh-rsa old'
            target.write_bytes(original)
            target.chmod(0o600)
            environment = {**os.environ, "HOME": directory}
            for key, expected in [
                ("ssh-ed25519 existing", "reused"),
                ("ssh-ed25519 extra", "created"),
                ("ssh-ed25519 extra", "reused"),
            ]:
                result = subprocess.run(
                    [sys.executable, str(ssh.REMOTE / "install_key.py")],
                    input=key, capture_output=True, text=True, env=environment, check=True,
                )
                self.assertEqual(result.stdout.strip(), expected)
            self.assertEqual(target.read_bytes(), original + b"\nssh-ed25519 extra\n")

    def test_rejects_a_symlink_instead_of_writing_through_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".ssh").mkdir(mode=0o700)
            target = home / "unrelated"
            target.write_bytes(b"untouched")
            (home / ".ssh" / "authorized_keys").symlink_to(target)
            result = subprocess.run(
                [sys.executable, str(ssh.REMOTE / "install_key.py")],
                input="ssh-ed25519 extra", capture_output=True, text=True,
                env={**os.environ, "HOME": directory}, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(target.read_bytes(), b"untouched")


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.channel = Mock()
        self.client.get_transport.return_value.open_session.return_value = closing(self.channel)

    def test_drains_stderr_without_mixing_it_into_the_output_and_honors_the_limit(self):
        self.channel.recv_ready.side_effect = [True, True, True, False]
        self.channel.recv.side_effect = [b"ab", b"cd"]
        self.channel.recv_stderr_ready.side_effect = [True, False]
        self.channel.recv_stderr.return_value = b"private details"
        self.channel.recv_exit_status.return_value = 7
        self.assertEqual(ssh.command(self.client, "fixture", max_output=4), (7, b"abcd"))
        self.channel.recv_stderr.assert_called_once()
        self.channel.sendall.assert_not_called()
        self.channel.close.assert_called_once()

    def test_rejects_excess_output_before_returning_a_success_status(self):
        self.channel.recv.return_value = b"excess"
        with self.assertRaisesRegex(ValueError, "too much output"):
            ssh.command(self.client, "fixture", max_output=5)
        self.channel.recv_exit_status.assert_not_called()
        self.channel.close.assert_called_once()

    def test_command_timeout_closes_the_channel(self):
        with patch.object(ssh.time, "monotonic", side_effect=[1, 4]), self.assertRaisesRegex(ValueError, "timed out"):
            ssh.command(self.client, "fixture", timeout=2)
        self.channel.close.assert_called_once()

    def test_disconnected_transport_returns_a_controlled_error(self):
        self.client.get_transport.return_value = None
        with self.assertRaisesRegex(ValueError, "SSH command"):
            ssh.command(self.client, "fixture")

    def test_interrupted_send_closes_the_session_without_disclosing_the_payload(self):
        self.channel.sendall.side_effect = EOFError("private output")
        with self.assertRaisesRegex(ValueError, "could not complete") as caught:
            ssh.command(self.client, "fixture", b"private input")
        self.assertNotIn("private", str(caught.exception))
        self.channel.close.assert_called_once()

    @patch.object(ssh, "command", return_value=(1, b"private output"))
    def test_failed_remote_script_never_includes_the_request_or_output(self, command):
        with self.assertRaisesRegex(ValueError, "preflight") as caught:
            ssh.script(self.client, "preflight.py", b"private request", entware=True, max_output=4096)
        self.assertNotIn("private", str(caught.exception))
        self.assertIn("/opt/bin", command.call_args.args[1])
        self.assertNotIn("private request", command.call_args.args[1])
        self.assertEqual(command.call_args.kwargs["max_output"], 4096)


class HostResolutionTest(unittest.TestCase):
    def test_missing_or_unusable_ssh_config_keeps_the_unresolved_inventory_name(self):
        for reply in (
            FileNotFoundError(), subprocess.TimeoutExpired("ssh", 3),
            subprocess.CompletedProcess([], 0, "port 22\n", ""),
            subprocess.CompletedProcess([], 0, "hostname ssh://bad.example\n", ""),
            subprocess.CompletedProcess([], 0, "hostname LAB.local.\n", ""),
        ):
            with (self.subTest(reply=reply),
                  patch.object(socket, "getaddrinfo", side_effect=socket.gaierror) as lookup,
                  patch.object(subprocess, "run", side_effect=[reply, reply])):
                self.assertEqual(host_resolution.ssh_destination("lab.local"), "lab.local")
                self.assertEqual(host_resolution.resolve_addresses("lab.local"), set())
                self.assertTrue(all(call.args[0] == "lab.local" for call in lookup.call_args_list))

    def test_reachable_inventory_name_takes_precedence_over_the_ssh_alias(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))]
        alias = subprocess.CompletedProcess([], 0, "hostname 192.0.2.2\n", "")
        with (patch.object(socket, "getaddrinfo", return_value=records),
              patch.object(subprocess, "run", return_value=alias)):
            self.assertEqual(host_resolution.ssh_destination("lab.local"), "lab.local")
            self.assertEqual([str(ip) for ip in host_resolution.resolve_addresses("lab.local")], ["192.0.2.1"])


class SSHTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_key = paramiko.RSAKey.generate(2048)
        cls.operator_key = paramiko.RSAKey.generate(2048)

    @contextmanager
    def server(self):
        server = TestServer(self.operator_key)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            stopped = threading.Event()

            def accept():
                with listener.accept()[0] as peer, paramiko.Transport(peer) as transport:
                    transport.add_server_key(self.host_key)
                    transport.start_server(server=server, event=threading.Event())
                    stopped.wait(5)

            thread = threading.Thread(target=accept, daemon=True)
            thread.start()
            try:
                yield port, server
            finally:
                stopped.set()
                thread.join(5)

    def known_hosts(self, directory, port, key, *, host="127.0.0.1"):
        path = Path(directory) / "known_hosts"
        path.write_text(f"[{host}]:{port} {key.get_name()} {key.get_base64()}\n")
        return path

    def test_only_supported_public_key_records_are_loaded(self):
        public = self.operator_key
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operator.pub"
            path.write_text(f"{public.get_name()} {public.get_base64()} operator@fixture\n")
            self.assertEqual(ssh.load_public_key(path), public)
            for record in (b"", b"x" * 32769, b"ssh-rsa not-base64", b"unknown AAAA",
                           b"ssh-rsa " + base64.b64encode(public.asbytes() + b"trailing")):
                with self.subTest(length=len(record)):
                    path.write_bytes(record)
                    with self.assertRaisesRegex(ValueError, "OpenSSH public key"):
                        ssh.load_public_key(path)

    def test_rejected_login_is_distinct_from_an_unreachable_host(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (port, server):
            path = self.known_hosts(directory, port, self.host_key)
            device = {"host": "127.0.0.1", "ssh_port": port, "ssh_user": "operator"}
            with (patch.object(ssh, "openssh_destination") as fallback, self.assertRaises(ssh.SSHAuthenticationError),
                  ssh.connect(device, path, password="rejected")):
                self.fail("An unauthenticated session cannot be used.")
            fallback.assert_not_called()
            self.assertEqual(server.attempts, ["password"])
            with (patch.object(socket, "getaddrinfo", side_effect=socket.gaierror()),
                  patch.object(ssh, "openssh_destination", return_value=None),
                  self.assertRaisesRegex(ValueError, "reachability"), ssh.connect(device, path, key=self.operator_key)):
                self.fail("A failed lookup cannot yield a session.")

    @patch.object(ssh.paramiko, "Agent")
    def test_missing_operator_identity_closes_the_agent_without_using_another_key(self, agent):
        agent.return_value.get_keys.return_value = [self.host_key]
        with self.assertRaisesRegex(ValueError, "matching operator"), ssh.agent_identity(self.operator_key):
            self.fail("The wrong identity cannot be used.")
        agent.return_value.close.assert_called_once()

    def test_preflight_validates_the_remote_report_before_sending_a_sudo_password(self):
        device = {"name": "lab", "profile": PROFILE, "ssh_user": "operator"}
        valid = {"uid": 1000, "os": {"ID": "debian", "VERSION_CODENAME": "trixie"},
                 "architecture": "aarch64", "services": dict.fromkeys(ssh.SERVICE_PORTS)}
        for facts in (None, {}, {**valid, "uid": False}, {**valid, "os": []},
                      {**valid, "services": {"goku": [], "komodo": None, "pangolin": None}}):
            with (self.subTest(facts=facts), patch.object(ssh, "script", return_value=json.dumps(facts).encode()),
                  patch.object(ssh, "command") as command):
                with self.assertRaises(ValueError):
                    ssh.inspect(None, device, dict.fromkeys(ssh.SERVICE_PORTS), "fixture", self.operator_key)
                command.assert_not_called()

    @patch.object(ssh, "command")
    def test_preflight_reports_unsupported_server_and_unavailable_sudo_without_a_key(self, command):
        device = {"name": "lab", "profile": "server", "ssh_user": "operator"}
        facts = {"uid": 1000, "os": {"ID": "debian", "VERSION_CODENAME": "bookworm"},
                 "architecture": "x86_64", "services": dict.fromkeys(ssh.SERVICE_PORTS)}
        command.return_value = (1, b"")
        with patch.object(ssh, "script", return_value=json.dumps(facts).encode()):
            report = ssh.inspect(None, device, dict.fromkeys(ssh.SERVICE_PORTS), None, None)
        self.assertEqual(report["sudo"], "unavailable")
        self.assertIsNone(report["operator_key"])
        self.assertTrue(any("server profile" in error for error in report["blockers"]))
        self.assertIn("No operator public key supplied.", report["blockers"])
        command.assert_called_once_with(None, "sudo -n -- true")

    @patch.object(ssh, "command", return_value=(0, b""))
    def test_passwordless_sudo_never_submits_the_password(self, command):
        self.assertEqual(ssh.sudo_access(None, 1000, "fixture"), "passwordless")
        command.assert_called_once_with(None, "sudo -n -- true")

    def test_bad_install_receipt_and_failed_key_command_leave_the_checkpoint_resumable(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            runs = RunStore(database)
            known_hosts = Path(directory) / "known_hosts"
            with (patch.object(ssh.paramiko, "Agent") as agent,
                  patch.object(ssh, "script", side_effect=[b"unknown", b"created"]) as install,
                  patch.object(ssh, "connect"), patch.object(ssh, "command") as verify):
                agent.return_value.get_keys.return_value = [self.operator_key]
                with self.assertRaisesRegex(ValueError, "unexpected result"):
                    ssh.enroll(None, device, known_hosts, self.operator_key, runs)
                failed = runs.show(runs.latest("lab")["id"])
                self.assertEqual(failed["resources"], [])
                self.assertEqual(failed["steps"][0]["last_failure"], "ssh-key-install")
                verify.return_value = (1, b"")
                with self.assertRaisesRegex(ValueError, "verification command"):
                    ssh.enroll(None, device, known_hosts, self.operator_key, runs)
                self.assertEqual(runs.latest("lab")["next_step"], "ssh")
                verify.return_value = (0, b"")
                resumed = ssh.enroll(None, device, known_hosts, self.operator_key, runs, reuse_key=True)
                self.assertEqual(resumed["resources"][0]["ownership"], "created")
                self.assertEqual(resumed["next_step"], "komodo-registration")
                verify.reset_mock()
                for complete in (True, False):
                    again = ssh.enroll(None, device, known_hosts, self.operator_key, runs, complete=complete)
                    self.assertEqual(again["id"], resumed["id"])
                verify.assert_called_once()
                self.assertEqual(install.call_count, 2)

    def test_enforces_trusted_host_before_sending_credentials(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (port, server):
            device = {"host": "127.0.0.1", "ssh_port": port, "ssh_user": "operator"}
            path = self.known_hosts(directory, port, self.operator_key)
            with (patch.object(ssh, "openssh_destination") as fallback,
                  self.assertRaisesRegex(ValueError, "host key does not match"),
                  ssh.connect(device, path, password="fixture-password")):
                self.fail("Must reject an unexpected host key.")
            fallback.assert_not_called()
            self.assertEqual(server.attempts, [])

    def test_supports_initial_password_and_independent_key_only_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            for method, credentials in [
                ("password", {"password": "fixture-password"}),
                ("key", {"key": self.operator_key}),
            ]:
                with self.subTest(method=method), self.server() as (port, server):
                    path = self.known_hosts(directory, port, self.host_key)
                    device = {"host": "127.0.0.1", "ssh_port": port, "ssh_user": "operator"}
                    with ssh.connect(device, path, **credentials) as client:
                        self.assertTrue(client.get_transport().is_authenticated())
                        self.assertEqual(ssh.command(client, "fixture", b"probe"), (0, b"PROBE"))
                    self.assertEqual(server.attempts, [method])

    def test_openssh_destination_fallback_uses_the_inventory_host_key(self):
        lookup = socket.getaddrinfo
        alias = "nas.local"

        def resolve(host, *args, **kwargs):
            if host == alias:
                raise socket.gaierror(socket.EAI_NONAME, "Fixture name does not resolve")
            return lookup(host, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            for trusted in (True, False):
                with self.subTest(trusted=trusted), self.server() as (port, server):
                    key = self.host_key if trusted else self.operator_key
                    known_hosts = self.known_hosts(directory, port, key, host=alias)
                    device = {"host": alias, "ssh_port": port, "ssh_user": "operator"}
                    config = subprocess.CompletedProcess([], 0, "hostname 127.0.0.1\nport 99\n", "")
                    with (patch.object(socket, "getaddrinfo", side_effect=resolve),
                          patch("onboardrr.host_resolution.subprocess.run", return_value=config) as command):
                        if trusted:
                            with ssh.connect(device, known_hosts, key=self.operator_key) as client:
                                self.assertTrue(client.get_transport().is_authenticated())
                        else:
                            with (self.assertRaisesRegex(ValueError, "host key does not match"),
                                  ssh.connect(device, known_hosts, key=self.operator_key)):
                                self.fail("An alias cannot bypass host-key checking.")
                        command.assert_called_once_with(
                            ["ssh", "-G", "--", alias], capture_output=True, text=True, timeout=3, check=True,
                        )
                    self.assertEqual(server.attempts, ["key"] if trusted else [])

    def test_unreachable_transport_prefers_the_openssh_destination_over_openbao(self):
        device = {"name": "lab", "host": "lab.local", "ssh_user": "operator"}
        dial = socket.create_connection
        for error in (TimeoutError(), OSError(errno.ENETUNREACH, "IPv6 unavailable")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory, self.server() as (port, server):
                device["ssh_port"] = port
                known = self.known_hosts(directory, port, self.host_key, host=device["host"])
                with (patch.object(socket, "create_connection", side_effect=[error, dial(("127.0.0.1", port))]) as tcp,
                      patch.object(ssh, "openssh_destination", return_value="gateway.example"),
                      patch.object(ssh, "stored_host_ipv4") as stored,
                      ssh.connect(device, known, key=self.operator_key)):
                    self.assertEqual([call.args[0] for call in tcp.call_args_list],
                                     [("lab.local", port), ("gateway.example", port)])
                    stored.assert_not_called()
                    self.assertEqual(server.attempts, ["key"])

    def test_openbao_lan_fallback_uses_only_the_inventory_key_before_password_authentication(self):
        lookup = socket.getaddrinfo

        def resolve(host, *args, **kwargs):
            if host == "lab.local":
                raise socket.gaierror(socket.EAI_NONAME, "No mDNS record")
            self.assertEqual(host, "192.168.1.15")
            return lookup("127.0.0.1", *args, **kwargs)

        for trusted in (True, False):
            with self.subTest(trusted=trusted), tempfile.TemporaryDirectory() as directory, self.server() as (port, server):
                device = {"name": "lab", "host": "lab.local", "ssh_user": "operator", "ssh_port": port}
                key = self.host_key if trusted else self.operator_key
                known = self.known_hosts(directory, port, key, host="lab.local")
                with (patch.object(socket, "getaddrinfo", side_effect=resolve),
                      patch.object(ssh, "openssh_destination", return_value=None),
                      patch("onboardrr.secrets.configured_openbao") as configured):
                    read = configured.return_value.fields_with_version
                    read.return_value = {"value": "192.168.1.15"}, 1
                    if trusted:
                        with ssh.connect(device, known, password="fixture-password") as client:
                            self.assertTrue(client.get_transport().is_authenticated())
                    else:
                        with (self.assertRaisesRegex(ValueError, "host key does not match"),
                              ssh.connect(device, known, password="fixture-password")):
                            self.fail("An address in OpenBao cannot authorize a different server.")
                    configured.assert_called_once_with(mount="hosts")
                    read.assert_called_once_with("lab/IP", "value")
                    self.assertEqual(server.attempts, ["password"] if trusted else [])

    def test_unavailable_or_non_lan_openbao_values_never_become_ssh_destinations(self):
        device = {"name": "lab", "host": "lab.local", "ssh_user": "operator", "ssh_port": 22}
        with tempfile.TemporaryDirectory() as directory:
            known = self.known_hosts(directory, 22, self.host_key, host="lab.local")
            for value in (None, "127.0.0.1", "169.254.169.254", "203.0.113.42"):
                message = "reachability" if value is None else "private LAN"
                with (self.subTest(value=value), patch.object(socket, "create_connection", side_effect=TimeoutError) as dial,
                      patch.object(ssh, "openssh_destination", return_value=None),
                      patch.object(ssh, "stored_host_ipv4", return_value=value),
                      self.assertRaisesRegex(ValueError, message),
                      ssh.connect(device, known, key=self.operator_key)):
                    self.fail("No valid SSH destination was available.")
                dial.assert_called_once_with(("lab.local", 22), timeout=8)

    def test_no_openbao_substitution_for_an_explicit_host_or_a_local_permission_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            known = self.known_hosts(directory, 22, self.host_key)
            for host, error in (("elsewhere.local", socket.gaierror()), ("lab.local", PermissionError())):
                device = {"name": "lab", "host": host, "ssh_user": "operator", "ssh_port": 22}
                with (self.subTest(host=host), patch.object(socket, "create_connection", side_effect=error) as dial,
                      patch.object(ssh, "openssh_destination", return_value=None),
                      patch.object(ssh, "stored_host_ipv4") as stored,
                      self.assertRaisesRegex(ValueError, "reachability"),
                      ssh.connect(device, known, key=self.operator_key)):
                    self.fail("An explicit address or permission error must not trigger an OpenBao lookup.")
                stored.assert_not_called()
                dial.assert_called_once_with((host, 22), timeout=8)

    def test_preflight_reports_supported_profile_and_service_blockers(self):
        device = {"name": "lab", "profile": PROFILE, "ssh_user": "operator"}
        facts = {
            "os": {"ID": "debian", "VERSION_CODENAME": "trixie"},
            "architecture": "aarch64",
            "home_free_bytes": 4 * 1024 ** 3,
            "root_free_bytes": 4 * 1024 ** 3,
            "uid": 1000,
            "services": {"goku": {"445": True, "2049": False}, "komodo": None, "pangolin": {"443": True}},
        }
        with (
            patch.object(ssh, "script", return_value=json.dumps(facts).encode()),
            patch.object(ssh, "command", side_effect=[(1, b""), (0, b"")]),
        ):
            result = ssh.inspect(None, device, dict.fromkeys(ssh.SERVICE_PORTS), "secret", self.operator_key)
        self.assertEqual(result["sudo"], "password")
        self.assertEqual(result["blockers"], [
            "The target could not reach all required goku ports.",
            "No komodo endpoint configured.",
        ])
        self.assertNotIn("secret", json.dumps(result))

    def test_zero_platform_uses_the_server_profile(self):
        device = {"name": "zero", "profile": "server", "ssh_user": "operator"}
        facts = {
            "os": {"ID": "linuxmint", "VERSION_CODENAME": "xia", "UBUNTU_CODENAME": "noble"},
            "architecture": "x86_64",
            "uid": 0,
            "services": {name: {str(port): True for port in ports} for name, ports in ssh.SERVICE_PORTS.items()},
        }
        with patch.object(ssh, "script", return_value=json.dumps(facts).encode()):
            server = ssh.inspect(None, device, dict.fromkeys(ssh.SERVICE_PORTS), None, self.operator_key)
            pi = ssh.inspect(None, {**device, "profile": PROFILE}, dict.fromkeys(ssh.SERVICE_PORTS), None, self.operator_key)
        self.assertEqual(server["blockers"], [])
        self.assertIn("The Raspberry Pi profile requires Trixie ARM64.", pi["blockers"])

    def test_failed_verification_can_resume_without_losing_key_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "inventory.sqlite3"
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            runs = RunStore(database)
            known_hosts = Path(directory) / "known_hosts"
            with (
                patch.object(ssh.paramiko, "Agent") as agent,
                patch.object(ssh, "script", side_effect=[b"created", b"reused"]),
                patch.object(ssh, "connect") as verify,
                patch.object(ssh, "command", return_value=(0, b"")),
            ):
                agent.return_value.get_keys.return_value = [self.operator_key]
                verify.side_effect = ValueError("Key verification failed.")
                with self.assertRaisesRegex(ValueError, "Key verification failed"):
                    ssh.enroll(None, device, known_hosts, self.operator_key, runs)
                failed = runs.show(runs.open("lab")["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["steps"][0]["last_failure"], "ssh-key-verify")
                verify.side_effect = None
                resumed = ssh.enroll(None, device, known_hosts, self.operator_key, runs)
                verify.assert_called_with(device, known_hosts, key=self.operator_key)
                self.assertEqual(resumed["next_step"], "komodo-registration")
                self.assertEqual(resumed["resources"][0]["ownership"], "created")

    def test_password_bootstrap_installs_the_key_before_service_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "inventory.sqlite3"
            hosts = path / "known_hosts"
            public_key = path / "operator.pub"
            public_key.write_text(f"{self.operator_key.get_name()} {self.operator_key.get_base64()}\n")
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            arguments = [
                "onboardrr", "--database", str(database), "bootstrap-key", "lab",
                "--known-hosts", str(hosts), "--public-key", str(public_key), "--password-stdin",
            ]
            output = StringIO()
            with (
                patch("sys.argv", arguments),
                patch("sys.stdin", StringIO("fixture-password\n")),
                patch("sys.stdout", output),
                patch.object(ssh, "connect") as connect,
                patch.object(ssh.paramiko, "Agent") as agent,
                patch.object(ssh, "script", return_value=b"created") as install,
                patch.object(ssh, "command", return_value=(0, b"")),
                patch.object(ssh, "inspect") as inspect,
            ):
                agent.return_value.get_keys.return_value = [self.operator_key]
                self.assertEqual(main(), 0)
                inspect.assert_not_called()
                install.assert_called_once()
                self.assertEqual(connect.call_count, 2)
                self.assertEqual(connect.call_args_list[0].kwargs, {"password": "fixture-password"})
                connect.assert_called_with(device, hosts, key=self.operator_key)
            result = json.loads(output.getvalue())
            self.assertTrue(result["key_verified"])
            self.assertNotIn("fixture-password", output.getvalue())
            run = RunStore(database).show(result["run_id"])
            self.assertEqual(run["next_step"], "ssh")
            self.assertEqual(run["resources"][0]["ownership"], "created")

    def test_preflight_can_reuse_the_verified_key_without_an_ssh_password(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "inventory.sqlite3"
            public_key = path / "operator.pub"
            public_key.write_text(f"{self.operator_key.get_name()} {self.operator_key.get_base64()}\n")
            device = Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            arguments = [
                "onboardrr", "--database", str(database), "preflight", "lab",
                "--public-key", str(public_key), "--use-key",
            ]
            with (
                patch("sys.argv", arguments),
                patch("sys.stdout", StringIO()),
                patch("onboardrr.cli_hosts.getpass.getpass") as prompt,
                patch.object(ssh, "connect") as connect,
                patch.object(ssh.paramiko, "Agent") as agent,
                patch.object(ssh, "inspect", return_value={"blockers": []}) as inspect,
            ):
                agent.return_value.get_keys.return_value = [self.operator_key]
                self.assertEqual(main(), 0)
                prompt.assert_not_called()
                connect.assert_called_once_with(device, Path.home() / ".ssh/known_hosts", key=self.operator_key)
                self.assertIsNone(inspect.call_args.args[3])

    def test_ssh_only_validates_the_checkpoint_without_sudo_or_central_services(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "inventory.sqlite3"
            public_key = path / "operator.pub"
            public_key.write_text(f"{self.operator_key.get_name()} {self.operator_key.get_base64()}\n")
            Inventory(database).add("lab", "lab.local", "operator", 22, PROFILE)
            arguments = [
                "--database", str(database), "preflight", "lab",
                "--public-key", str(public_key), "--use-key", "--ssh-only",
            ]
            runs = RunStore(database)
            run = runs.open("lab")
            output = StringIO()
            with (
                patch("sys.stdout", output),
                patch.object(ssh, "connect"),
                patch.object(ssh.paramiko, "Agent") as agent,
                patch.object(ssh, "command", return_value=(0, b"")) as command,
                patch.object(ssh, "inspect") as inspect,
                patch.object(ssh, "script") as script,
                patch("onboardrr.cli_hosts.sudo_password") as sudo,
            ):
                agent.return_value.get_keys.return_value = [self.operator_key]
                self.assertEqual(main(arguments), 0)
                self.assertTrue(json.loads(output.getvalue())["key_verified"])
                self.assertEqual(runs.show(run["id"])["next_step"], "ssh")
                self.assertEqual(main([*arguments, "--apply-key"]), 0)
                inspect.assert_not_called()
                script.assert_not_called()
                sudo.assert_not_called()
                self.assertEqual([call.args[1] for call in command.call_args_list], ["true", "true"])
            updated = runs.show(run["id"])
            self.assertEqual(updated["next_step"], "komodo-registration")
            self.assertEqual(updated["resources"][0]["ownership"], "reused")
