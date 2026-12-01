"""Check every outside dependency Monica needs, with a real round trip each.

    .venv/bin/python scripts/check_health.py            # print the report
    .venv/bin/python scripts/check_health.py --notify   # also message Telegram if anything is wrong

Exits 1 if planning cannot run. The scheduled runner does the same check before
every plan; run this by hand after changing credentials or the Notion schema.
Read-only: it writes nothing anywhere except, with --notify, the one message.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monica.config import settings
from monica.health import run_checks


def main() -> int:
    report = run_checks()
    print(report.render())

    if "--notify" in sys.argv and (report.failures or report.warnings):
        if settings.has_telegram:
            from monica.integrations.telegram.notify import TelegramNotifier

            sent = TelegramNotifier(
                settings.telegram_bot_token, settings.telegram_allowed_chat_ids
            ).send(report.alert())
            print("\nalert sent" if sent else "\nalert could NOT be delivered", file=sys.stderr)
        else:
            print("\n--notify: Telegram is not configured, so there is no one to tell", file=sys.stderr)

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
