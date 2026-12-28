"""Verify form state isolation in real Textual sessions with local fixtures."""

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Button, Input, SelectionList, Static

from onboardrr.inventory import PROFILE, Inventory
from onboardrr.tui import ConfirmScreen, OnboardrrApp


class FormIsolationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inventory = Inventory(root / "inventory.sqlite3")
        for name in ("alpha", "beta"):
            self.inventory.add(name, None, "operator", 22, PROFILE)
        self.app = OnboardrrApp(self.inventory.database)
        self.launch = self.enterContext(patch.object(self.app, "launch"))

    async def test_password_is_local_to_one_action_and_organization_to_one_host(self):
        app = self.app
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("automatic", "auto-install")
            await pilot.pause()
            password = app.query_one("#sudo-password", Input)
            password.value = "fixture"
            app.query_one("#auto-components", SelectionList).select("wifi")
            await pilot.pause()
            self.assertEqual(password.value, "fixture")
            app.navigate("automatic", "auto-uninstall")
            self.assertEqual(password.value, "")
            app.navigate("automatic", "auto-install")
            organization = app.query_one("#argument", Input)
            organization.value = "alpha-only"
            app.select_host("beta")
            self.assertEqual(organization.value, "")

    async def test_changed_endpoint_after_confirmation_prompt_rejects_submission(self):
        app = self.app
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("maintenance", "unregister-passkey")
            await pilot.pause()
            self.assertTrue(await pilot.click("#apply"))
            self.assertIsInstance(app.screen, ConfirmScreen)
            self.inventory.set_host("alpha", "192.0.2.9")
            self.assertTrue(await pilot.click("#confirm"))
            self.launch.assert_not_called()
            self.assertIn("F5", str(app.query_one("#form-error", Static).content))

    async def test_retirement_and_archive_deletion_are_both_disclosed(self):
        app = self.app
        async with app.run_test(size=(110, 39)) as pilot:
            app.navigate("automatic", "auto-uninstall")
            selected = app.query_one("#auto-components", SelectionList)
            selected.deselect_all()
            for key in ("komodo-standby", "zerobyte", "zerobyte-purge"):
                selected.select(key)
            await pilot.pause()
            app.move_wizard(forward=True)
            app.move_wizard(forward=True)
            await pilot.pause()
            self.assertTrue(await pilot.click("#apply"))
            self.assertIsInstance(app.screen, ConfirmScreen)
            self.assertIn("stopped containers", app.screen.message)
            self.assertIn("Zerobyte archives", app.screen.message)
            await pilot.press("escape")
            self.launch.assert_not_called()

    async def test_reopening_dns_discards_the_earlier_scan(self):
        app = self.app
        loop = asyncio.get_running_loop()
        first = asyncio.Event()
        second = asyncio.Event()
        finish = threading.Event()

        def scan(database):
            if not first.is_set():
                loop.call_soon_threadsafe(first.set)
                finish.wait(timeout=4)
                return {"servers": [{"host": "alpha", "address": "192.0.2.2"}]}
            loop.call_soon_threadsafe(second.set)
            return {"servers": [{"host": "beta", "address": "192.0.2.3"}]}

        async with app.run_test(size=(110, 39)) as pilot:
            with patch("onboardrr.tui.discover_dns", side_effect=scan):
                app.navigate("maintenance", "router-dns")
                await asyncio.wait_for(first.wait(), timeout=2)
                try:
                    app.navigate("maintenance", "router-pair")
                    app.navigate("maintenance", "router-dns")
                    await asyncio.wait_for(second.wait(), timeout=2)
                finally:
                    finish.set()
                await pilot.pause()
                await app.workers.wait_for_complete()
            self.assertEqual(app.query_one("#argument", Input).value, "192.0.2.3")
            self.assertFalse(app.query_one("#detect-dns", Button).disabled)
            self.assertFalse(app.query_one("#advanced-options", Button).display)
