"""Stop free hosts from putting the app to sleep.

Render's free web services spin down after 15 minutes without inbound traffic.
This module requests the app's own *public* URL every few minutes, which goes
through Render's router and so counts as traffic.

Render sets RENDER_EXTERNAL_URL itself, so nothing needs configuring there.
It can only keep a running app awake: it can't wake one that is already asleep.

Settings (environment variables):
  KEEP_ALIVE=0                  turn it off
  KEEP_ALIVE_URL=https://...    public URL to ping (default: RENDER_EXTERNAL_URL)
  KEEP_ALIVE_INTERVAL_MINUTES   how often to ping (default 10)
"""

from __future__ import annotations

import logging
import os
import threading
import time

import httpx

log = logging.getLogger("uvicorn.error")

ENABLED = os.environ.get("KEEP_ALIVE", "1") != "0"
BASE_URL = (os.environ.get("KEEP_ALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
INTERVAL = float(os.environ.get("KEEP_ALIVE_INTERVAL_MINUTES") or 10) * 60

state: dict = {"enabled": bool(ENABLED and BASE_URL), "last_ping": None, "last_result": None}


def ping() -> bool:
    """Request /healthz once. Never raises; the result is recorded in `state`."""
    state["last_ping"] = time.time()
    try:
        r = httpx.get(f"{BASE_URL}/healthz", timeout=30)
        r.raise_for_status()
        state["last_result"] = "ok"
        return True
    except Exception as exc:  # network hiccup: try again next round
        state["last_result"] = f"failed: {exc}"
        log.warning("Keep-alive ping %s", state["last_result"])
        return False


def _loop() -> None:
    while True:
        # sleep first: at startup the public URL isn't routed to us yet
        time.sleep(INTERVAL)
        ping()


def start() -> None:
    if not state["enabled"]:
        return
    log.info("Keep-alive: pinging %s/healthz every %g minutes", BASE_URL, INTERVAL / 60)
    threading.Thread(target=_loop, name="keep-alive", daemon=True).start()
