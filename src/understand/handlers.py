import json
import socket
import subprocess
import time
from typing import Any, Callable, Dict, Optional
from urllib import error, request

from .config import UnderstandConfig


def _is_retryable(exc: BaseException) -> bool:
    """Temporary failures worth another attempt: the API asked us to retry
    (429, 503 with Retry-After) or answered 5xx, or the network failed or timed out.
    Other HTTP errors (bad token, invalid JSON, ...) would fail again."""
    if isinstance(exc, error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (error.URLError, socket.timeout, TimeoutError, ConnectionError))


def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    if not isinstance(exc, error.HTTPError) or exc.headers is None:
        return None
    value = exc.headers.get("Retry-After")
    try:
        return max(float(value), 0.0) if value is not None else None
    except ValueError:
        # an HTTP date instead of seconds: fall back to our own backoff
        return None


class BaseHandler:
    def __init__(self, config: Optional[UnderstandConfig] = None) -> None:
        self.config = config or UnderstandConfig()

    def handle(self, request_data: Dict[str, Any]) -> Any:
        payload = json.dumps(request_data, default=str)
        response = self.send(payload)
        return self.parse_response(response)

    def send(self, data: str) -> Optional[str]:
        raise NotImplementedError

    def get_endpoint(self) -> str:
        return "/".join([self.config.api_url.rstrip("/"), str(self.config.token or "")])

    def parse_response(self, response: Optional[str]) -> Any:
        if response is None:
            return None
        if response == "":
            return None
        return json.loads(response)


class SyncHandler(BaseHandler):
    def __init__(self, config: Optional[UnderstandConfig] = None, sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(config)
        self._sleep = sleep

    def send(self, data: str) -> Optional[str]:
        # Before, any failure dropped the event at once: a 503 the API answers with
        # Retry-After (event queue briefly unavailable) or a network blip lost it.
        retries = max(int(self.config.retries), 0)
        attempt = 0
        while True:
            try:
                return self._post(data)
            except Exception as exc:
                if attempt >= retries or not _is_retryable(exc):
                    raise
                self._sleep(self._retry_delay(attempt, exc))
                attempt += 1

    def _retry_delay(self, attempt: int, exc: BaseException) -> float:
        delay = _retry_after_seconds(exc)
        if delay is None:
            delay = self.config.retry_backoff * (2 ** attempt)
        # the sync handler blocks the caller (often a web request): keep waits short
        return min(delay, self.config.retry_max_delay)

    def _post(self, data: str) -> Optional[str]:
        req = request.Request(
            self.get_endpoint(),
            data=data.encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Understand Python SDK.",
            },
        )
        kwargs = {"timeout": self.config.timeout}
        if self.config.ssl_ca_bundle:
            kwargs["cafile"] = self.config.ssl_ca_bundle
        with request.urlopen(req, **kwargs) as response:
            return response.read().decode("utf-8")


class AsyncHandler(BaseHandler):
    def send(self, data: str) -> None:
        if len(data) >= 2_000_000:
            return None

        subprocess.Popen(
            ["curl", "-X", "POST", "-d", data, self.get_endpoint()],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return None


class CallbackHandler(BaseHandler):
    def __init__(self, callback: Callable[[str], Optional[str]], config: Optional[UnderstandConfig] = None) -> None:
        super().__init__(config)
        self.callback = callback

    def send(self, data: str) -> Optional[str]:
        return self.callback(data)
