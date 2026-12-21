"""The order service. See README.md for where things live."""

import sys

if sys.version_info[:2] != (3, 12):
    raise SystemExit("This exercise needs Python 3.12. You are running Python %d.%d. "
                     'See "Get it running" in README.md.' % sys.version_info[:2])

from app import config  # noqa: E402,F401  (connects the provider)
