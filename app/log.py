"""The service log: one line per thing that happened.

    2026-11-03T14:02:11Z INFO  orders    request customer=cust-0042 request_id=7f3a items=KETTLE:1

Each line is: time, level, which part of the service, what happened, details.
"""

import os
import threading

from app import clock, config

_lock = threading.Lock()


def write(level, area, event, **details):
    parts = ["%s=%s" % (key, value) for key, value in details.items()]
    line = "%s %-5s %-9s %s %s" % (clock.timestamp(), level, area, event, " ".join(parts))
    path = config.service_log()
    with _lock:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line.rstrip() + "\n")


def info(area, event, **details):
    write("INFO", area, event, **details)


def warn(area, event, **details):
    write("WARN", area, event, **details)


def error(area, event, **details):
    write("ERROR", area, event, **details)
