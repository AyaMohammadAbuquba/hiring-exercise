"""A scratch file for asking the provider's sandbox questions.

    uv run python tools/try_provider.py

Change it however you like. It starts from an empty sandbox kept in memory, so
nothing in data/ is touched. docs/provider-api.md lists what you can call.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402,F401  (checks the Python version)
import provider  # noqa: E402

provider.reset(stock={"GRINDER": 5})

reply = provider.create_order("my-reference-1", "cust-1", [{"sku": "GRINDER", "quantity": 2}], 6980)
print(reply)
print("Grinders left:", provider.stock("GRINDER"))

# Tell the sandbox how to treat the next calls, then see what it does:
provider.set_plan(["slow", ("busy", 2)])
print(provider.create_order("my-reference-2", "cust-1", [{"sku": "KETTLE", "quantity": 1}], 1999))
print(provider.create_order("my-reference-3", "cust-1", [{"sku": "KETTLE", "quantity": 1}], 1999))
print(provider.calls())
