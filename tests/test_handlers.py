import email.message
import io
import json
import socket
import unittest
from unittest.mock import MagicMock, patch
from urllib import error

from understand import CallbackHandler, SyncHandler, UnderstandConfig, UnderstandLogger


class HandlersTest(unittest.TestCase):
    def test_callback_handler_serializes_payload_to_json(self):
        sent = []
        handler = CallbackHandler(lambda payload: sent.append(payload))

        response = handler.handle({"message": "hello"})

        self.assertEqual(json.loads(sent[0]), {"message": "hello"})
        self.assertIsNone(response)

    def test_callback_handler_parses_json_response(self):
        handler = CallbackHandler(lambda _payload: '{"ok": true}')

        self.assertEqual(handler.handle({"message": "hello"}), {"ok": True})

    def test_base_endpoint_joins_api_url_and_token(self):
        handler = CallbackHandler(lambda _payload: None, config=UnderstandConfig(token="abc", api_url="https://example.test/"))

        self.assertEqual(handler.get_endpoint(), "https://example.test/abc")

    def test_sync_handler_uses_configured_ca_bundle(self):
        handler = SyncHandler(UnderstandConfig(token="abc", ssl_ca_bundle="/tmp/ca.pem"))

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'

            response = handler.handle({"message": "hello"})

        self.assertEqual(response, {"ok": True})
        self.assertEqual(urlopen.call_args.kwargs["cafile"], "/tmp/ca.pem")


def _http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return error.HTTPError("https://api.understand.io/abc", code, "error", headers, io.BytesIO(b"{}"))


def _ok_response(body=b'{"status": true}'):
    response = MagicMock()
    response.__enter__.return_value.read.return_value = body
    return response


class SyncHandlerRetryTest(unittest.TestCase):
    def make_handler(self, **config):
        sleeps = []
        handler = SyncHandler(UnderstandConfig(token="abc", **config), sleep=sleeps.append)
        return handler, sleeps

    def test_retries_503_and_returns_the_later_success(self):
        handler, sleeps = self.make_handler()

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(503), _ok_response()]

            response = handler.handle({"message": "hello"})

        self.assertEqual(response, {"status": True})
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(sleeps, [0.5])

    def test_honours_retry_after_but_caps_the_wait(self):
        handler, sleeps = self.make_handler()

        with patch("understand.handlers.request.urlopen") as urlopen:
            # the API answers 503 with Retry-After: 5
            urlopen.side_effect = [_http_error(503, "5"), _http_error(429, "1"), _ok_response()]

            handler.handle({"message": "hello"})

        self.assertEqual(sleeps, [2.0, 1.0])

    def test_backoff_doubles_without_retry_after(self):
        handler, sleeps = self.make_handler(retries=3, retry_max_delay=10)

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(502), _http_error(500), _http_error(504), _ok_response()]

            handler.handle({"message": "hello"})

        self.assertEqual(sleeps, [0.5, 1.0, 2.0])

    def test_client_errors_are_not_retried(self):
        handler, sleeps = self.make_handler()

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(400)]

            with self.assertRaises(error.HTTPError):
                handler.handle({"message": "hello"})

        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_network_errors_and_timeouts_are_retried(self):
        handler, _sleeps = self.make_handler()

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [error.URLError("connection refused"), socket.timeout("timed out"), _ok_response()]

            self.assertEqual(handler.handle({"message": "hello"}), {"status": True})

        self.assertEqual(urlopen.call_count, 3)

    def test_gives_up_after_the_configured_retries(self):
        handler, sleeps = self.make_handler(retries=2)

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(503), _http_error(503), _http_error(503), _ok_response()]

            with self.assertRaises(error.HTTPError):
                handler.handle({"message": "hello"})

        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(len(sleeps), 2)

    def test_retries_can_be_disabled(self):
        handler, sleeps = self.make_handler(retries=0)

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(503), _ok_response()]

            with self.assertRaises(error.HTTPError):
                handler.handle({"message": "hello"})

        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_logger_returns_false_only_after_retries_are_exhausted(self):
        handler, _sleeps = self.make_handler()
        logger = UnderstandLogger(config=handler.config, handler=handler)

        with patch("understand.handlers.request.urlopen") as urlopen:
            urlopen.side_effect = [_http_error(503)] * 3

            self.assertFalse(logger.log("hello"))

        self.assertEqual(urlopen.call_count, 3)
