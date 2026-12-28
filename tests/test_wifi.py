import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from base64 import b64decode
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from onboardrr.__main__ import main, wifi_command
from onboardrr.http_json import HttpStatusError
from onboardrr.secrets import publish_host_ipv4
from onboardrr.tui import command_args
from onboardrr.wifi import (
    configure_wifi,
    disable_wifi,
    network_profile,
    sync_host_network,
)

ANSIBLE = shutil.which("ansible-playbook", path=f"{Path(sys.executable).parent}{os.pathsep}{os.defpath}")
WIFI_PLAYBOOK = Path(__file__).resolve().parents[1] / "provisioning/wifi.yml"


class WifiTest(unittest.TestCase):
    def test_keyfile_has_expected_wpa2_key_and_preserves_ssid_bytes(self):
        result = network_profile("lab", "profile-id", "wlan0", "IEEE", "password")
        self.assertIn(b"ssid=73;69;69;69;\n", result)
        self.assertIn(b"psk=f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e\n", result)
        self.assertNotIn(b"password", result)
        self.assertIn(b"route-metric=32766", result)

    def test_accepts_raw_psk_and_rejects_invalid_credentials(self):
        raw = "AB" * 32
        self.assertIn(f"psk={raw.lower()}".encode(), network_profile("lab", "id", "wlan0", "ssid", raw))
        for ssid, password in [("x" * 33, "password"), ("", "password"), ("ssid", "short")]:
            with self.subTest(ssid=ssid, password=password), self.assertRaises(ValueError):
                network_profile("lab", "id", "wlan0", ssid, password)

    def test_preview_has_no_secret_and_apply_reuses_the_same_profile(self):
        device = {"id": "sample-id", "name": "lab"}
        hosts = Path("known_hosts")
        with patch("onboardrr.wifi.run_playbook") as playbook:
            configure_wifi(device, hosts, "wlan0")
            preview = playbook.call_args
            configure_wifi(device, hosts, "wlan0", credentials=("IEEE", "password"))
            applied = playbook.call_args
        self.assertTrue(preview.kwargs["check"])
        self.assertFalse(applied.kwargs["check"])
        self.assertEqual(preview.args[2], "wifi.yml")
        self.assertNotIn("onboardrr_wifi_profile_b64", preview.args[3])
        self.assertEqual(preview.args[3]["onboardrr_wifi_path"], applied.args[3]["onboardrr_wifi_path"])
        profile = b64decode(applied.args[3]["onboardrr_wifi_profile_b64"])
        self.assertEqual(applied.args[3]["onboardrr_wifi_profile_checksum"], sha256(profile).hexdigest())

    def test_rejects_untrusted_interface_values(self):
        device, hosts = {"id": "sample-id", "name": "lab"}, Path("known_hosts")
        with patch("onboardrr.wifi.run_playbook") as playbook, patch("onboardrr.wifi.run_ssh_probe") as probe:
            with self.assertRaisesRegex(ValueError, "valid Wi-Fi interface"):
                configure_wifi(device, hosts, "wlan0\n[ipv4]")
            with self.assertRaisesRegex(ValueError, "valid Wi-Fi interface"):
                sync_host_network(device, hosts, "wlan0\n", apply=False)
            playbook.assert_not_called()
            probe.assert_not_called()

    def test_invalid_band_or_missing_sync_credentials_fail_before_contacting_the_host(self):
        device, hosts = {"id": "sample-id", "name": "lab"}, Path("known_hosts")
        with patch("onboardrr.wifi.run_playbook") as playbook, patch("onboardrr.wifi.run_ssh_probe") as probe:
            with self.assertRaisesRegex(ValueError, "2G or 5G"):
                configure_wifi(device, hosts, "wlan0", band="6G")
            with self.assertRaisesRegex(ValueError, "OpenBao"):
                sync_host_network(device, hosts, "wlan0", apply=True)
            playbook.assert_not_called()
            probe.assert_not_called()

    def test_bands_get_separate_profiles_and_can_replace_the_legacy_active_profile(self):
        device = {"id": "sample-id", "name": "lab"}
        with patch("onboardrr.wifi.run_playbook") as playbook:
            for band in (None, "2G", "5G"):
                configure_wifi(device, Path("known_hosts"), "wlan0", credentials=("same-ssid", "password"), band=band)
            legacy, low, high = [call.args[3] for call in playbook.call_args_list]
        identifiers = {item["onboardrr_wifi_uuid"] for item in (legacy, low, high)}
        self.assertEqual(len(identifiers), 3)
        for settings, selected in ((low, "bg"), (high, "a")):
            self.assertEqual(set(settings["onboardrr_wifi_switchable_uuids"]), identifiers)
            self.assertIn(f"\nband={selected}\n".encode(), b64decode(settings["onboardrr_wifi_profile_b64"]))
        self.assertNotIn(b"\nband=", b64decode(legacy["onboardrr_wifi_profile_b64"]))

    @patch("onboardrr.__main__.Inventory")
    @patch("onboardrr.cli_hosts.configure_wifi", return_value={})
    @patch("onboardrr.cli_hosts.configured_openbao")
    def test_cli_reads_only_the_selected_openbao_path(self, secret_store, configure, inventory):
        inventory.return_value.get.return_value = {"name": "lab", "profile": "raspberry-pi"}
        for band in ("2G", "5G"):
            with self.subTest(band=band):
                secret_store.return_value.read.reset_mock()
                secret_store.return_value.read.return_value = ("example", "fixture-password")
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(["wifi", "lab", "--band", band.lower(), "--apply"]), 0)
                secret_store.return_value.read.assert_called_once_with(
                    f"deployments/wifi/{band}", "ssid", "psk",
                )
                self.assertEqual(configure.call_args.kwargs["band"], band)
        secret_store.return_value.read.reset_mock()
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["wifi", "lab", "--band", "5G"]), 0)
        secret_store.return_value.read.assert_not_called()

    @patch("onboardrr.cli_hosts.configured_openbao")
    def test_missing_legacy_entry_prompts_for_a_band(self, secret_store):
        inventory = Mock()
        inventory.get.return_value = {"name": "lab", "profile": "raspberry-pi"}
        secret_store.return_value.read.side_effect = HttpStatusError("OpenBao", "KV read", 404)
        with self.assertRaisesRegex(ValueError, "--band 2G or --band 5G"):
            wifi_command(SimpleNamespace(device="lab", apply=True, band=None, disable=False, sync=False), inventory)

    def test_enable_publishes_the_wireless_address_instead_of_the_ssh_address(self):
        network = {"route": "eth0", "local": "192.0.2.2", "links": {
            "eth0": {"type": "ethernet", "addresses": ["192.0.2.2"]},
            "wlan0": {"type": "wifi", "addresses": ["192.0.2.3"]},
        }}
        device = {"id": "sample-id", "name": "lab"}
        with (patch("onboardrr.wifi.run_playbook", return_value={"mode": "apply"}),
              patch("onboardrr.wifi.probe_network", return_value=network),
              patch("onboardrr.wifi.publish_host_ipv4") as publish):
            bao = Mock()

            def redeploy(host, address):
                publish.assert_called_once_with(bao, "lab", "192.0.2.3")
                self.assertEqual((host, address), (device, "192.0.2.3"))
                return {"redeployed_stacks": ["monitoring"]}

            result = configure_wifi(device, Path("known_hosts"), "wlan0", credentials=("ssid", "password"),
                                    host_bao=bao, redeploy=redeploy)
        publish.assert_called_once_with(bao, "lab", "192.0.2.3")
        self.assertEqual(result["openbao_path"], "hosts/lab/IP")
        self.assertEqual(result["redeployed_stacks"], ["monitoring"])

    def test_activation_cannot_publish_another_adapters_address_when_dhcp_is_pending(self):
        network = {"radio": "enabled", "links": {
            "wlan0": {"type": "wifi", "addresses": ["192.0.2.3"]},
            "wlan1": {"type": "wifi", "addresses": []},
        }}
        bao, redeploy = Mock(), Mock()
        with (patch("onboardrr.wifi.run_playbook", return_value={"mode": "apply"}),
              patch("onboardrr.wifi.run_ssh_probe", return_value=network),
              self.assertRaisesRegex(ValueError, "active Wi-Fi IPv4")):
            configure_wifi({"id": "sample-id", "name": "lab"}, Path("known_hosts"), "wlan1",
                           credentials=("ssid", "password"), host_bao=bao, redeploy=redeploy)
        self.assertFalse(bao.mock_calls)
        redeploy.assert_not_called()

    def test_disable_preview_finds_the_first_verified_wired_address_and_never_switches(self):
        device, hosts = {"name": "lab"}, Path("known_hosts")
        addresses = ["192.0.2.2", "192.0.2.4", "192.0.2.5"]
        initial = {"radio": "enabled", "links": {
            "wlan0": {"type": "wifi", "addresses": ["192.0.2.3"]},
            "eth1": {"type": "ethernet", "addresses": addresses},
        }}
        wired = {**initial, "route": "eth1", "local": addresses[-1]}
        with (patch("onboardrr.wifi.run_ssh_probe", side_effect=[initial, ValueError("unreachable"), wired, wired]) as probe,
              patch("onboardrr.wifi.run_playbook") as runner):
            preview = disable_wifi(device, hosts, apply=False)
        self.assertEqual([call.kwargs["address"] for call in probe.call_args_list], [None, *addresses])
        self.assertEqual((preview["mode"], preview["ethernet_interface"], preview["ipv4"]),
                         ("check", "eth1", addresses[-1]))
        runner.assert_not_called()

    def test_disable_requires_and_keeps_verified_ethernet_before_syncing_the_address(self):
        links = {"eth0": {"type": "ethernet", "addresses": ["192.0.2.2"]}}
        initial = {"route": "wlan0", "local": "192.0.2.3", "links": links, "radio": "enabled"}
        wired = {**initial, "route": "eth0", "local": "192.0.2.2"}
        device, hosts, bao = {"name": "lab"}, Path("known_hosts"), Mock()
        with (patch("onboardrr.wifi.probe_network") as probe,
              patch("onboardrr.wifi.run_playbook", side_effect=lambda *args, **kwargs: {"mode": "apply"}) as runner,
              patch("onboardrr.wifi.publish_host_ipv4") as publish):
            probe.side_effect = [initial, {**wired, "route": "wlan0"}]
            with self.assertRaisesRegex(ValueError, "Connect Ethernet"):
                disable_wifi(device, hosts, apply=True, host_bao=bao)
            runner.assert_not_called()
            publish.assert_not_called()
            probe.side_effect = [initial, wired, wired]
            with self.assertRaisesRegex(ValueError, "Wi-Fi disabled"):
                disable_wifi(device, hosts, apply=True, host_bao=bao)
            publish.assert_not_called()
            probe.side_effect = [initial, wired, {**wired, "radio": "disabled"}]
            result = disable_wifi(device, hosts, apply=True, host_bao=bao)
            probe.side_effect = [initial, wired, {**wired, "radio": "disabled"}]
            refresh = Mock()
            offline = disable_wifi(device, hosts, apply=True, redeploy=refresh)
            self.assertEqual(offline, {"mode": "apply", "ipv4": "192.0.2.2"})
            refresh.assert_not_called()
        self.assertEqual(runner.call_args.args[2], "wifi-disable.yml")
        self.assertEqual(runner.call_args.kwargs["address"], "192.0.2.2")
        self.assertEqual(result["ipv4"], "192.0.2.2")
        publish.assert_called_once_with(bao, "lab", "192.0.2.2")

    def test_host_ip_patches_with_a_version_and_is_idempotent(self):
        bao = Mock()
        bao.fields_with_version.side_effect = [({"value": "192.0.2.2"}, 5), ({"value": "192.0.2.3"}, 6)]
        bao.read.return_value = ("192.0.2.3",)
        publish_host_ipv4(bao, "lab", "192.0.2.3")
        publish_host_ipv4(bao, "lab", "192.0.2.3")
        bao.patch.assert_called_once_with("lab/IP", {"value": "192.0.2.3"}, version=5)

    def test_maintenance_sync_uses_current_connections_without_running_a_playbook(self):
        host, known_hosts, bao = {"name": "lab"}, Path("known_hosts"), Mock()
        network = {"radio": "enabled", "route": "eth0", "local": "192.0.2.2", "links": {
            "eth0": {"type": "ethernet", "addresses": ["192.0.2.2"]},
            "wlan0": {"type": "wifi", "addresses": ["192.0.2.3"]},
        }}
        with (patch("onboardrr.wifi.probe_network", return_value=network) as probe,
              patch("onboardrr.wifi.run_playbook") as playbook,
              patch("onboardrr.wifi.publish_host_ipv4") as publish):
            redeploy = Mock(return_value={"redeployed_stacks": ["monitoring"]})
            preview = sync_host_network(host, known_hosts, "wlan0", apply=False, host_bao=bao, redeploy=redeploy)
            self.assertEqual((preview["connection_type"], preview["ipv4"]), ("wifi", "192.0.2.3"))
            publish.assert_not_called()
            redeploy.assert_not_called()
            result = sync_host_network(host, known_hosts, "wlan0", apply=True, host_bao=bao, redeploy=redeploy)
            self.assertEqual(result["redeployed_stacks"], ["monitoring"])
            publish.assert_called_once_with(bao, "lab", "192.0.2.3")
            redeploy.assert_called_once_with(host, "192.0.2.3")
            probe.return_value = {**network, "radio": "disabled"}
            wired = sync_host_network(host, known_hosts, "wlan0", apply=True, host_bao=bao, redeploy=redeploy)
            self.assertEqual((wired["interface"], wired["ipv4"]), ("eth0", "192.0.2.2"))
            publish.assert_called_with(bao, "lab", "192.0.2.2")
            playbook.assert_not_called()

    def test_maintenance_resumes_after_storage_vault_and_stack_failures_without_rewriting_the_ip(self):
        host, hosts, bao = {"name": "lab"}, Path("known_hosts"), Mock()
        address, nfs_client = "192.0.2.3", "192.0.2.2"
        desired = {"value": address, "nas_client_ipv4": nfs_client}
        network = {"radio": "enabled", "links": {"wlan0": {"type": "wifi", "addresses": [address]}}}
        synced = {"storage_ip_sync": {"nfs_client": nfs_client}}
        storage = Mock(side_effect=[ValueError("NFS unavailable"), synced, synced, synced])
        refresh = Mock(side_effect=[ValueError("Core restarting"), {"redeployed_stacks": ["web"]}])

        def sync():
            return sync_host_network(host, hosts, "wlan0", apply=True, host_bao=bao, storage_sync=storage,
                                     redeploy=refresh)

        with patch("onboardrr.wifi.run_ssh_probe", return_value=network):
            self.assertIn("NFS unavailable", sync()["blockers"][0])
            self.assertFalse(bao.mock_calls)
            bao.fields_with_version.side_effect = [
                HttpStatusError("OpenBao", "KV read", 403), ({"value": "192.0.2.1"}, 5), (desired, 6),
            ]
            with self.assertRaisesRegex(ValueError, "OpenBao sync failed.*hosts/data/lab/IP"):
                sync()
            refresh.assert_not_called()
            bao.read.return_value = (address, nfs_client)
            partial = sync()
            self.assertEqual(partial["openbao_path"], "hosts/lab/IP")
            self.assertIn("Core restarting", partial["blockers"][0])
            self.assertEqual(sync()["redeployed_stacks"], ["web"])
        storage.assert_called_with(host, address, apply=True)
        bao.patch.assert_called_once_with("lab/IP", desired, version=5)
        self.assertEqual(refresh.call_count, 2)
        refresh.assert_called_with(host, address)

    @patch("onboardrr.__main__.Inventory")
    @patch("onboardrr.cli_hosts.sync_host_network", return_value={})
    @patch("onboardrr.cli_hosts.configured_openbao")
    def test_sync_maintenance_action_uses_only_the_host_mount(self, secret_store, sync, inventory):
        device = {"name": "lab", "profile": "raspberry-pi"}
        inventory.return_value.get.return_value = device
        args = command_args("wifi-sync", device, "", apply=True, known_hosts="known_hosts")
        self.assertEqual(args, ["wifi", "lab", "--sync", "--known-hosts", "known_hosts", "--apply"])
        with redirect_stdout(StringIO()):
            self.assertEqual(main(args), 0)
        secret_store.assert_called_once_with(mount="hosts")
        sync.assert_called_once()

    @patch("onboardrr.__main__.Inventory")
    @patch("onboardrr.cli_hosts.disable_wifi", return_value={})
    @patch("onboardrr.cli_hosts.configured_openbao")
    def test_disable_cli_does_not_load_wifi_credentials(self, secret_store, disable, inventory):
        inventory.return_value.get.return_value = {"name": "lab", "profile": "raspberry-pi"}
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["wifi", "lab", "--disable", "--apply"]), 0)
        secret_store.assert_called_once_with(mount="hosts")
        disable.assert_called_once()
        self.assertTrue(disable.call_args.kwargs["apply"])

    @unittest.skipUnless(ANSIBLE, "Ansible is required to exercise the Ethernet switch")
    def test_disable_playbook_refuses_a_wireless_management_route(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = {
                "ip": '#!/bin/sh\nprintf \'[{"dev":"%s"}]\\n\' "$WIFI_FIXTURE_ROUTE"\n',
                "nmcli": '#!/bin/sh\nif test "$*" = "radio wifi off"; then\n'
                         '    printf "disabled\\n" > "$WIFI_FIXTURE_RADIO"\nelse\n'
                         '    cat "$WIFI_FIXTURE_RADIO"\nfi\n',
            }
            for name, source in scripts.items():
                script = root / name
                script.write_text(source)
                script.chmod(0o700)
            radio = root / "radio"
            variables = {"ansible_python_interpreter": sys.executable, "ansible_become": False,
                         "onboardrr_ethernet_interface": "eth0", "onboardrr_ethernet_address": "192.0.2.2"}
            variables_path = root / "vars.yml"
            variables_path.write_text(yaml.safe_dump(variables))
            command = [ANSIBLE, "-i", "localhost,", "-c", "local", str(WIFI_PLAYBOOK.with_name("wifi-disable.yml")),
                       "-e", f"@{variables_path}"]
            for route, expected in (("wlan0", "enabled"), ("eth0", "disabled")):
                with self.subTest(route=route):
                    radio.write_text("enabled\n")
                    environment = {**os.environ, "PATH": f"{root}{os.pathsep}{os.defpath}",
                                   "SSH_CONNECTION": "192.0.2.1 45678 192.0.2.2 22",
                                   "WIFI_FIXTURE_RADIO": str(radio), "WIFI_FIXTURE_ROUTE": route}
                    result = subprocess.run(command, cwd=root, env=environment, capture_output=True,
                                            text=True, timeout=35, check=False)
                    self.assertEqual(result.returncode, 0 if route == "eth0" else 2, result.stdout + result.stderr)
                    self.assertEqual(radio.read_text().strip(), expected)

    def run_activation_tasks(self, root, task_name, variables, *, fail_after=False):
        tasks = yaml.safe_load(WIFI_PLAYBOOK.read_text())[0]["tasks"]
        apply = next(task["block"] for task in tasks if task["name"] == "Apply Wi-Fi only with wired access")
        install = next(task for task in apply if task["name"] == "Install and verify the Wi-Fi profile")
        selected = next(task for task in install["block"] if task["name"].startswith(task_name))
        fixture = root / "fixture.yml"
        fixture.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "environment": {"WIFI_FIXTURE": str(root), "PATH": f"{root}{os.pathsep}{os.defpath}"},
            "vars": {"ansible_python_interpreter": sys.executable, "onboardrr_wifi_interface": "wlan0", **variables},
            "tasks": [{"block": [selected, {"ansible.builtin.assert": {"that": not fail_after}}],
                       "rescue": install["rescue"], "always": install["always"]}],
        }]))
        return subprocess.run([ANSIBLE, "-i", "localhost,", str(fixture)], cwd=root,
                              capture_output=True, text=True, timeout=35, check=False)

    @unittest.skipUnless(ANSIBLE, "Ansible is required to exercise the Wi-Fi band switch")
    def test_failed_band_switch_removes_only_the_new_profile_and_reconnects_the_old_one(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = root / "new.nmconnection"
        profile.write_text("fixture")
        nmcli = root / "nmcli"
        nmcli.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$WIFI_FIXTURE/commands"
case "$*" in
    '--wait 25 connection up uuid new ifname wlan0') exit 1 ;;
    'connection delete uuid new'|'--wait 25 connection up uuid previous ifname wlan0') ;;
    *) exit 1 ;;
