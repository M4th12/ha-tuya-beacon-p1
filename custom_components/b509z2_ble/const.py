"""Constants for the Tuya Beacon P1 (B509Z2) integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "b509z2_ble"

CONF_ADAPTER: Final = "adapter"
CONF_COUNTER: Final = "next_counter"
CONF_KEY: Final = "beacon_key"
CONF_MAC: Final = "mac"
CONF_NAME: Final = "name"
CONF_PREFIX: Final = "prefix"

DEFAULT_ADAPTER: Final = 0
DEFAULT_COUNTER: Final = 0
DEFAULT_NAME: Final = "Tuya Beacon P1 Light"
DEFAULT_SECONDS: Final = 0.5
BOOTSTRAP_SECONDS: Final = 0.6
PING_WAIT_SECONDS: Final = 4.0
SILENT_PING_WAIT_SECONDS: Final = 2.0
REPLY_WAIT_SECONDS: Final = 2.0
DELAYED_REPLY_WAIT_SECONDS: Final = 0.25
RESYNC_REPLY_WAIT_SECONDS: Final = 1.2
HEARTBEAT_TIMEOUT_SECONDS: Final = 55.0

STORAGE_VERSION: Final = 1
