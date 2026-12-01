"""Send a Telegram message from anywhere - no bot event loop required.

The bot's own sending lives on its asyncio loop, which a scheduled job, the
health check and a graph node are all outside of. This is one HTTPS call, so
any of them can reach the human, and it is what `notify()` means everywhere.

Plain text, not Markdown: an alert quoting an error message is exactly the text
most likely to contain an unbalanced `_` or `*`, and Telegram refuses the whole
message over one.
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)

API = "https://api.telegram.org"
#: Telegram's limit; longer messages are refused, not truncated.
MAX_LENGTH = 4096


class TelegramNotifier:
    def __init__(
        self, token: str, chat_ids: list[int], *, client: httpx.Client | None = None
    ) -> None:
        if not token or not chat_ids:
            raise ValueError("a bot token and at least one allowed chat id are required")
        self._token = token
        self._chats = list(chat_ids)
        self._http = client or httpx.Client(timeout=15)

    def send(self, text: str) -> bool:
        """Send to every allowed chat. Returns whether all of them got it.

        Never raises: the caller is usually already reporting a failure, and a
        second one from the reporting itself would hide the first.
        """
        if len(text) > MAX_LENGTH:
            text = text[: MAX_LENGTH - 20] + "\n... (truncated)"
        delivered = True
        for chat in self._chats:
            try:
                response = self._http.post(
                    f"{API}/bot{self._token}/sendMessage",
                    json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
                )
                if response.status_code != 200:
                    log.error("telegram refused message to %s: %s", chat, response.text[:200])
                    delivered = False
            except httpx.HTTPError:
                log.exception("could not reach telegram")
                delivered = False
        return delivered

    def check(self) -> str:
        """The bot's username, or raise - for the health check."""
        response = self._http.get(f"{API}/bot{self._token}/getMe")
        response.raise_for_status()
        return response.json()["result"]["username"]
