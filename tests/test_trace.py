import asyncio
from contextvars import Context
import json
import threading
import unittest
from unittest.mock import patch

from understand import CallbackHandler, UnderstandConfig, UnderstandLogger
from understand.trace import continue_trace, current_trace, start_trace, trace_headers

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{SPAN_ID}-01"


class TraceTest(unittest.TestCase):
    def run(self, result=None):
        # every test gets its own context, so traces do not leak between tests
        return Context().run(super().run, result)

    def make_logger(self):
        sent = []
        logger = UnderstandLogger.from_config(
            UnderstandConfig(token="token", service_name="pricing"),
            handler=CallbackHandler(lambda payload: sent.append(json.loads(payload))),
        )
        return logger, sent

    def test_logs_and_exceptions_continue_the_trace_of_the_caller(self):
        logger, sent = self.make_logger()
        logger.continue_trace({"Traceparent": TRACEPARENT})

        logger.log("price requested", level="info")
        logger.exception(ValueError("no price"))

        self.assertEqual(len(sent), 2)
        for event in sent:
            self.assertEqual(event["trace_id"], TRACE_ID)
            self.assertEqual(event["parent_span_id"], SPAN_ID)
            self.assertEqual(event["service_name"], "pricing")
            self.assertRegex(event["span_id"], r"^[0-9a-f]{16}$")
        self.assertEqual(sent[0]["span_id"], sent[1]["span_id"])

    def test_events_have_no_trace_until_one_is_started(self):
        # a shared id would wrongly link unrelated requests of a long-running process
        logger, sent = self.make_logger()

        logger.log("startup")

        self.assertIsNone(sent[0]["trace_id"])

    def test_accepts_the_header_formats_of_common_frameworks(self):
        for source in (
            TRACEPARENT,
            {"traceparent": TRACEPARENT},
            {"HTTP_TRACEPARENT": TRACEPARENT},
            {b"traceparent": TRACEPARENT.encode()},
        ):
            self.assertEqual(continue_trace(source).trace_id, TRACE_ID)

    def test_invalid_values_start_a_new_trace(self):
        for source in (
            None,
            "",
            {},
            123,
            "abc",
            f"00-{'0' * 32}-{SPAN_ID}-01",
            f"00-{TRACE_ID}-{'0' * 16}-01",
            f"ff-{TRACE_ID}-{SPAN_ID}-01",
            TRACEPARENT + "-extra",
        ):
            trace = continue_trace(source)
            self.assertNotEqual(trace.trace_id, TRACE_ID)
            self.assertIsNone(trace.parent_span_id)

    def test_trace_headers_pass_the_trace_to_the_next_service(self):
        trace = continue_trace(TRACEPARENT)

        self.assertEqual(trace_headers(), {"traceparent": f"00-{TRACE_ID}-{trace.span_id}-01"})

        following = continue_trace(trace_headers())
        self.assertEqual(following.trace_id, TRACE_ID)
        self.assertEqual(following.parent_span_id, trace.span_id)

    def test_trace_headers_start_a_trace_when_there_is_none(self):
        headers = trace_headers()

        self.assertEqual(headers["traceparent"], current_trace().traceparent)

    def test_reset_context_starts_a_new_trace(self):
        logger, _sent = self.make_logger()
        logger.continue_trace(TRACEPARENT)

        logger.reset_context()

        self.assertNotEqual(current_trace().trace_id, TRACE_ID)

    def test_concurrent_threads_do_not_share_a_trace(self):
        barrier = threading.Barrier(2)
        seen = {}

        def handle(name):
            started = start_trace()
            barrier.wait()
            seen[name] = (started, current_trace())

        threads = [threading.Thread(target=handle, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(seen["a"][0], seen["a"][1])
        self.assertEqual(seen["b"][0], seen["b"][1])
        self.assertNotEqual(seen["a"][1].trace_id, seen["b"][1].trace_id)

    def test_concurrent_async_requests_do_not_share_a_trace(self):
        async def handle():
            started = start_trace()
            await asyncio.sleep(0.01)
            return started, current_trace()

        async def main():
            return await asyncio.gather(handle(), handle())

        first, second = asyncio.run(main())

        self.assertEqual(first[0], first[1])
        self.assertEqual(second[0], second[1])
        self.assertNotEqual(first[1].trace_id, second[1].trace_id)

    def test_generated_ids_never_look_like_a_card_number(self):
        with patch("understand.trace.secrets.token_hex", side_effect=["4111111111111111", "a" * 16]):
            from understand.trace import _generate_id

            self.assertEqual(_generate_id(8), "a" * 16)

    def test_service_name_is_read_from_the_environment(self):
        with patch.dict("os.environ", {"UNDERSTAND_SERVICE_NAME": "billing"}):
            self.assertEqual(UnderstandConfig.from_env().service_name, "billing")


if __name__ == "__main__":
    unittest.main()
