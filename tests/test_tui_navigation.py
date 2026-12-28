"""Exercise keyboard navigation and recovery in a local Textual session."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from textual.widgets import Button, Input, OptionList, Select, SelectionList, Static

from onboardrr.inventory import NAS_PROFILE, PROFILE, SERVER_PROFILE, Inventory
from onboardrr.runs import RunStore
from onboardrr.tui import (
    CUSTOM_SSH_KEY,
    AddDeviceScreen,
    DeviceProfileScreen,
    ExecutionPrompt,
    OnboardrrApp,
)


class NavigationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ONBOARDRR_TUI_PUBLIC_KEY": str(root / "test.pub")}))
        self.database = root / "inventory.sqlite3"
        self.inventory = Inventory(self.database)
        self.app = OnboardrrApp(self.database)

    async def test_palette_search_uses_profile_actions_and_opens_without_running_them(self):
        app = self.app
        self.inventory.add("alpha", None, "operator", 22, PROFILE)
        self.inventory.add("beta", None, "operator", 22, NAS_PROFILE)
        launch = self.enterContext(patch.object(app, "launch"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#search-actions")
            search = app.screen.query_one("#palette-search", Input)
            choices = app.screen.query_one("#palette-actions", OptionList)
            search.value = "wifi"
            await pilot.pause()
            self.assertEqual(choices.highlighted_option.id, "wifi")
            await pilot.press("down")
            self.assertTrue(search.has_focus)
            self.assertEqual(choices.highlighted_option.id, "wifi-disable")
            await pilot.press("up", "enter")
            self.assertEqual((app.section, app.selected_action), ("maintenance", "wifi"))
            self.assertTrue(app.query_one("#wifi-band").has_focus)
            await pilot.press("ctrl+p")
            app.screen.query_one("#palette-search", Input).value = "bluetooth"
            await pilot.pause()
            await pilot.press("enter")
            self.assertEqual((app.section, app.selected_action), ("guide", "bluetooth"))
            self.assertTrue(app.query_one("#command").display)
            await pilot.press("f3", "down", "ctrl+p")
            self.assertEqual(app.device_name, "beta")
            search = app.screen.query_one("#palette-search", Input)
            search.value = "usb"
            await pilot.pause()
            self.assertEqual(app.screen.query_one("#palette-actions", OptionList).option_count, 0)
            await pilot.press("down", "enter")
            self.assertTrue(search.has_focus)
            search.value = "zerobyte restore"
            await pilot.pause()
            await pilot.press("enter")
            self.assertEqual(app.selected_action, "zerobyte-restore")
            launch.assert_not_called()

    async def test_compact_guide_and_wizard_keep_focus_on_the_visible_step(self):
        app = self.app
        self.inventory.add("lab", None, "operator", 22, PROFILE)
        RunStore(self.database).open("lab")
        launch = self.enterContext(patch.object(app, "launch"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            self.assertTrue(await pilot.click("#other-steps", offset=(2, 1)))
            picker = app.query_one("#command", Select)
            self.assertTrue(picker.has_focus)
            self.assertTrue(app.query_one("#controls").content_region.contains_region(picker.region))
            self.assertTrue(await pilot.click("#section-automatic"))
            components = app.query_one("#auto-components", SelectionList)
            self.assertTrue(components.has_focus)
            selected = set(components.selected)
            await pilot.press("space")
            self.assertNotEqual(selected, set(components.selected))
            self.assertIn(f"{len(components.selected)} of", str(app.query_one("#component-count").content))
            self.assertTrue(await pilot.click("#wizard-next"))
            self.assertFalse(app.query_one("#action-picker").display)
            self.assertTrue(app.query_one("#action-config").display)
            await pilot.resize_terminal(60, 20)
            await pilot.pause(.22)
            self.assertTrue(await pilot.click("#wizard-next"))
            self.assertFalse(app.query_one("#action-picker").display)
            self.assertFalse(app.query_one("#action-config").display)
            self.assertIn("operator@lab.local:22", str(app.query_one("#wizard-review").content))
            self.assertTrue(app.query_one("#run").has_focus)
            await pilot.press("escape", "escape")
            self.assertTrue(components.has_focus)
            launch.assert_not_called()

    async def test_wizard_flags_missing_wifi_band_and_usb_volume_on_the_settings_screen(self):
        app = self.app
        self.inventory.add("lab", None, "operator", 22, PROFILE)
        launch = self.enterContext(patch.object(app, "launch"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#dashboard-wizard")
            components = app.query_one("#auto-components", SelectionList)
            components.select("wifi")
            components.select("usb-storage")
            await pilot.pause()
            app.move_wizard(forward=True)
            app.move_wizard(forward=True)
            await pilot.pause()
            self.assertEqual(app.wizard_stage, 1)
            band = app.query_one("#wifi-band", Select)
            self.assertTrue(band.has_focus)
            band.value = "5G"
            app.move_wizard(forward=True)
            await pilot.pause()
            self.assertEqual(app.wizard_stage, 1)
            self.assertTrue(app.query_one("#load-usb-devices").has_focus)
            self.assertIn("USB", str(app.query_one("#form-error").content))
            launch.assert_not_called()

    async def test_small_screen_can_add_a_host_and_reach_maintenance_by_mouse(self):
        app = self.app
        async with app.run_test(size=(60, 20)) as pilot:
            await pilot.click("#start-add")
            self.assertTrue(await pilot.click("#save", offset=(2, 1)))
            self.assertIn("username", str(app.screen.query_one("#add-error").content))
            app.screen.query_one("#name", Input).value = "lab"
            app.screen.query_one("#user", Input).value = "operator"
            await pilot.pause(.22)
            self.assertTrue(await pilot.click("#save", offset=(2, 1)))
            await pilot.click("#home")
            self.assertTrue(await pilot.click("#dashboard-maintenance"))
            self.assertTrue(app.query_one("#command").has_focus)
            await pilot.press("escape")
            await pilot.click("#dashboard-compose")
            self.assertTrue(app.query_one("#load-compose-files").has_focus)

    async def test_refresh_invalidates_remote_selections_and_password_only_when_the_target_changes(self):
        app = self.app
        self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("maintenance", "format-usb")
            app.usb_source_host = app.compose_source_host = "lab"
            app.compose_workspace = "/home/operator/.docker/compose"
            volume = "/dev/disk/by-id/usb-fixture"
            usb = app.query_one("#usb-device", Select)
            usb.set_options([("USB disk", volume)])
            usb.value = volume
            files = app.query_one("#compose-files", SelectionList)
            files.add_option(("Compose", "compose.one.yml", True))
            password = app.query_one("#sudo-password", Input)
            password.value = "fixture"
            await pilot.press("f5")
            self.assertEqual((usb.value, files.selected, password.value), (volume, ["compose.one.yml"], "fixture"))
            self.inventory.set_host("lab", "192.0.2.9")
            await pilot.press("f5")
            self.assertEqual(app.devices["lab"]["host"], "192.0.2.9")
            self.assertEqual((usb.value, files.selected, password.value), (Select.NULL, [], ""))
            self.assertIsNone(app.compose_workspace)
            self.assertIsNone(app.usb_source_host)

    async def test_refresh_rebuilds_an_open_installation_wizard_after_an_external_profile_edit(self):
        app = self.app
        self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("automatic", "auto-install")
            components = app.query_one("#auto-components", SelectionList)
            components.select("usb-storage")
            await pilot.pause()
            self.assertTrue(app.query_one("#usb-mount-point", Input).display)
            self.inventory.set_profile("lab", NAS_PROFILE)
            await pilot.press("f5")
            self.assertEqual(app.devices["lab"]["profile"], NAS_PROFILE)
            self.assertNotIn("usb-storage", components.selected)
            self.assertFalse(app.query_one("#usb-mount-point", Input).display)
            app.navigate("guide", "verify-mounts")
            paths = app.query_one("#periphery-paths", Static)
            self.assertTrue(paths.display)
            self.assertIn("lab_periphery_data", str(paths.content))
            self.assertIn("~/.docker/compose/compose.baseline.yml", str(paths.content))
            self.assertFalse(app.query_one("#cifs-source", Input).display)
            self.assertFalse(app.query_one("#nfs-source", Input).display)

    async def test_restore_preview_and_confirmed_offline_restore_stay_on_the_controller(self):
        app = self.app
        self.inventory.add("lab", "lab.local", "operator", 22, NAS_PROFILE)
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("maintenance", "zerobyte-restore")
            app.toggle_options()
            await pilot.pause()
            self.assertEqual(app.selected_action, "zerobyte-restore")
            self.assertFalse(app.query_one("#ssh-key-fields").display)
            self.assertFalse(app.query_one("#known-hosts", Input).display)
            options = app.query_one("#options", Input)
            with patch.object(app, "launch") as launch:
                options.value = "--snapshot 1234abcd"
                await pilot.click("#run")
                launch.assert_called_once_with(["zerobyte-restore", "lab", "--snapshot", "1234abcd"], False)
                launch.reset_mock()
                options.value = '--archive "/backup files/critical.tar" --destination "/private recovery"'
                await pilot.click("#apply")
                launch.assert_not_called()
                await pilot.click("#confirm")
                launch.assert_called_once_with([
                    "zerobyte-restore", "lab", "--apply", "--archive", "/backup files/critical.tar",
                    "--destination", "/private recovery",
                ], False)

    async def test_standard_key_is_preselected_and_switching_to_a_custom_file_moves_focus(self):
        app = self.app
        self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        home = self.database.parent
        (home / ".ssh").mkdir()
        default = home / ".ssh/id_ed25519.pub"
        default.touch()
        (home / ".ssh/another.pub").touch()
        with patch.object(Path, "home", return_value=home), patch.dict(os.environ, {"ONBOARDRR_TUI_PUBLIC_KEY": ""}):
            async with app.run_test(size=(110, 39)) as pilot:
                app.navigate("guide", "bootstrap")
                await pilot.pause()
                self.assertEqual(app.selected_public_key(), str(default))
                picker = app.query_one("#ssh-key", Select)
                picker.focus()
                picker.value = CUSTOM_SSH_KEY
                await pilot.pause()
                custom = app.query_one("#public-key", Input)
                self.assertTrue(custom.has_focus)
                custom.value = "/operator/other.pub"
                self.assertEqual(app.selected_public_key(), custom.value)

    async def test_empty_palette_search_and_invalid_host_leave_the_inventory_unchanged(self):
        app = self.app
        async with app.run_test(size=(104, 35)) as pilot:
            await pilot.press("ctrl+p")
            search = app.screen.query_one("#palette-search", Input)
            search.value = "unavailable action"
            await pilot.press("enter")
            self.assertEqual(app.screen.query_one("#palette-actions", OptionList).option_count, 0)
            search.value = "add host"
            await pilot.pause()
            app.screen.query_one("#palette-actions", OptionList).focus()
            await pilot.press("enter")
            self.assertIsInstance(app.screen, AddDeviceScreen)
            await pilot.click("#save")
            error = app.screen.query_one("#add-error", Static)
            self.assertIn("username", str(error.content))
            app.screen.query_one("#name", Input).value = "lab"
            app.screen.query_one("#user", Input).value = "operator"
            app.screen.query_one("#port", Input).value = "65536"
            app.screen.query_one("#save", Button).press()
            await pilot.pause()
            self.assertIn("port", str(error.content).lower())
            self.assertEqual(app.screen.query_one("#name", Input).value, "lab")
            await pilot.click("#cancel")
            self.assertEqual(self.inventory.list(), [])
            self.assertIsNone(app.device_name)

    async def test_stale_table_events_and_cancelled_navigation_do_not_change_the_current_host(self):
        app = self.app
        self.inventory.add("lab", "lab.local", "operator", 22, PROFILE)
        async with app.run_test(size=(104, 35)) as pilot:
            removed = SimpleNamespace(row_key=SimpleNamespace(value="removed"))
            app.highlight_host(removed)
            app.open_host(removed)
            await pilot.press("ctrl+p", "escape", "escape")
            self.assertEqual((app.device_name, app.section), ("lab", "dashboard"))
            app.navigate("maintenance", "compose")
            await pilot.press("f6")
            self.assertTrue(app.screen.has_class("output-focus"))
            await pilot.press("f6")
            self.assertFalse(app.screen.has_class("output-focus"))
            self.assertEqual(app.selected_action, "compose")
            app.toggle_options()
            app.toggle_options()
            self.assertFalse(app.query_one("#options", Input).display)

    async def test_unavailable_inventory_actions_do_not_launch_a_command(self):
        app = self.app
        with patch("onboardrr.tui.sys.platform", "linux"), patch.object(app, "launch") as launch:
            async with app.run_test(size=(104, 35)):
                app.edit_device_profile()
                app.update_execution_list()
                self.assertEqual(len(app.screen_stack), 1)
                self.assertIsNone(app.viewing)
                self.assertEqual(app.query_one("#execution", Select).value, Select.NULL)
                launch.assert_not_called()

    async def test_profile_save_failure_keeps_the_selection_and_cancel_is_nonmutating(self):
        app = self.app
        self.inventory.add("lab", None, "operator", 22, PROFILE)
        async with app.run_test(size=(105, 36)) as pilot:
            await pilot.press("ctrl+p")
            app.screen.query_one("#palette-search", Input).value = "edit profile"
            await pilot.pause()
            await pilot.press("enter")
            self.assertIsInstance(app.screen, DeviceProfileScreen)
            picker = app.screen.query_one("#profile", Select)
            picker.value = SERVER_PROFILE
            with patch.object(app.inventory, "set_profile", side_effect=sqlite3.OperationalError("inventory busy")):
                await pilot.click("#save-profile")
            self.assertEqual(str(app.screen.query_one("#profile-error", Static).content), "inventory busy")
            self.assertEqual(picker.value, SERVER_PROFILE)
            await pilot.click("#cancel-profile")
            self.assertEqual(self.inventory.get("lab")["profile"], PROFILE)
            self.inventory.add("second", None, "operator", 22, PROFILE)
            app.action_refresh_hosts()
            await pilot.pause()
            self.assertEqual(set(app.devices), {"lab", "second"})
            self.assertEqual(app.device_name, "lab")

    async def test_guided_ssh_install_and_empty_wizard_never_start_an_unconfirmed_action(self):
        app = self.app
        self.inventory.add("lab", None, "operator", 22, PROFILE)
        RunStore(self.database).open("lab")
        launch = self.enterContext(patch.object(app, "launch"))
        async with app.run_test(size=(122, 42)) as pilot:
            await pilot.press("enter")
            await pilot.click("#start-ssh")
            self.assertEqual(app.selected_action, "bootstrap")
            self.assertTrue(app.query_one("#command", Select).display)
            await pilot.click("#advanced-options")
            self.assertTrue(app.query_one("#options", Input).has_focus)
            self.assertTrue(await pilot.click("#other-steps", offset=(2, 1)))
            self.assertEqual(app.selected_action, "preflight")
            app.navigate("automatic")
            await pilot.pause()
            app.query_one("#auto-components", SelectionList).deselect_all()
            await pilot.pause()
            self.assertTrue(await pilot.click("#wizard-next", offset=(2, 1)))
            self.assertEqual(app.wizard_stage, 0)
            self.assertIn("component", str(app.query_one("#form-error", Static).content))
            launch.assert_not_called()

    async def test_prompt_does_not_copy_a_secret_or_submit_blank_input(self):
        app = self.app
        async with app.run_test(size=(90, 34)) as pilot:
            answers = []
            app.push_screen(ExecutionPrompt("sudo-password"), answers.append)
            await pilot.pause()
            await pilot.press("enter")
            field = app.screen.query_one("#execution-input", Input)
            self.assertTrue(field.password)
            field.value = "fixture"
            field.action_select_all()
            with patch.object(app, "copy_to_clipboard") as copy:
                field.action_copy()
                field.action_cut()
                copy.assert_not_called()
            self.assertEqual(field.value, "")
            await pilot.click("#cancel-prompt")
            await pilot.pause()
            self.assertEqual(answers, [None])
            self.assertEqual(len(app.executions), 0)
