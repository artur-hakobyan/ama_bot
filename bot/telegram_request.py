"""Telegram transport that survives the ordinary failures of a long-lived bot.

A dropped connection used to raise in the middle of a handler. Writing an
article takes minutes, and one failed send at the end lost the preview, left the
batch standing, and was logged as a "network hiccup" the operator never saw.
"""
import asyncio
import json
import logging

from telegram.error import NetworkError
from telegram.request import HTTPXRequest

logger = logging.getLogger(__name__)

# What Telegram answers for an edit that changed nothing: success, to a caller.
_OK = (200, b'{"ok":true,"result":true}')


class ResilientRequest(HTTPXRequest):
    """Retries drops, 5xx and flood control; treats a no-op edit as done.

    A retried send can, rarely, arrive twice (the first attempt reached Telegram
    and only its answer was lost). A duplicate is harmless; a lost preview stalls
    the batch behind it.
    """

    ATTEMPTS = 4
    BASE_DELAY = 1.0            # seconds, doubled after each attempt
    MAX_FLOOD_WAIT = 60

    async def do_request(self, url, *args, **kwargs):
        for attempt in range(1, self.ATTEMPTS + 1):
            last = attempt == self.ATTEMPTS
            delay = self.BASE_DELAY * 2 ** (attempt - 1)
            try:
                code, payload = await super().do_request(url, *args, **kwargs)
            except NetworkError as e:               # includes TimedOut
                if last:
                    raise
                reason = str(e) or type(e).__name__
            else:
                if code == 400 and b"message is not modified" in payload:
                    return _OK
                if code == 429:
                    delay = self._retry_after(payload)
                    if last or delay > self.MAX_FLOOD_WAIT:
                        return code, payload
                    reason = "flood control"
                elif code >= 500 and not last:
                    reason = f"HTTP {code}"
                else:
                    return code, payload
            # The URL holds the bot token: log only the method name.
            logger.info("Telegram %s: %s — retry %d in %.0fs",
                        str(url).rsplit("/", 1)[-1], reason, attempt, delay)
            await asyncio.sleep(delay)

    @staticmethod
    def _retry_after(payload: bytes) -> float:
        try:
            return float(json.loads(payload)["parameters"]["retry_after"]) + 0.5
        except (ValueError, KeyError, TypeError):
            return 5.0


def build_request() -> ResilientRequest:
    """Timeouts for slow answers: three mockups are up to 15 MB in one call, and
    the library's default waits only 5 s for the reply."""
    return ResilientRequest(connection_pool_size=32, connect_timeout=15,
                            read_timeout=30, write_timeout=30,
                            media_write_timeout=120, pool_timeout=15)
