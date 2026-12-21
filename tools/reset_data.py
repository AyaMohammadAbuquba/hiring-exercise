"""Puts the files in data/ back to how they were when you got them.

    uv run python tools/reset_data.py

Use it as often as you like, for example before trying your repair again.
"""

import os
import shutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ["orders.db", "provider-state.json", "service.log"]


def main():
    for name in FILES:
        shutil.copyfile(os.path.join(ROOT, "data", "original", name), os.path.join(ROOT, "data", name))
        print("Restored data/" + name)


if __name__ == "__main__":
    main()
