"""Exercise streamed output with a real Textual viewport and local fixtures."""

import json
import unittest
from unittest.mock import AsyncMock, Mock

from textual.app import App
from textual.widgets import Log

from onboardrr.tui import Execution, OnboardrrApp, write_log


class LogApp(App):
    def compose(self):
        yield Log(max_lines=100)


class ExecutionOutputTest(unittest.IsolatedAsyncioTestCase):
    async def test_pruning_preserves_the_reader_position_and_the_visible_end(self):
        async with LogApp().run_test(size=(80, 16)) as pilot:
            log = pilot.app.query_one(Log)
            write_log(log, "prefix")
            write_log(log, " continued\n" + "".join(f"{n}\n" for n in range(90)))
            await pilot.pause()
            self.assertEqual(log.lines[0], "prefix continued")
            log.scroll_to(y=40, animate=False, immediate=True)
            original = log.lines[log.scroll_offset.y]
            write_log(log, "".join(f"{n}\n" for n in range(90, 110)))
            await pilot.pause()
            self.assertEqual(log.lines[log.scroll_offset.y], original)
            log.scroll_end(animate=False, immediate=True)
            write_log(log, "".join(f"{n}\n" for n in range(110, 510)) + "last")
            write_log(log, " message\n")
            await pilot.pause()
            self.assertTrue(log.is_vertical_scroll_end)
            self.assertEqual(log.virtual_size.height, log.line_count)
            self.assertEqual(log.lines[-2:], ["last message", ""])
            self.assertIn("last message", log.render_line(log.scrollable_content_region.height - 1).text)

    async def test_failed_automatic_step_surfaces_the_cli_diagnostic(self):
        app = Mock(device_name="lab", run_captured=AsyncMock(return_value=1))
        report = {"status": "blocked", "blockers": ["Prepare system: See the command output above."]}
        job = Execution(1, "Prepare", 0, stdout=json.dumps(report), stderr="onboardrr: Host unavailable\n")
        await OnboardrrApp.execute(app, job, ["onboardrr"], ["auto-install", "lab"])
        self.assertEqual(job.detail, "Prepare system: Host unavailable")
        self.assertFalse(job.step_done)

    async def test_excessively_nested_results_close_the_job_without_reporting_success(self):
        app = Mock(device_name="lab", run_captured=AsyncMock(return_value=0))
        job = Execution(1, "List", 0, stdout="[" * 100_000)
        await OnboardrrApp.execute(app, job, ["onboardrr"], ["list"])
        self.assertTrue(job.ended)
        self.assertTrue(job.status.startswith("Action required"))
        self.assertFalse(job.step_done)
