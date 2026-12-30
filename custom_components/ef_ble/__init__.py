"""The unofficial EcoFlow BLE devices integration"""

import asyncio
import logging
from collections.abc import Callable
from functools import partial

import homeassistant.helpers.issue_registry as ir
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import eflib
from .config_flow import CONF_COLLECT_PACKETS, ConfLogOptions, LogOptions, PacketVersion
from .const import (
    CONF_ADVANCED_CONNECTION_OPTIONS,
    CONF_BLUEZ_START_NOTIFY,
    CONF_COLLECT_PACKETS_AMOUNT,
    CONF_CONNECTION_DELAY,
    CONF_CONNECTION_TIMEOUT,
    CONF_DEVICE_OPTIONS,
    CONF_DIAGNOSTICS_ON_EXCEPTION,
    CONF_DIAGNOSTICS_OPTIONS,
    CONF_EXTRA_BATTERY,
    CONF_PACKET_VERSION,
    CONF_PREFERRED_PROXY,
    CONF_PREFERRED_PROXY_TIMEOUT,
    CONF_UPDATE_PERIOD,
    CONF_USER_ID,
    DEFAULT_CONNECTION_DELAY,
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_PREFERRED_PROXY_TIMEOUT,
    DEFAULT_UPDATE_PERIOD,
    DOMAIN,
    NO_PREFERRED_PROXY,
)
from .eflib.connection import (
    BleakError,
    Connection,
    ConnectionTimeout,
    MaxConnectionAttemptsReached,
)
from .eflib.exceptions import AuthErrors, UnsupportedBluetoothProtocol
from .eflib.logging_util import ConnectionLog
from .issues import create_charging_minimum_issue
from .proxy import connect_gate, wait_for_preferred_proxy
from .registry import async_get_device

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.CLIMATE,
]

type DeviceConfigEntry = ConfigEntry[eflib.DeviceBase]

_LOGGER = logging.getLogger(__name__)

ConfigEntryNotReady = partial(ConfigEntryNotReady, translation_domain=DOMAIN)
ConfigEntryError = partial(ConfigEntryError, translation_domain=DOMAIN)

_REAPPEAR_CALLBACKS_KEY = f"{DOMAIN}_reappear_callbacks"