esac
""")
        nmcli.chmod(0o700)
        result = self.run_activation_tasks(root, "Activate the profile", {
            "onboardrr_wifi_uuid": "new", "onboardrr_wifi_previous_uuid": "previous",
            "onboardrr_wifi_connections": {"stdout_lines": ["previous:wlan0"]},
            "onboardrr_wifi_copy": {"changed": True}, "onboardrr_wifi_path": str(profile),
        })
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual((root / "commands").read_text().splitlines(), [
            "--wait 25 connection up uuid new ifname wlan0", "connection delete uuid new",
            "--wait 25 connection up uuid previous ifname wlan0",
        ])
        self.assertFalse(profile.exists())
        self.assertNotIn("previous Wi-Fi profile could not be restored", result.stdout)

    @unittest.skipUnless(ANSIBLE, "Ansible is required to exercise the Wi-Fi radio tasks")
    def test_disabled_radio_is_enabled_and_rolled_back_if_activation_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nmcli = root / "nmcli"
            nmcli.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$WIFI_FIXTURE/commands"
case "$*" in
    '-g GENERAL.AUTOCONNECT device show wlan0') printf 'yes\\n' ;;
    'radio wifi on') printf 'enabled\\n' > "$WIFI_FIXTURE/radio" ;;
    'radio wifi off') printf 'disabled\\n' > "$WIFI_FIXTURE/radio" ;;
    'radio wifi') cat "$WIFI_FIXTURE/radio" ;;
    'device set wlan0 autoconnect yes'|'device set wlan0 autoconnect no') ;;
    *) exit 1 ;;
esac
""")
            nmcli.chmod(0o700)
            for activation_fails in (False, True):
                with self.subTest(activation_fails=activation_fails):
                    (root / "radio").write_text("disabled\n")
                    (root / "commands").write_text("")
                    result = self.run_activation_tasks(root, "Enable the Wi-Fi radio", {
                        "onboardrr_wifi_radio": {"stdout": "disabled"}, "onboardrr_wifi_previous_uuid": "",
                    }, fail_after=activation_fails)
                    self.assertEqual(result.returncode, 2 if activation_fails else 0, result.stdout + result.stderr)
                    self.assertEqual((root / "radio").read_text(), "disabled\n" if activation_fails else "enabled\n")
                    self.assertEqual((root / "commands").read_text().splitlines(), [
                        "-g GENERAL.AUTOCONNECT device show wlan0", "device set wlan0 autoconnect no",
                        "radio wifi on", "radio wifi", *(["radio wifi off"] if activation_fails else []),
                        "device set wlan0 autoconnect yes",
                    ])
