"""Verify that sudo input stays separate from terminal events and command arguments."""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from onboardrr.progress import EVENT_FD, request_input, terminal_events
from onboardrr.sudo_input import SudoInput, password_pipe, read_password


class SudoInputTest(unittest.TestCase):
    def test_terminal_request_is_cached_once_and_events_never_include_credentials(self):
        reader, writer = os.pipe()
        with (
            os.fdopen(reader) as events,
            patch.dict(os.environ, {EVENT_FD: str(writer)}),
            patch("sys.stdin", io.StringIO("fixture-password\n")),
        ):
            with terminal_events():
                self.assertNotIn(EVENT_FD, os.environ)
                self.assertFalse(os.get_inheritable(writer))
                prompt = SudoInput()
                self.assertEqual(prompt(), "fixture-password")
                self.assertEqual(prompt(), "fixture-password")
                self.assertIsNone(prompt.supplied)
            self.assertIsNone(request_input("sudo-password"))
            self.assertEqual([json.loads(line) for line in events], [{"event": "input", "field": "sudo-password"}])

    def test_canceled_or_truncated_terminal_response_never_supplies_a_password(self):
        for answer in ("", "\r\n", "incomplete"):
            reader, writer = os.pipe()
            with (self.subTest(answer=answer), os.fdopen(reader) as events,
                  patch.dict(os.environ, {EVENT_FD: str(writer)}),
                  patch("sys.stdin", io.StringIO(answer)), patch("getpass.getpass") as ask):
                prompt = SudoInput()
                with self.assertRaisesRegex(EOFError, "canceled"), terminal_events():
                    prompt()
                ask.assert_not_called()
                self.assertIsNone(request_input("sudo-password"))
                self.assertEqual([json.loads(line) for line in events], [{"event": "input", "field": "sudo-password"}])

    def test_invalid_input_is_not_cached_on_retry(self):
        prompt = SudoInput()
        with patch("onboardrr.sudo_input.request_input", side_effect=["x" * 513, "retry"]):
            with self.assertRaisesRegex(ValueError, "512 bytes"):
                prompt()
            self.assertEqual(prompt(), "retry")

    def test_noninteractive_operation_requires_an_explicit_input_channel(self):
        with patch("sys.stdin", io.StringIO("not-a-prompt\n")), patch("getpass.getpass") as ask:
            with self.assertRaisesRegex(ValueError, "terminal"):
                SudoInput()()
            ask.assert_not_called()
            self.assertEqual(SudoInput("provided")(), "provided")

    def test_interactive_prompt_only_asks_once(self):
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value="fixture") as ask:
            prompt = SudoInput()
            self.assertEqual([prompt(), prompt()], ["fixture", "fixture"])
            ask.assert_called_once()

    def test_password_pipe_enforces_utf8_byte_limit_and_closes_after_use(self):
        boundary = "é" * 256
        with password_pipe(boundary) as descriptor:
            self.assertEqual(read_password(os.dup(descriptor)), boundary)
        with self.assertRaises(OSError):
            os.fstat(descriptor)
        with password_pipe(None) as descriptor:
            self.assertIsNone(descriptor)
        for invalid in ("", "a\rb", "a\nb", "a\0b", boundary + "x"):
            with self.subTest(length=len(invalid)), self.assertRaisesRegex(ValueError, "single-line"), password_pipe(invalid):
                self.fail("An invalid value reached the password pipe")

    def test_rejects_nonpipe_input_and_corrupt_data_without_printing_it(self):
        with self.assertRaisesRegex(ValueError, "private pipe"):
            read_password(0)
        with tempfile.TemporaryFile() as regular, self.assertRaisesRegex(ValueError, "private pipe"):
            read_password(os.dup(regular.fileno()))
        reader, writer = os.pipe()
        with os.fdopen(writer, "wb") as stream:
            stream.write(b"fixture-\xff")
        with self.assertRaisesRegex(ValueError, "encoding") as error:
            read_password(reader)
        self.assertNotIn("fixture", str(error.exception))