async def async_setup_entry(hass: HomeAssistant, entry: DeviceConfigEntry) -> bool:
    """Set up EF BLE device from a config entry."""
    _LOGGER.debug("Init EcoFlow BLE Integration")

    address = entry.data.get(CONF_ADDRESS)
    user_id = entry.data.get(CONF_USER_ID)
    merged_options = entry.data | entry.options
    update_period = merged_options.get(CONF_UPDATE_PERIOD, DEFAULT_UPDATE_PERIOD)
    packet_version = PacketVersion.from_str(
        entry.data.get(CONF_PACKET_VERSION, PacketVersion.V3)
    )

    if address is None or user_id is None:
        # Returning False here would fail setup without any log or UI message, so
        # raise instead to tell the user which of the two is missing
        raise ConfigEntryError(
            translation_key="missing_address_or_user_id",
            translation_placeholders={
                "missing": "address" if address is None else "user ID"
            },
        )

    if not bluetooth.async_address_present(hass, address):
        _register_reappear_callback(hass, entry, address)
        raise ConfigEntryNotReady(translation_key="device_not_present")

    _cancel_reappear_callback(hass, entry)

    _LOGGER.debug("Connecting Device")
    device: eflib.DeviceBase | None = getattr(entry, "runtime_data", None)
    discovery_info = bluetooth.async_last_service_info(hass, address, connectable=True)

    if device is None:
        device = eflib.NewDevice(discovery_info.device, discovery_info.advertisement)
        if device is None:
            raise ConfigEntryNotReady(translation_key="unable_to_create_device")

        entry.runtime_data = device
    elif discovery_info is not None:
        device.update_ble_device(discovery_info.device)

    diag_options = merged_options.get(CONF_DIAGNOSTICS_OPTIONS, {})
    packet_collection_enabled = diag_options.get(
        CONF_COLLECT_PACKETS, eflib.is_unsupported(device)
    )
    diagnostics_on_exception = diag_options.get(CONF_DIAGNOSTICS_ON_EXCEPTION, False)

    advanced = merged_options.get(CONF_ADVANCED_CONNECTION_OPTIONS, {})
    timeout = advanced.get(CONF_CONNECTION_TIMEOUT, DEFAULT_CONNECTION_TIMEOUT)
    connection_delay = advanced.get(CONF_CONNECTION_DELAY, DEFAULT_CONNECTION_DELAY)
    preferred_proxy = advanced.get(CONF_PREFERRED_PROXY) or NO_PREFERRED_PROXY
    options = Connection.Options(
        timeout=timeout,
        bluez_start_notify=advanced.get(CONF_BLUEZ_START_NOTIFY, False),
    )
    issue_id = f"{entry.entry_id}_max_connection_attempts"

    preference_wait = (
        advanced.get(CONF_PREFERRED_PROXY_TIMEOUT, DEFAULT_PREFERRED_PROXY_TIMEOUT)
        if preferred_proxy != NO_PREFERRED_PROXY
        else 0.0
    )

    try:
        async with connect_gate(
            hass, device.name, connection_delay, timeout, preference_wait
        ):
            if preference_wait:
                await wait_for_preferred_proxy(
                    hass, address, device.name, preferred_proxy, preference_wait
                )
            await (
                device.with_update_period(update_period)
                .with_logging_options(ConfLogOptions.from_config(merged_options))
                .with_advanced_options(merged_options.get(CONF_DEVICE_OPTIONS, {}))
                .with_disabled_reconnect()
                .with_packet_version(packet_version.to_num())
                .with_enabled_packet_diagnostics(packet_collection_enabled)
                .with_diagnostics_on_exception(diagnostics_on_exception)
                .with_connection_options(options)
                .connect(
                    user_id=user_id,
                    max_attempts=0 if eflib.is_solar_only(device) else None,
                )
            )
        async with asyncio.timeout(timeout):
            state = await device.wait_until_authenticated_or_error(raise_on_error=True)
    except (
        ConnectionTimeout,
        BleakError,
        TimeoutError,
        UnsupportedBluetoothProtocol,
    ) as e:
        await device.disconnect()
        raise ConfigEntryNotReady(
            translation_key="could_not_connect",
            translation_placeholders={"time": str(timeout), "error_msg": str(e)},
        ) from e
    except AuthErrors.BaseException as e:
        raise ConfigEntryNotReady(translation_key="authentication_failed") from e
    except MaxConnectionAttemptsReached as e:
        await device.disconnect()
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="max_connection_attempts_reached",
            translation_placeholders={
                "device_name": device.name,
                "attempts": str(e.attempts),
            },
        )
        raise ConfigEntryError(
            translation_key="could_not_connect_no_retry",
            translation_placeholders={"attempts": str(e.attempts)},
        ) from e
    except Exception as e:
        _LOGGER.exception("Unknown error")
        await device.disconnect()
        raise ConfigEntryNotReady(
            translation_key="unknown_error", translation_placeholders={"error": str(e)}
        ) from e
    else:
        if not state.authenticated:
            await device.disconnect()
            raise ConfigEntryNotReady(
                translation_key="failed_after_successful_connection",
                translation_placeholders={"last_state": state},
            )
    ir.async_delete_issue(hass, DOMAIN, issue_id)

    _LOGGER.debug("Creating entities")
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _LOGGER.debug("Setup done")
    entry.async_on_unload(entry.add_update_listener(_update_listener))
    _register_disconnect_callbacks(hass, entry, device)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: DeviceConfigEntry) -> bool:
    """Unload a config entry."""
    _cancel_reappear_callback(hass, entry)
    device = entry.runtime_data
    try:
        await device.disconnect()
    except Exception:
        _LOGGER.exception("Error disconnecting device during unload, continuing")
    device.with_logging_options(LogOptions.no_options())
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: DeviceConfigEntry):
    _cancel_reappear_callback(hass, entry)
    ConnectionLog.clean_cache_for(entry.data[CONF_ADDRESS])


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entry to a newer version."""
    _LOGGER.debug(
        "Migrating configuration from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )

    if config_entry.version < 2:
        if config_entry.minor_version < 1:
            address = config_entry.data.get(CONF_ADDRESS)
            device_reg = dr.async_get(hass)
            device_entry = async_get_device(
                device_reg,
                identifiers={(DOMAIN, address)},
                config_entry_id=config_entry.entry_id,
            )

            if device_entry is not None and device_entry.serial_number is not None:
                serial_number = device_entry.serial_number
                old_prefix = device_entry.name + "_"

                entity_reg = er.async_get(hass)
                for entity_entry in er.async_entries_for_config_entry(
                    entity_reg, config_entry.entry_id
                ):
                    old_unique_id = entity_entry.unique_id
                    if old_unique_id.startswith(old_prefix):
                        key = old_unique_id[len(old_prefix) :]
                        new_unique_id = f"ef_{serial_number}_{key}"
                        entity_reg.async_update_entity(
                            entity_entry.entity_id, new_unique_id=new_unique_id
                        )

            hass.config_entries.async_update_entry(config_entry, minor_version=1)

        if config_entry.minor_version < 2:
            data = {**config_entry.data}
            data.setdefault(CONF_EXTRA_BATTERY, [])
            hass.config_entries.async_update_entry(
                config_entry, data=data, minor_version=2
            )

        if config_entry.minor_version < 3:
            # Charging controls gained the minimums the app enforces, which an
            # automation set below can no longer reach. Only entries that predate the
            # change are told, so a fresh install is not warned about a default
            create_charging_minimum_issue(hass, config_entry)
            hass.config_entries.async_update_entry(config_entry, minor_version=3)

    return True


def _register_disconnect_callbacks(
    hass: HomeAssistant, entry: DeviceConfigEntry, device: eflib.DeviceBase
) -> None:
    def _on_disconnect(exc: Exception | type[Exception] | None):
        if hass.is_stopping:
            return

        async def _disconnect_and_reload():
            hass.config_entries.async_schedule_reload(entry.entry_id)

        hass.async_create_task(_disconnect_and_reload())

    async def _async_shutdown(_event: Event) -> None:
        if not device.is_connected:
            return
        try:
            await device.disconnect()
        except Exception:
            _LOGGER.exception("Error disconnecting device during shutdown, continuing")

    entry.async_on_unload(device.on_disconnect(_on_disconnect))
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_shutdown)
    )


def _register_reappear_callback(
    hass: HomeAssistant, entry: ConfigEntry, address: str
) -> None:
    callbacks: dict[str, Callable] = hass.data.setdefault(_REAPPEAR_CALLBACKS_KEY, {})

    if entry.entry_id in callbacks:
        return

    def _on_device_reappear(
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        _LOGGER.info(
            "Device %s reappeared via BLE advertisement, scheduling reload",
            address,
        )
        _cancel_reappear_callback(hass, entry)
        hass.config_entries.async_schedule_reload(entry.entry_id)

    cancel = bluetooth.async_register_callback(
        hass,
        _on_device_reappear,
        BluetoothCallbackMatcher(address=address, connectable=True),
        BluetoothScanningMode.PASSIVE,
    )
    callbacks[entry.entry_id] = cancel
    _LOGGER.debug("Registered BLE reappear callback for %s", address)


def _cancel_reappear_callback(hass: HomeAssistant, entry: ConfigEntry) -> None:
    callbacks: dict[str, Callable] = hass.data.get(_REAPPEAR_CALLBACKS_KEY, {})
    if cancel := callbacks.pop(entry.entry_id, None):
        cancel()


async def _update_listener(hass: HomeAssistant, entry: DeviceConfigEntry):
    device = entry.runtime_data
    merged_options = entry.data | entry.options
    update_period = merged_options.get(CONF_UPDATE_PERIOD, DEFAULT_UPDATE_PERIOD)
    diag_options = merged_options.get(CONF_DIAGNOSTICS_OPTIONS, {})
    packet_collection = diag_options.get(
        CONF_COLLECT_PACKETS, eflib.is_unsupported(device)
    )
    diagnostics_buffer_size = diag_options.get(CONF_COLLECT_PACKETS_AMOUNT, 100)
    diagnostics_on_exception = diag_options.get(CONF_DIAGNOSTICS_ON_EXCEPTION, False)
    advanced = merged_options.get(CONF_ADVANCED_CONNECTION_OPTIONS, {})
    options = Connection.Options(
        timeout=advanced.get(CONF_CONNECTION_TIMEOUT, DEFAULT_CONNECTION_TIMEOUT),
        bluez_start_notify=advanced.get(CONF_BLUEZ_START_NOTIFY, False),
    )

    (
        device.with_update_period(period=update_period)
        .with_logging_options(ConfLogOptions.from_config(merged_options))
        .with_advanced_options(merged_options.get(CONF_DEVICE_OPTIONS, {}))
        .with_enabled_packet_diagnostics(
            enabled=packet_collection,
            buffer_size=diagnostics_buffer_size,
        )
        .with_diagnostics_on_exception(diagnostics_on_exception)
        .with_connection_options(options)
    )
