"""Tuya Beacon P1 (B509Z2) BLE integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    BOOTSTRAP_SECONDS,
    CONF_ADAPTER,
    CONF_COUNTER,
    CONF_KEY,
    CONF_MAC,
    CONF_PREFIX,
    DEFAULT_SECONDS,
    DELAYED_REPLY_WAIT_SECONDS,
    DOMAIN,
    HEARTBEAT_TIMEOUT_SECONDS,
    PING_WAIT_SECONDS,
    REPLY_WAIT_SECONDS,
    RESYNC_REPLY_WAIT_SECONDS,
    SILENT_PING_WAIT_SECONDS,
    STORAGE_VERSION,
)
from .protocol import (
    TUYA_BEACON_P1_COMPANY_ID,
    adv_name_from_mac,
    build_advertising_data,
    crc8,
    format_mac,
    normalize_mac,
    parse_beacon_packet,
    parse_tx_uuid_frame,
    prefix_from_mac,
    transmit,
)

try:
    from homeassistant.components import bluetooth
    from homeassistant.components.bluetooth import (
        BluetoothCallbackMatcher,
        BluetoothChange,
        BluetoothScanningMode,
        BluetoothServiceInfoBleak,
    )
except ImportError:  # pragma: no cover - optional fallback if bluetooth component unavailable
    bluetooth = None  # type: ignore[assignment]

PLATFORMS = ["binary_sensor", "button", "light", "number"]
_CHECK_INTERVAL = timedelta(seconds=5)
_DUPLICATE_REPLY_WINDOW_SECONDS = 3.0
_LOGGER = logging.getLogger(__name__)


@dataclass
class B509Z2Device:
    """Serialized sender with persistent 24-bit counter and P1 SN auto-resync."""

    hass: HomeAssistant
    entry: ConfigEntry
    store: Store[dict[str, Any]]
    counter: int
    light_state: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self._lock = asyncio.Lock()
        self._adapter = self.entry.data[CONF_ADAPTER]
        self._key = self.entry.data[CONF_KEY]
        self._mac_bytes: bytes | None = None
        self._adv_name: str | None = None

        configured_mac = self.entry.data.get(CONF_MAC)
        if configured_mac:
            self._mac_bytes = normalize_mac(configured_mac)
            self._prefix = prefix_from_mac(self._mac_bytes)
            self._mac_crc = crc8(self._mac_bytes)
            self._adv_name = adv_name_from_mac(self._mac_bytes)
        else:
            configured_prefix = self.entry.data[CONF_PREFIX]
            prefix_bytes = bytes.fromhex(configured_prefix)
            # Legacy v0.2 entries stored the low 16 bits of the 24-bit counter
            # inside an eight-digit "prefix".
            if len(prefix_bytes) == 4:
                self._prefix = prefix_bytes[:2].hex()
                self.counter = (
                    (prefix_bytes[2] << 16) | (prefix_bytes[3] << 8) | self.counter
                )
            else:
                self._prefix = configured_prefix
            self._mac_crc = int(self._prefix[2:], 16)

        self._reply_seq = 0
        self._last_reply_key: tuple[int, int] | None = None
        self._last_reply_time = 0.0
        self._last_dp_key: tuple[int, int, bytes] | None = None
        self._last_dp_time = 0.0
        self._last_other_key: tuple[int, int] | None = None
        self._last_other_time = 0.0
        self._last_app_tx_key: tuple[int, int, int, bytes] | None = None
        self._last_app_tx_time = 0.0
        self._last_heartbeat: float | None = None
        self._started_at: float | None = None
        self._online_state: bool | None = None
        self._needs_resync = True
        self._dp_listeners: list[Callable[[int, int, bytes], None]] = []
        self._heartbeat_listeners: list[Callable[[], None]] = []
        self._connectivity_listeners: list[Callable[[bool], None]] = []
        self._reply_event = asyncio.Event()
        self._unsub_ble: Callable[[], None] | None = None
        self._unsub_app_ble: Callable[[], None] | None = None
        self._unsub_hb_timer: Callable[[], None] | None = None
        self._unloaded = False

    @property
    def device_info(self) -> DeviceInfo:
        """Return shared Home Assistant device metadata."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.entry.title,
            manufacturer="Tuya",
            model="Tuya Beacon P1 (B509Z2)",
        )

    @property
    def is_online(self) -> bool:
        """Return True if a verified 0xD007 packet arrived recently."""
        if self._last_heartbeat is None:
            return False
        return (time.monotonic() - self._last_heartbeat) < HEARTBEAT_TIMEOUT_SECONDS

    def add_dp_listener(self, listener: Callable[[int, int, bytes], None]) -> Callable[[], None]:
        """Register a listener for decoded DP upload packets from the bulb."""
        self._dp_listeners.append(listener)

        def _remove() -> None:
            if listener in self._dp_listeners:
                self._dp_listeners.remove(listener)

        return _remove

    def add_heartbeat_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener invoked on verified 0xD007 heartbeats/replies."""
        self._heartbeat_listeners.append(listener)

        def _remove() -> None:
            if listener in self._heartbeat_listeners:
                self._heartbeat_listeners.remove(listener)

        return _remove

    def add_connectivity_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Register a listener invoked on confirmed online/offline transitions."""
        self._connectivity_listeners.append(listener)

        def _remove() -> None:
            if listener in self._connectivity_listeners:
                self._connectivity_listeners.remove(listener)

        return _remove

    @callback
    def _notify_connectivity(self, online: bool) -> None:
        """Notify listeners of a confirmed reachability transition."""
        for listener in list(self._connectivity_listeners):
            listener(online)

    @callback
    def _check_connectivity(self, *_args: object) -> None:
        """Detect heartbeat timeouts and emit confirmed connectivity transitions."""
        if self._unloaded:
            return
        now = time.monotonic()
        if self._last_heartbeat is None:
            if (
                self._started_at is not None
                and (now - self._started_at) >= HEARTBEAT_TIMEOUT_SECONDS
                and self._online_state is not False
            ):
                self._online_state = False
                self._notify_connectivity(False)
            return

        current = (now - self._last_heartbeat) < HEARTBEAT_TIMEOUT_SECONDS
        if current != self._online_state:
            self._online_state = current
            self._notify_connectivity(current)

    def _register_app_tx_listener(self) -> None:
        """Register optional passive listener for Tuya app TX debug decoding."""
        if bluetooth is None or self._adv_name is None or self._unsub_app_ble is not None:
            return
        try:
            self._unsub_app_ble = bluetooth.async_register_callback(
                self.hass,
                self._handle_app_tx_event,
                BluetoothCallbackMatcher(local_name=self._adv_name),
                BluetoothScanningMode.PASSIVE,
            )
        except Exception as error:  # pragma: no cover - defensive guard for HA runtime
            _LOGGER.debug("Could not register app TX debug listener: %s", error)

    def start_listening(self) -> None:
        """Register passive BLE scan callbacks for Tuya P1 0xD007 replies."""
        if bluetooth is None:
            _LOGGER.warning(
                "Home Assistant bluetooth component is unavailable; automatic SN resync disabled"
            )
            return
        try:
            self._unsub_ble = bluetooth.async_register_callback(
                self.hass,
                self._handle_bluetooth_event,
                BluetoothCallbackMatcher(manufacturer_id=TUYA_BEACON_P1_COMPANY_ID),
                BluetoothScanningMode.PASSIVE,
            )
            self._started_at = time.monotonic()
            self._unsub_hb_timer = async_track_time_interval(
                self.hass, self._check_connectivity, _CHECK_INTERVAL
            )
            self._register_app_tx_listener()
            _LOGGER.debug(
                "Listening passively for Tuya Beacon P1 0x%04x replies (mac_crc=0x%02x)",
                TUYA_BEACON_P1_COMPANY_ID,
                self._mac_crc,
            )
        except Exception as error:  # pragma: no cover - defensive guard for HA runtime
            _LOGGER.warning(
                "Could not register Bluetooth callback for automatic SN resync: %s",
                error,
            )

    def stop_listening(self) -> None:
        """Unregister passive BLE scan callbacks."""
        self._unloaded = True
        if self._unsub_hb_timer is not None:
            self._unsub_hb_timer()
            self._unsub_hb_timer = None
        if self._unsub_ble is not None:
            self._unsub_ble()
            self._unsub_ble = None
        if self._unsub_app_ble is not None:
            self._unsub_app_ble()
            self._unsub_app_ble = None

    @callback
    def _handle_app_tx_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange,
    ) -> None:
        """Log decrypted Tuya app TX frames when debug logging is enabled."""
        if self._unloaded or not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        for uuid_str in service_info.service_uuids:
            decoded = parse_tx_uuid_frame(uuid_str, self._key, self._mac_crc)
            if decoded is None:
                continue
            cmd = int(decoded["cmd"])
            counter = int(decoded["counter"])
            flag = int(decoded["flag"])
            body = bytes(decoded["body"])
            tx_key = (cmd, counter, flag, body)
            now = time.monotonic()
            if (
                tx_key == self._last_app_tx_key
                and (now - self._last_app_tx_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                continue
            self._last_app_tx_key = tx_key
            self._last_app_tx_time = now
            _LOGGER.debug(
                "Tuya P1 APP TX decoded (cmd=0x%02x counter=0x%06x flag=0x%02x body=%s)",
                cmd,
                counter,
                flag,
                body.hex(),
            )

    @callback
    def _handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange,
    ) -> None:
        """Handle incoming 0xD007 advertisements from the bulb."""
        if self._unloaded:
            return
        payload = service_info.manufacturer_data.get(TUYA_BEACON_P1_COMPANY_ID)
        if not payload:
            return
        parsed = parse_beacon_packet(
            payload, self._key, self._mac_crc, expected_mac=self._mac_bytes
        )
        if parsed is None:
            return

        # Legacy upgrade path: automatically learn the bulb MAC from the first
        # authenticated 0xD007 packet so no hardcoded device name is needed.
        if self._mac_bytes is None:
            mac_bytes = bytes(parsed["mac"])
            self._mac_bytes = mac_bytes
            self._adv_name = adv_name_from_mac(mac_bytes)
            self._prefix = prefix_from_mac(mac_bytes)
            self._register_app_tx_listener()
            _LOGGER.info(
                "Learned bulb MAC from authenticated 0x%04x packet; persisting configuration",
                TUYA_BEACON_P1_COMPANY_ID,
            )
            self.hass.async_create_task(self._async_persist_counter(update_entry=True))

        now = time.monotonic()
        self._last_heartbeat = now
        previous_online = self._online_state
        self._online_state = True
        for hb_listener in list(self._heartbeat_listeners):
            hb_listener()
        if previous_online is False:
            self._needs_resync = True
            self._notify_connectivity(True)
            if not self._lock.locked():
                self.hass.async_create_task(self.async_sync_counter())
        kind = parsed["kind"]

        if kind == "dp_upload":
            recv_sn = int(parsed["recv_sn"])
            dp_id = int(parsed["dp_id"])
            dp_type = int(parsed["dp_type"])
            dp_data = bytes(parsed["dp_data"])
            dp_key = (recv_sn, dp_id, dp_data)
            if (
                dp_key == self._last_dp_key
                and (now - self._last_dp_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                return
            self._last_dp_key = dp_key
            self._last_dp_time = now
            _LOGGER.info(
                "Tuya P1 DP upload received (cmd=%s recv_sn=0x%08x dp_id=%s type=%s data=%s)",
                parsed["cmd"],
                recv_sn,
                dp_id,
                dp_type,
                dp_data.hex(),
            )
            for listener in list(self._dp_listeners):
                listener(dp_id, dp_type, dp_data)
            return

        if kind == "other":
            recv_sn = int(parsed["recv_sn"])
            cmd = int(parsed["cmd"])
            other_key = (cmd, recv_sn)
            if (
                other_key == self._last_other_key
                and (now - self._last_other_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                return
            self._last_other_key = other_key
            self._last_other_time = now
            _LOGGER.debug(
                "Tuya P1 decrypted 0x%04x packet (cmd=%s recv_sn=0x%08x payload=%s)",
                TUYA_BEACON_P1_COMPANY_ID,
                cmd,
                recv_sn,
                bytes(parsed["payload"]).hex(),
            )
            return

        recv_sn = int(parsed["recv_sn"])
        bulb_sn = int(parsed["bulb_sn"])
        reply_key = (recv_sn, bulb_sn)
        if (
            reply_key == self._last_reply_key
            and (now - self._last_reply_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
        ):
            return
        self._last_reply_key = reply_key
        self._last_reply_time = now
        next_counter = (bulb_sn + 1) & 0xFFFFFF
        self.counter = next_counter
        self._reply_seq += 1
        self._reply_event.set()
        _LOGGER.info(
            "Tuya P1 SnReplyResp received (recv_sn=0x%08x, bulb_sn=0x%06x); "
            "resyncing next_counter to 0x%06x",
            recv_sn,
            bulb_sn,
            next_counter,
        )
        if not self._lock.locked():
            self.hass.async_create_task(self._async_persist_counter(update_entry=True))

    def _storage_payload(self) -> dict[str, Any]:
        """Build the JSON payload persisted in Home Assistant storage."""
        payload: dict[str, Any] = {"next_counter": self.counter}
        if self.light_state is not None:
            payload["light_state"] = self.light_state
        return payload

    async def async_save_light_state(self, state: dict[str, Any]) -> None:
        """Persist the last known light state alongside the rolling counter."""
        self.light_state = state
        if self._unloaded:
            return
        await self.store.async_save(self._storage_payload())

    async def _async_persist_counter(self, *, update_entry: bool = False) -> None:
        """Persist the current next_counter to storage (and optionally entry.data)."""
        if self._unloaded:
            return
        await self.store.async_save(self._storage_payload())
        if update_entry:
            data = {**self.entry.data, CONF_PREFIX: self._prefix, CONF_COUNTER: self.counter}
            if self._mac_bytes is not None:
                data[CONF_MAC] = format_mac(self._mac_bytes)
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def _async_transmit_frame(
        self,
        prefix: str,
        counter: int,
        command: str,
        value: int | tuple[int, int, int] | None,
        seconds: float,
    ) -> None:
        """Build and advertise one P1 frame through BlueZ."""
        if self._adv_name is None:
            raise HomeAssistantError(
                "Waiting for the first 0xD007 heartbeat from the bulb to detect its MAC address (~20s)"
            )
        advertising_data = build_advertising_data(
            self._key, prefix, counter, command, value, adv_name=self._adv_name
        )
        _LOGGER.debug(
            "Sending %s: header=%s counter=0x%06x seconds=%.2f adapter=hci%s",
            command,
            prefix,
            counter,
            seconds,
            self._adapter,
        )
        await self.hass.async_add_executor_job(
            transmit,
            self._adapter,
            advertising_data,
            seconds,
        )
        _LOGGER.debug("Tuya P1 %s advertising completed", command)

    async def _async_wait_for_reply(self, before_seq: int, timeout: float) -> bool:
        """Wait for a new SnReplyResp arriving after before_seq."""
        if self._reply_seq != before_seq:
            return True
        try:
            await asyncio.wait_for(self._reply_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return self._reply_seq != before_seq
        return self._reply_seq != before_seq

    async def async_sync_counter(self) -> None:
        """Silently ping the bulb (0x03) after power returns to pre-sync the counter."""
        async with self._lock:
            if self._unloaded or not self._needs_resync:
                return
            bootstrap_prefix = "03" + self._prefix[2:]
            resynced = False
            try:
                ping_seq = self._reply_seq
                self._reply_event.clear()
                ping_counter = self.counter
                await self._async_transmit_frame(
                    bootstrap_prefix, ping_counter, "bootstrap", None, BOOTSTRAP_SECONDS
                )
                if await self._async_wait_for_reply(ping_seq, SILENT_PING_WAIT_SECONDS):
                    resynced = True
                    self._needs_resync = False
                    _LOGGER.info(
                        "Silent reconnect ping resynced next_counter to 0x%06x",
                        self.counter,
                    )
                else:
                    self.counter = (ping_counter + 1) & 0xFFFFFF
                    _LOGGER.debug(
                        "No SnReplyResp after silent reconnect ping; keeping resync pending"
                    )
            except (HomeAssistantError, OSError, RuntimeError, ValueError) as error:
                _LOGGER.debug("Silent reconnect ping failed: %s", error)
                return
            await self._async_persist_counter(update_entry=resynced)

    async def async_send(
        self, command: str, value: int | tuple[int, int, int] | None = None
    ) -> None:
        """Send a command, automatically retrying once if the bulb sends SnReplyResp."""
        async with self._lock:
            resynced = False
            try:
                before_seq = self._reply_seq
                self._reply_event.clear()
                sent_counter = self.counter
                await self._async_transmit_frame(
                    self._prefix, sent_counter, command, value, DEFAULT_SECONDS
                )
                wait_timeout = (
                    RESYNC_REPLY_WAIT_SECONDS
                    if self._needs_resync
                    else DELAYED_REPLY_WAIT_SECONDS
                )
                got_reply = await self._async_wait_for_reply(before_seq, wait_timeout)
                if got_reply and self.counter != sent_counter:
                    resynced = True
                    self._needs_resync = False
                    retry_seq = self._reply_seq
                    self._reply_event.clear()
                    retry_counter = self.counter
                    _LOGGER.info(
                        "Retrying %s after SnReplyResp using counter=0x%06x",
                        command,
                        retry_counter,
                    )
                    await self._async_transmit_frame(
                        self._prefix, retry_counter, command, value, DEFAULT_SECONDS
                    )
                    if self._reply_seq == retry_seq or self.counter == retry_counter:
                        self.counter = (retry_counter + 1) & 0xFFFFFF
                else:
                    self._needs_resync = False
                    self.counter = (sent_counter + 1) & 0xFFFFFF
            except HomeAssistantError:
                raise
            except (OSError, RuntimeError, ValueError) as error:
                raise HomeAssistantError(f"Tuya P1 command was not sent: {error}") from error
            await self._async_persist_counter(update_entry=resynced)

    async def async_recover_after_power_loss(self) -> None:
        """Ping the bulb, sync its 24-bit SN from SnReplyResp, and turn it on."""
        async with self._lock:
            bootstrap_prefix = "03" + self._prefix[2:]
            resynced = False
            try:
                ping_seq = self._reply_seq
                self._reply_event.clear()
                ping_counter = self.counter
                await self._async_transmit_frame(
                    bootstrap_prefix, ping_counter, "bootstrap", None, BOOTSTRAP_SECONDS
                )
                if await self._async_wait_for_reply(ping_seq, PING_WAIT_SECONDS):
                    resynced = True
                    _LOGGER.info(
                        "Blackout ping resynced counter to 0x%06x; sending ON",
                        self.counter,
                    )
                else:
                    self.counter = (ping_counter + 1) & 0xFFFFFF
                    _LOGGER.warning(
                        "No SnReplyResp received after blackout ping (%.1fs); "
                        "continuing optimistically with counter=0x%06x",
                        PING_WAIT_SECONDS,
                        self.counter,
                    )

                on_seq = self._reply_seq
                self._reply_event.clear()
                on_counter = self.counter
                await self._async_transmit_frame(
                    self._prefix, on_counter, "on", None, DEFAULT_SECONDS
                )
                if (
                    await self._async_wait_for_reply(on_seq, REPLY_WAIT_SECONDS)
                    and self.counter != on_counter
                ):
                    resynced = True
                    retry_seq = self._reply_seq
                    self._reply_event.clear()
                    retry_counter = self.counter
                    _LOGGER.info(
                        "ON received SnReplyResp; retrying ON with counter=0x%06x",
                        retry_counter,
                    )
                    await self._async_transmit_frame(
                        self._prefix, retry_counter, "on", None, DEFAULT_SECONDS
                    )
                    if self._reply_seq == retry_seq or self.counter == retry_counter:
                        self.counter = (retry_counter + 1) & 0xFFFFFF
                else:
                    self.counter = (on_counter + 1) & 0xFFFFFF
            except HomeAssistantError:
                raise
            except (OSError, RuntimeError, ValueError) as error:
                raise HomeAssistantError(f"Tuya P1 recovery frame was not sent: {error}") from error

            if resynced:
                self._needs_resync = False
            _LOGGER.info(
                "Tuya P1 blackout recovery completed (resynced=%s, next_counter=0x%06x)",
                resynced,
                self.counter,
            )
            await self._async_persist_counter(update_entry=True)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Beacon P1 from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    store = Store[dict[str, Any]](hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
    saved = await store.async_load() or {}
    counter = int(saved.get("next_counter", entry.data[CONF_COUNTER]))
    raw_light_state = saved.get("light_state")
    light_state = raw_light_state if isinstance(raw_light_state, dict) else None
    device = B509Z2Device(hass, entry, store, counter, light_state=light_state)
    device.start_listening()
    hass.data[DOMAIN][entry.entry_id] = device
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Tuya Beacon P1 config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        device: B509Z2Device = hass.data[DOMAIN].pop(entry.entry_id)
        device.stop_listening()
    return unloaded
