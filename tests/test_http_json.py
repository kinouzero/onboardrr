"""HTTPS response boundaries shared by the controller integrations."""

import http.client
import ssl
import unittest
from unittest.mock import patch

from onboardrr.http_json import HttpStatusError, HttpTransportError, JsonService


class JsonServiceTest(unittest.TestCase):
    def setUp(self):
        self.factory = self.enterContext(patch("onboardrr.http_json.http.client.HTTPSConnection"))
        self.connection = self.factory.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.service = JsonService("Fixture", "https://api.example:8443/")

    def read(self, token="fixture-token"):
        return self.service.request("GET", "/items", headers={"Authorization": token}, operation="list items")

    def test_origin_diagnostics_omit_query_and_fragment_values(self):
        for suffix in ("?access=fixture-token", "#fixture-token"):
            with self.subTest(suffix=suffix):
                with self.assertRaisesRegex(ValueError, "HTTPS origin") as error:
                    JsonService("Fixture", "https://api.example/" + suffix)
                self.assertNotIn("fixture-token", str(error.exception))
        self.factory.assert_not_called()

    def test_invalid_headers_are_rejected_before_connection_without_echoing_credentials(self):
        for token in ("fixture-token\n", "fixture-token\x00", "fixture-tokené", None):
            with self.subTest(token=token):
                with self.assertRaisesRegex(ValueError, "header") as error:
                    self.read(token)
                self.assertNotIn("fixture-token", str(error.exception))
        self.factory.assert_not_called()

    @patch("onboardrr.http_json.MAX_RESPONSE", 8)
    def test_read_limit_accepts_exact_size_and_rejects_larger_valid_json(self):
        self.response.read.side_effect = [b'{"n":10}', b'{"n":100}']
        self.assertEqual(self.read(), {"n": 10})
        with self.assertRaisesRegex(ValueError, "too much data"):
            self.read()
        self.assertEqual([item.args for item in self.response.read.call_args_list], [(9,), (9,)])
        self.assertEqual(self.connection.close.call_count, 2)

    def test_no_content_is_distinct_from_an_invalid_success_body(self):
        self.response.status = 204
        self.response.read.return_value = b""
        self.assertIsNone(self.read())
        self.response.status = 200
        for body in (b"", b"fixture-token", b"\xff"):
            self.response.read.return_value = body
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, "invalid JSON") as error:
                    self.read()
                self.assertNotIn("fixture-token", str(error.exception))
        self.assertEqual(self.connection.close.call_count, 4)

    def test_http_status_is_preserved_without_reading_the_error_body(self):
        self.response.status = 429
        with self.assertRaises(HttpStatusError) as error:
            self.read()
        self.assertEqual(error.exception.status, 429)
        self.response.read.assert_not_called()
        self.connection.close.assert_called_once()

    def test_certificate_failure_is_not_reported_as_a_retryable_transport_error(self):
        self.connection.request.side_effect = ssl.SSLCertVerificationError("fixture-token")
        with self.assertRaisesRegex(ValueError, "TLS certificate") as error:
            self.read()
        self.assertNotIsInstance(error.exception, HttpTransportError)
        self.assertNotIn("fixture-token", str(error.exception))
        self.connection.close.assert_called_once()

    def test_incomplete_response_discards_partial_data_and_closes_the_connection(self):
        self.response.read.side_effect = http.client.IncompleteRead(b"fixture-token")
        with self.assertRaises(HttpTransportError) as error:
            self.read()
        self.assertNotIn("fixture-token", str(error.exception))
        self.connection.close.assert_called_once()
