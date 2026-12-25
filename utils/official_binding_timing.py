"""Per-command timing shared with asyncio.to_thread, without request data."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from astrbot.api import logger


_current = ContextVar("official_bind_timing", default=None)


def record(stage, started):
    measurements = _current.get()
    if measurements is not None and stage in measurements:
        measurements[stage] += monotonic() - started


@contextmanager
def binding_timing():
    measurements = dict.fromkeys(("acquire", "sql", "capabilities", "token/validate",
                                  "token/reserve", "token/finalize", "reply"), 0.0)
    token = _current.set(measurements)
    started = monotonic()
    try:
        yield
    finally:
        _current.reset(token)
        elapsed = monotonic() - started
        if elapsed >= 2:
            fields = " ".join(f"{name.removeprefix('token/')}_ms={round(seconds * 1000)}"
                              for name, seconds in measurements.items())
            logger.info("QQ 官方绑定耗时: total_ms=%d %s", round(elapsed * 1000), fields)
