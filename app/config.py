"""Settings. Everything that can be changed from outside is an environment variable."""

import os

import provider

MAX_ATTEMPTS = 3        # how many times we try the provider for one order
RETRY_PAUSE = 0.05      # seconds to wait before trying again
PROVIDER_TIMEOUT = 1.0  # seconds we wait for the provider to reply


def orders_db():
    """Path of the SQLite file that holds our orders."""
    return os.environ.get("ORDERS_DB", os.path.join("data", "orders.db"))


def service_log():
    """Path of the file the service writes its log to."""
    return os.environ.get("SERVICE_LOG", os.path.join("data", "service.log"))


def provider_state():
    """Path of the file the provider's sandbox keeps its orders and stock in."""
    return os.environ.get("PROVIDER_STATE", os.path.join("data", "provider-state.json"))


def provider_seed():
    """Set PROVIDER_SEED to a number to make the sandbox misbehave at random, the same way each run."""
    seed = os.environ.get("PROVIDER_SEED")
    return int(seed) if seed else None


# The provider's sandbox keeps what it knows in a file, so it survives a restart.
provider.use_state_file(provider_state(), seed=provider_seed())
