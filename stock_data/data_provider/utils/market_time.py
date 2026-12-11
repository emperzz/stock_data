"""Clock for mainland China market dates."""

import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
A_SHARE_AUCTION_OPEN = time(9, 15)
_TICK_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")


def shanghai_today() -> str:
    return datetime.now(SHANGHAI_TZ).date().isoformat()


def is_tick_time(value: object) -> bool:
    return isinstance(value, str) and _TICK_TIME.fullmatch(value) is not None
