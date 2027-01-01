import logging
import os
import threading
import time

import schedule

from alerts import update_health_alert
from checker import init_db, run_check
from geocoder import run_geocoder
from web import app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

CHECK_TIME = os.environ.get("CHECK_TIME", "08:00")


def _safe_check():
    # An exception escaping a scheduled job kills this thread silently while
    # the web UI keeps serving, so log it and let the next day's run retry.
    try:
        return run_check()
    except Exception:
        log.exception("Permit check failed; will retry at next scheduled run")
        return None


def _daily_check():
    # Only this scheduled check may send outage or recovery email, so restarts and
    # manual runs can neither trigger nor repeat one.
    run = _safe_check()
    if run is None:
        return
    try:
        update_health_alert(run)
    except Exception as exc:
        log.error("Could not send the check-health email, will retry tomorrow: %s", exc)


def _geocoder_forever():
    while True:
        try:
            run_geocoder()
        except Exception:
            log.exception("Geocoder crashed; restarting in 60s")
            time.sleep(60)


def _scheduler():
    # Schedule first: in an outage the initial check can take many minutes, and a
    # start just before CHECK_TIME must not skip that day's check.
    schedule.every().day.at(CHECK_TIME).do(_daily_check)
    log.info("Next daily check scheduled at %s", CHECK_TIME)
    log.info("Running initial permit check…")
    _safe_check()
    while True:
        schedule.run_pending()
        time.sleep(60)


if __name__ == "__main__":
    init_db()
    threading.Thread(target=_scheduler, daemon=True, name="scheduler").start()
    threading.Thread(target=_geocoder_forever, daemon=True, name="geocoder").start()
    log.info("Web UI at http://0.0.0.0:5000")
    app.run(host="0.0.0.0", port=5000, threaded=True)
