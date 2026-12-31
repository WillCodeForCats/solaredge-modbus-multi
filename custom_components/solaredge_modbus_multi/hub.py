"""The SolarEdge Modbus Multi hub module."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
import logging
import time

from awesomeversion import AwesomeVersion, AwesomeVersionStrategy
from awesomeversion.exceptions import (
    AwesomeVersionCompareException,
    AwesomeVersionStrategyException,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.device_registry import ChildDeviceInfo
from homeassistant.helpers.entity import DeviceInfo
from modbus_connection.exceptions import (
    IllegalDataAddressError,
    IllegalDataValueError,
    IllegalFunctionError,
    ModbusConnectionError,
    ModbusError,
    ModbusExceptionError,
    ModbusProtocolError,
    ModbusTimeoutError,
)
from modbus_connection.model.sunspec import SunSpecError, scan as suns_scan

from .components import (
    AdvancedPowerControl,
    BatteryData,
    BatteryInfo,
    DERStorageCapacity,
    EnhancedDynamicPowerControl,
    EvseCommon,
    GlobalDynamicPowerControl,
    InverterCommon,
    InverterData,
    MeterData,
    MeterInfo,
    MmpptCommon,
    MmpptData,
    SiteLimitControl,
    StorageControl,
    component_field_names,
)
from .const import (
    BATTERY_REG_BASE,
    DETECT_EVSE_REGEX,
    DOMAIN,
    MESSAGE_SPACING,
    METER_REG_BASE,
    MMPPT_UNITS_VERSION,
    REFRESH_WATCHDOG,
    SHARED_BATTERY_PROBE_TIMEOUT,
    SLOW_REFRESH,
    STATUS_VENDOR4_VERSION,
    WRITE_SETTLE_CYCLES,
    ConfDefaultFlag,
    ConfDefaultInt,
    ConfDefaultStr,
    ConfName,
    ConnectionMode,
    MeterRole,
    MeterScope,
    RetrySettings,
    SunSpecNotImpl,
)
from .helpers import (
    default_virtual_system,
    float_to_hex,
    get_connection_mode,
    other_modbus_holders,
    scale_sunspec_int16,
)

_LOGGER = logging.getLogger(__name__)


class SolarEdgeException(Exception):
    """Base class for other exceptions."""


class HubInitFailed(SolarEdgeException):
    """Raised when an error happens during init."""


class DeviceIsEVSE(SolarEdgeException):
    """Raised when an inverter device matches a EVSE model."""


class DataUpdateFailed(SolarEdgeException):
    """Raised when an update cycle fails."""


class DataUpdateTimedOut(SolarEdgeException):
    """Raised when an update cycle does not finish within the watchdog.

    Not a DataUpdateFailed, so the coordinator does not retry it: whatever held
    up this cycle would hold up each retry for the whole watchdog as well.
    """


class DeviceInvalid(SolarEdgeException):
    """Raised when a device is not usable or invalid."""


async def async_update_with_retry(
    component, before_attempt: Callable[[], None] | None = None
) -> None:
    """Call component.async_update(), retrying connection/timeout errors.

    modbus-connection has no built-in per-request retry, unlike pymodbus's
    `retries` option, so this method mimics that behavior. before_attempt is
    called right before each attempt.
    """
    for attempt in range(1, RetrySettings.RequestRetries + 1):
        try:
            if before_attempt:
                before_attempt()
            await component.async_update()

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:  # noqa: PERF203
            _LOGGER.debug(
                "%s.async_update() attempt %s of %s failed: %s",
                type(component).__name__,
                attempt,
                RetrySettings.RequestRetries,
                e,
            )

            if attempt >= RetrySettings.RequestRetries:
                raise

        else:
            return


async def async_write_with_retry(
    component,
    field: str,
    value,
    before_attempt: Callable[[], None] | None = None,
) -> None:
    """Call component.write(field, value), retrying connection/timeout errors.

    Like async_update_with_retry() but for writes.
    """
    for attempt in range(1, RetrySettings.RequestRetries + 1):
        try:
            if before_attempt:
                before_attempt()
            await component.write(field, value)

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:  # noqa: PERF203
            _LOGGER.debug(
                "%s.write(%r) attempt %s of %s failed: %s",
                type(component).__name__,
                field,
                attempt,
                RetrySettings.RequestRetries,
                e,
            )

            if attempt >= RetrySettings.RequestRetries:
                raise

        else:
            return


async def async_suns_scan_with_retry(connection, base_address: int):
    """Call suns_scan(), retrying connection/timeout errors.

    Like async_update_with_retry() but for the SunSpec model scan.
    """
    for attempt in range(1, RetrySettings.RequestRetries + 1):
        try:
            models = await suns_scan(connection, base_address)

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:  # noqa: PERF203
            _LOGGER.debug(
                "suns_scan() attempt %s of %s failed: %s",
                attempt,
                RetrySettings.RequestRetries,
                e,
            )

            if attempt >= RetrySettings.RequestRetries:
                raise

        else:
            return models

    return None


def _parse_se_version(version_str: str) -> AwesomeVersion:
    """Strip zero-padding from SolarEdge firmware version strings."""
    stripped = ".".join(str(int(p)) for p in version_str.split("."))
    return AwesomeVersion(stripped, ensure_strategy=AwesomeVersionStrategy.SIMPLEVER)


def _log_component_fields(prefix: str, component) -> None:
    """Debug-log every field of a just-read component on one line, by name."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return

    fields = []
    for name in component_field_names(component):
        value = getattr(component, name)
        if isinstance(value, float):
            display_value = float_to_hex(value)
        elif isinstance(value, int):
            display_value = hex(value)
        else:
            display_value = repr(value)
        if isinstance(value, int):
            fields.append(f"{name}={display_value}")
        else:
            fields.append(f"{name}={display_value}<{type(value).__name__}>")
    _LOGGER.debug("%s: %s", prefix, " ".join(fields))


class SharedUnits:
    """The units this entry holds on the modbus integration's shared connection."""

    def __init__(self, units: dict) -> None:
        """Initialize with a unit per device ID."""
        self._units = units

    def for_unit(self, unit_id: int):
        """Return the unit for a device ID."""
        return self._units[unit_id]

    async def disconnect(self) -> None:
        """Drop the link so the next request reopens it.

        The connection is shared, so this closes it for every unit on it.
        """
        await next(iter(self._units.values())).disconnect()


class SolarEdgeModbusMultiHub:
    """Solar edge modbus multi hub."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, entry_data, entry_options, connection
    ):
        """Initialize the Modbus hub."""
        self._hass = hass
        self._name = entry_data[CONF_NAME]
        self._host = entry_data[CONF_HOST]
        self._port = entry_data[CONF_PORT]
        self._entry_id = entry_id
        self._inverter_list = entry_data.get(
            ConfName.DEVICE_LIST, [ConfDefaultStr.DEVICE_LIST]
        )
        self._entry_options = entry_options
        self._detect_meters = entry_options.get(
            ConfName.DETECT_METERS, bool(ConfDefaultFlag.DETECT_METERS)
        )
        self._detect_batteries = entry_options.get(
            ConfName.DETECT_BATTERIES, bool(ConfDefaultFlag.DETECT_BATTERIES)
        )
        self._detect_extras = entry_options.get(
            ConfName.DETECT_EXTRAS, bool(ConfDefaultFlag.DETECT_EXTRAS)
        )
        self._virtual_system = entry_options.get(
            ConfName.VIRTUAL_SYSTEM, default_virtual_system(self._inverter_list)
        )
        self._adv_storage_control = entry_options.get(
            ConfName.ADV_STORAGE_CONTROL, bool(ConfDefaultFlag.ADV_STORAGE_CONTROL)
        )
        self._adv_site_limit_control = entry_options.get(
            ConfName.ADV_SITE_LIMIT_CONTROL,
            bool(ConfDefaultFlag.ADV_SITE_LIMIT_CONTROL),
        )
        self._allow_battery_energy_reset = entry_options.get(
            ConfName.ALLOW_BATTERY_ENERGY_RESET,
            bool(ConfDefaultFlag.ALLOW_BATTERY_ENERGY_RESET),
        )
        self._request_timeout = entry_options.get(
            ConfName.REQUEST_TIMEOUT, ConfDefaultInt.REQUEST_TIMEOUT
        )
        self._sleep_after_write = entry_options.get(
            ConfName.SLEEP_AFTER_WRITE, ConfDefaultInt.SLEEP_AFTER_WRITE
        )
        self._battery_rating_adjust = entry_options.get(
            ConfName.BATTERY_RATING_ADJUST, ConfDefaultInt.BATTERY_RATING_ADJUST
        )
        self._battery_energy_reset_cycles = entry_options.get(
            ConfName.BATTERY_ENERGY_RESET_CYCLES,
            ConfDefaultInt.BATTERY_ENERGY_RESET_CYCLES,
        )

        self._id = entry_data[CONF_NAME].lower()
        self.inverters = []
        self.skipped_inverter_ids: list[int] = []
        self.meters = []
        self.batteries = []
        self.evses = []
        self.system = SolarEdgeSystem(self)
        self.inverter_common = {}
        self.mmppt_common = {}
        self._write_settle_cycles: dict[int, int] = {}

        self._initalized = False
        self._setup_step = "starting setup"
        self._setup_unit_id: int | None = None

        self.connection = connection

        _LOGGER.debug(
            "%s configuration: inverter_list=%s, detect_meters=%s, "
            "detect_batteries=%s, detect_extras=%s, virtual_system=%s, "
            "adv_storage_control=%s, "
            "adv_site_limit_control=%s, allow_battery_energy_reset=%s, "
            "request_timeout=%s, sleep_after_write=%s, battery_rating_adjust=%s, "
            "connection_mode=%s",
            DOMAIN,
            self._inverter_list,
            self._detect_meters,
            self._detect_batteries,
            self._detect_extras,
            self._virtual_system,
            self._adv_storage_control,
            self._adv_site_limit_control,
            self._allow_battery_energy_reset,
            self._request_timeout,
            self._sleep_after_write,
            self._battery_rating_adjust,
            get_connection_mode(self._entry_options),
        )

    async def _async_init_solaredge(self) -> None:  # noqa: C901
        """Detect devices and load initial modbus data from inverters."""

        if self.option_storage_control:
            _LOGGER.warning(
                "Power Control Options: Storage Control is enabled. "
                "Use at your own risk! "
                "Adjustable parameters in Modbus registers are intended for "
                "long-term storage. Periodic changes may damage the flash memory."
            )

        if self.option_site_limit_control:
            _LOGGER.warning(
                "Power Control Options: Site Limit Control is enabled. "
                "Use at your own risk! "
                "Adjustable parameters in Modbus registers are intended for "
                "long-term storage. Periodic changes may damage the flash memory."
            )

        for inverter_unit_id in self._inverter_list:
            try:
                self._setup_step = f"reading inverter ID {inverter_unit_id}"
                self._setup_unit_id = inverter_unit_id
                _LOGGER.debug(
                    "Looking for inverter at %s ID %s", self.hub_host, inverter_unit_id
                )
                new_inverter = SolarEdgeInverter(inverter_unit_id, self)
                await new_inverter.init_device()

                # Register the inverter device so child devices can
                # reference it with via_device_id when their entities are added.
                device_registry = dr.async_get(self._hass)
                try:
                    if hasattr(device_registry, "async_get_or_create_from_info"):
                        # HA 2026.11 and later
                        device_registry.async_get_or_create_from_info(
                            config_entry_id=self._entry_id,
                            device_info=new_inverter.device_info,
                        )
                    else:
                        device_registry.async_get_or_create(
                            config_entry_id=self._entry_id,
                            **new_inverter.device_info,
                        )
                except HomeAssistantError as e:
                    # Inverters are mandatory, so do not continue without one.
                    raise HubInitFailed(
                        f"I{inverter_unit_id}: could not register device: {e}"
                    ) from e

                self.inverters.append(new_inverter)

                ir.async_delete_issue(
                    self._hass,
                    DOMAIN,
                    self._setup_inverter_id_failed_issue(inverter_unit_id),
                )

            except (
                ModbusConnectionError,
                ModbusProtocolError,
                ModbusTimeoutError,
            ) as e:
                raise HubInitFailed(f"{e}") from e

            except DeviceInvalid as e:
                # Inverters are mandatory, but if the Device ID is invalid or not responding
                # skip it and warn the user instead of failing the entire hub setup
                _LOGGER.error(
                    "Inverter at %s ID %s: %s", self.hub_host, inverter_unit_id, e
                )
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    self._setup_inverter_id_failed_issue(inverter_unit_id),
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="setup_inverter_id_failed",
                    translation_placeholders={
                        "device_id": str(inverter_unit_id),
                        "host": self.hub_host,
                    },
                    data={"entry_id": self._entry_id},
                )
                self.skipped_inverter_ids.append(inverter_unit_id)
                continue

            except DeviceIsEVSE as e:
                _LOGGER.debug(
                    "Device model matches EVSE at %s ID %s: %s",
                    self.hub_host,
                    inverter_unit_id,
                    e,
                )
                self._setup_step = f"reading EVSE ID {inverter_unit_id}"
                new_evse = SolarEdgeEVSE(inverter_unit_id, self)
                await new_evse.init_device()
                self.evses.append(new_evse)

                try:
                    self._setup_step = (
                        f"scanning SunSpec models on EVSE ID {inverter_unit_id}"
                    )
                    _LOGGER.debug(
                        "Scanning SunS models at %s ID %s",
                        self.hub_host,
                        inverter_unit_id,
                    )
                    new_evse.sunspec_models = await async_suns_scan_with_retry(
                        self.connection.for_unit(inverter_unit_id), 40000
                    )

                    for model in new_evse.sunspec_models.chain:
                        _LOGGER.debug(
                            "E%s: found SunS model %s (length %s)",
                            inverter_unit_id,
                            model.model_id,
                            model.length,
                        )

                except (ModbusError, SunSpecError) as e:
                    _LOGGER.debug(
                        "E%s: SunS model scan failed: %s", inverter_unit_id, e
                    )

                # Skip meter and battery detection if DeviceIsEVSE
                new_evse.evse_common.restrict_fields(["C_Version"])
                continue

            try:
                self._setup_step = (
                    f"scanning SunSpec models on inverter ID {inverter_unit_id}"
                )
                _LOGGER.debug(
                    "Scanning SunS models at %s ID %s", self.hub_host, inverter_unit_id
                )
                suns_models = await async_suns_scan_with_retry(
                    self.connection.for_unit(inverter_unit_id), 40000
                )
                new_inverter.sunspec_models = suns_models

                der_storage_models = suns_models.get(713, []) if suns_models else []

                for model in suns_models.chain:
                    _LOGGER.debug(
                        "I%s: found SunS model %s (length %s)",
                        inverter_unit_id,
                        model.model_id,
                        model.length,
                    )

            except (ModbusError, SunSpecError) as e:
                _LOGGER.debug("I%s: SunS model scan failed: %s", inverter_unit_id, e)
                der_storage_models = []

            if self._detect_meters:
                for meter_id in METER_REG_BASE:
                    try:
                        self._setup_step = (
                            f"detecting meter {meter_id} on inverter ID "
                            f"{inverter_unit_id}"
                        )
                        _LOGGER.debug(
                            "Looking for meter I%sM%s", inverter_unit_id, meter_id
                        )
                        new_meter = SolarEdgeMeter(inverter_unit_id, meter_id, self)
                        await new_meter.init_device()

                        for meter in self.meters:
                            # Allow duplicate serial number on meters PR#412
                            if new_meter.serial == meter.serial:
                                _LOGGER.warning(
                                    "Duplicate serial %s on I%sM%s",
                                    new_meter.serial,
                                    inverter_unit_id,
                                    meter_id,
                                )

                        new_meter.parent_inverter = new_inverter
                        self.meters.append(new_meter)
                        _LOGGER.debug("Found I%sM%s", inverter_unit_id, meter_id)

                    except (  # noqa: PERF203
                        ModbusConnectionError,
                        ModbusProtocolError,
                        ModbusTimeoutError,
                    ) as e:
                        raise HubInitFailed(f"{e}") from e

                    except DeviceInvalid as e:
                        _LOGGER.debug("I%sM%s: %s", inverter_unit_id, meter_id, e)

            if self._detect_batteries:
                # SolarEdge proprietary battery block for up to three batteries.
                for battery_id in BATTERY_REG_BASE:
                    try:
                        self._setup_step = (
                            f"detecting battery {battery_id} on inverter ID "
                            f"{inverter_unit_id}"
                        )
                        _LOGGER.debug(
                            "Looking for battery I%sB%s", inverter_unit_id, battery_id
                        )
                        new_battery = SolarEdgeBattery(
                            inverter_unit_id, battery_id, self
                        )
                        await new_battery.init_device()

                        for battery in self.batteries:
                            if new_battery.serial == battery.serial:
                                _LOGGER.warning(
                                    "Duplicate serial %s on I%sB%s",
                                    new_battery.serial,
                                    inverter_unit_id,
                                    battery_id,
                                )
                                raise DeviceInvalid(  # noqa: TRY301
                                    f"Duplicate B{battery_id} serial "
                                    f"{new_battery.serial}"
                                )

                        new_battery.parent_inverter = new_inverter
                        self.batteries.append(new_battery)
                        _LOGGER.debug("Found I%sB%s", inverter_unit_id, battery_id)

                    except (  # noqa: PERF203
                        ModbusConnectionError,
                        ModbusProtocolError,
                        ModbusTimeoutError,
                    ) as e:
                        raise HubInitFailed(f"{e}") from e

                    except DeviceInvalid as e:
                        _LOGGER.debug("I%sB%s: %s", inverter_unit_id, battery_id, e)

            # DER Storage Capacity (SunSpec model 713). Independent of battery
            # detection: it is read from the SunSpec chain and reported on the
            # inverter device. Unlike HA core's solaredge_modbus, which only
            # uses this block when no proprietary battery was found and SoC is
            # above 0%, both are kept so they can coexist on the same inverter.
            # They are also different values: the proprietary block is per
            # battery (State of Energy), while model 713 is inverter level
            # (State of Charge) and may cover one or more batteries.
            # The block is served with SoC fixed at 0% when no battery is
            # attached, so the SoC sensor is disabled by default for a 0% first
            # value instead of being left out.
            self._setup_step = f"reading DER storage on inverter ID {inverter_unit_id}"
            await new_inverter.init_der_storage(der_storage_models)

            new_inverter.inverter_common.restrict_fields(["C_Version"])

        if not self.inverters:
            # fail the hub setup if there are no inverters
            raise HubInitFailed(
                f"No usable inverters found at {self.hub_host} for configured "
                "Device ID(s). Check the repair issue(s) for details."
            )

        try:
            for inverter in self.inverters:
                self._setup_step = (
                    f"reading initial data from inverter ID {inverter.inverter_unit_id}"
                )
                self._setup_unit_id = inverter.inverter_unit_id
                await inverter.read_modbus_data()
            for meter in self.meters:
                self._setup_step = (
                    f"reading initial data from meter {meter.meter_id} on "
                    f"inverter ID {meter.inverter_unit_id}"
                )
                self._setup_unit_id = meter.inverter_unit_id
                await meter.read_modbus_data()
            for battery in self.batteries:
                self._setup_step = (
                    f"reading initial data from battery {battery.battery_id} on "
                    f"inverter ID {battery.inverter_unit_id}"
                )
                self._setup_unit_id = battery.inverter_unit_id
                await battery.read_modbus_data()
            for evse in self.evses:
                self._setup_step = (
                    f"reading initial data from EVSE ID {evse.evse_unit_id}"
                )
                self._setup_unit_id = evse.evse_unit_id
                await evse.read_modbus_data()

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:
            raise HubInitFailed(f"Read error: {e}") from e

        except DeviceInvalid as e:
            raise HubInitFailed(f"Invalid device: {e}") from e

        self.initalized = True

    def _warn_if_shared(self) -> None:
        """Raise a repair issue when another integration holds our connection.

        The issue stays after the other integration unloads, because the
        timeout it asked for stays while the connection is open. It is cleared
        when this entry sets up again, which also reopens the connection if
        nothing else holds it.
        """
        if not isinstance(self.connection, SharedUnits):
            return

        if not (domains := other_modbus_holders(self._hass, self._host, self._port)):
            return

        ir.async_create_issue(
            self._hass,
            DOMAIN,
            f"shared_connection_other_integration_{self._entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="shared_connection_other_integration",
            translation_placeholders={
                "host": self.hub_host,
                "integrations": ", ".join(sorted(domains)),
            },
        )

    async def async_refresh_modbus_data(self) -> bool:
        """Refresh modbus data from inverters."""
        # The other integration may set up after this one, so look every time.
        self._warn_if_shared()

        if not self.initalized:
            try:
                async with asyncio.timeout(REFRESH_WATCHDOG):
                    await self._async_init_solaredge()

            except TimeoutError as err:
                _LOGGER.warning(
                    "Setup did not finish in %s seconds while %s.",
                    REFRESH_WATCHDOG,
                    self._setup_step,
                )
                if self._setup_unit_id is None:
                    ir.async_create_issue(
                        self._hass,
                        DOMAIN,
                        f"check_configuration_{self._entry_id}",
                        is_fixable=True,
                        severity=ir.IssueSeverity.ERROR,
                        translation_key="check_configuration",
                        data={"entry_id": self._entry_id},
                    )
                else:
                    ir.async_create_issue(
                        self._hass,
                        DOMAIN,
                        self._setup_timed_out_issue(),
                        is_fixable=False,
                        severity=ir.IssueSeverity.ERROR,
                        translation_key="setup_timed_out",
                        translation_placeholders={
                            "device_id": str(self._setup_unit_id),
                            "host": self.hub_host,
                            "timeout": str(REFRESH_WATCHDOG),
                        },
                        data={"entry_id": self._entry_id},
                    )
                raise HubInitFailed(
                    f"Setup timed out after {REFRESH_WATCHDOG} seconds while "
                    f"{self._setup_step}."
                ) from err

            ir.async_delete_issue(
                self._hass, DOMAIN, f"check_configuration_{self._entry_id}"
            )
            ir.async_delete_issue(self._hass, DOMAIN, self._setup_timed_out_issue())

            if self.close_after_polling:
                await self.connection.disconnect()

            return True

        started = time.monotonic()

        try:
            async with asyncio.timeout(REFRESH_WATCHDOG):
                for inverter in self.inverters:
                    await inverter.read_modbus_data()
                for meter in self.meters:
                    await meter.read_modbus_data()
                for battery in self.batteries:
                    await battery.read_modbus_data()
                for evse in self.evses:
                    await evse.read_modbus_data()

        except ModbusTimeoutError as e:
            if not isinstance(self.connection, SharedUnits):
                await self.connection.disconnect()
            raise DataUpdateFailed(f"Timeout: {e}") from e

        except (ModbusConnectionError, ModbusProtocolError) as e:
            await self.connection.disconnect()
            raise DataUpdateFailed(f"Update failed: {e}") from e

        except DeviceInvalid as e:
            if not isinstance(self.connection, SharedUnits):
                await self.connection.disconnect()
            raise DataUpdateFailed(f"Invalid device: {e}") from e

        except ModbusExceptionError as e:
            if self.close_after_polling:
                await self.connection.disconnect()
            raise DataUpdateFailed(f"Modbus exception: {e}") from e

        except TimeoutError as e:
            # The refresh is wedged: every request has its own timeout, so this
            # is something else holding it up, such as waiting behind another
            # holder of a shared connection. Recycling that connection would
            # wait for the request in flight, so only our own is recycled.
            _LOGGER.warning("Refresh did not finish in %s seconds.", REFRESH_WATCHDOG)
            if not isinstance(self.connection, SharedUnits):
                await self.connection.disconnect()
            raise DataUpdateTimedOut(f"Timeout error: {e}") from e

        elapsed = time.monotonic() - started
        if elapsed > SLOW_REFRESH:
            _LOGGER.warning("Refresh took %.0f seconds.", elapsed)

        if self.close_after_polling:
            await self.connection.disconnect()

        return True

    async def component_update(self, unit: int, component) -> None:
        """Update a SolarEdge modbus Component and track write settle cycles.

        Reads always happen inside the coordinator refresh loop.

        Future: if modbus-connection provides a way to get the unit id from the component,
        do that instead of passing the unit separately. We need it to track settle cycles.
        """

        cycles_remaining = self._write_settle_cycles.get(unit)

        # A shared unit's spacing can be changed by another holder, so
        # enforce ours before every attempt instead of trusting the last set.
        spacing = (
            MESSAGE_SPACING if cycles_remaining is None else self.sleep_after_write
        )
        await async_update_with_retry(
            component,
            partial(self.connection.for_unit(unit).set_message_spacing, spacing),
        )

        if cycles_remaining is None:
            return

        if cycles_remaining <= 1:
            _LOGGER.debug("Clearing unit %s request spacing.", unit)
            del self._write_settle_cycles[unit]
        else:
            _LOGGER.debug(
                "Unit %s has %s refreshes until clearing.", unit, cycles_remaining - 1
            )
            self._write_settle_cycles[unit] = cycles_remaining - 1

    async def component_write(self, unit: int, component, field: str, value) -> None:
        """Write a SolarEdge modbus Component and set optional spacing.

        Writes are outside the refresh loop. SolarEdge inverters may not respond
        (timeout) on errors instead of sending a modbus exception response.

        Future: if modbus-connection provides a way to get the unit id from the component,
        do that instead of passing the unit separately. We need it for sleep after write.
        """

        if self.sleep_after_write > 0:
            _LOGGER.debug(
                "Spacing requests to unit %s for %s seconds after write to field %s.",
                unit,
                self.sleep_after_write,
                field,
            )
            self._write_settle_cycles[unit] = WRITE_SETTLE_CYCLES

        # Enforce our spacing before each attempt; another holder may have
        # changed it.
        spacing = (
            self.sleep_after_write if self.sleep_after_write > 0 else MESSAGE_SPACING
        )

        try:
            await async_write_with_retry(
                component,
                field,
                value,
                partial(self.connection.for_unit(unit).set_message_spacing, spacing),
            )

        except IllegalFunctionError as e:
            _LOGGER.debug("Unit %s Write IllegalFunction: %s", unit, e)
            raise HomeAssistantError(
                f"Function not supported by device at ID {unit}."
            ) from e

        except IllegalDataAddressError as e:
            _LOGGER.debug("Unit %s Write IllegalAddress: %s", unit, e)
            raise HomeAssistantError(
                f"Address not supported at device at ID {unit}."
            ) from e

        except IllegalDataValueError as e:
            _LOGGER.debug("Unit %s Write IllegalValue: %s", unit, e)
            raise HomeAssistantError(f"Value invalid for device at ID {unit}.") from e

        except ModbusExceptionError as e:
            _LOGGER.debug("Unit %s Write rejected: %s", unit, e)
            raise HomeAssistantError(
                f"Write rejected by device at ID {unit}: {e}"
            ) from e

        except ModbusTimeoutError as e:
            _LOGGER.error("Write failed: No response from inverter ID %s.", unit)
            raise HomeAssistantError(f"No response from inverter ID {unit}.") from e

        except (ModbusConnectionError, ModbusProtocolError) as e:
            _LOGGER.error("Connection failed: %s", e)
            raise HomeAssistantError(f"Connection to inverter ID {unit} failed.") from e

        _LOGGER.debug("Finished with write %s.", field)

    def _setup_inverter_id_failed_issue(self, unit_id: int) -> str:
        return f"setup_inverter_id_failed_{self._entry_id}_{unit_id}"

    def _setup_timed_out_issue(self) -> str:
        return f"setup_timed_out_{self._entry_id}"

    @property
    def initalized(self):
        """Return the initalized."""
        return self._initalized

    @initalized.setter
    def initalized(self, value: bool) -> None:
        if value is True:
            self._initalized = True
        else:
            self._initalized = False

    @property
    def name(self):
        """Return the name of this hub."""
        return self._name

    @property
    def hub_id(self) -> str:
        """Return the ID of this hub."""
        return self._id

    @property
    def hass(self) -> HomeAssistant:
        """Return the Home Assistant instance."""
        return self._hass

    @property
    def entry_id(self) -> str:
        """Return the config entry ID."""
        return self._entry_id

    @property
    def hub_host(self) -> str:
        """Return the modbus client host."""
        return self._host

    @property
    def hub_port(self) -> int:
        """Return the modbus client port."""
        return self._port

    @property
    def option_storage_control(self) -> bool:
        """Return the option storage control."""
        return self._adv_storage_control

    @property
    def option_site_limit_control(self) -> bool:
        """Return the option site limit control."""
        return self._adv_site_limit_control

    @property
    def option_detect_extras(self) -> bool:
        """Return the option detect extras."""
        return self._detect_extras

    @property
    def option_virtual_system(self) -> bool:
        """Return the option virtual system."""
        return self._virtual_system

    @property
    def allow_battery_energy_reset(self) -> bool:
        """Return the allow battery energy reset."""
        return self._allow_battery_energy_reset

    @property
    def battery_rating_adjust(self) -> int:
        """Return the battery rating adjust."""
        return (self._battery_rating_adjust + 100) / 100

    @property
    def battery_energy_reset_cycles(self) -> int:
        """Return the battery energy reset cycles."""
        return self._battery_energy_reset_cycles

    @property
    def close_after_polling(self) -> bool:
        """Return whether to close the connection after polling.

        Only for a direct connection: a shared connection belongs to the modbus
        integration and other entries may be using it.
        """
        return (
            get_connection_mode(self._entry_options)
            == ConnectionMode.OWN_CLOSE_AFTER_POLLING
        )

    @property
    def number_of_meters(self) -> int:
        """Return the number of meters."""
        return len(self.meters)

    @property
    def number_of_batteries(self) -> int:
        """Return the number of batteries."""
        return len(self.batteries)

    @property
    def number_of_inverters(self) -> int:
        """Return the number of inverters."""
        return len(self._inverter_list)

    @property
    def request_timeout(self) -> int:
        """Return the request timeout."""
        return self._request_timeout

    @property
    def sleep_after_write(self) -> int:
        """Return the sleep after write."""
        return self._sleep_after_write


class SolarEdgeInverter:
    """Defines a SolarEdge inverter."""

    def __init__(self, device_id: int, hub: SolarEdgeModbusMultiHub) -> None:
        """Initialize the solar edge inverter."""
        self.inverter_unit_id = device_id
        self.hub = hub
        self.mmppt_units = []
        self.has_parent = False
        self.has_battery = None
        self.sunspec_models = None
        self.global_power_control = None
        self.advanced_power_control = None
        self.enhanced_power_control = None
        self.site_limit_control = None
        self.storage_control = None
        self.der_storage = []
        self.der_storage_listeners = set()
        self._gpc_timeouts_count = 0
        self._apc_timeouts_count = 0
        self._edpc_timeouts_count = 0
        self._use_status_vendor4 = False
        self._use_mmppt_units = False
        self.write_count = 0
        self.write_count_listeners = set()
        self.cause_contexts = {}
        self._lim_ctl_mode_lock = asyncio.Lock()

        # Scan position of each retained der_storage block, for legacy DERB<n>
        self.der_storage_scan_ids = []

        self.inverter_common = InverterCommon(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.inverter_data = InverterData(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.mmppt_common = MmpptCommon(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.mmppt_data = MmpptData(self.hub.connection.for_unit(self.inverter_unit_id))
        self.global_power_control_data = GlobalDynamicPowerControl(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.advanced_power_control_data = AdvancedPowerControl(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.enhanced_power_control_data = EnhancedDynamicPowerControl(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.site_limit_control_data = SiteLimitControl(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )
        self.storage_control_data = StorageControl(
            self.hub.connection.for_unit(self.inverter_unit_id)
        )

    def _feature_timeout_issue_id(self, feature: str) -> str:
        return f"detect_timeout_{feature}_{self.hub.entry_id}_{self.inverter_unit_id}"

    async def init_device(self) -> None:
        """Set up data about the device from modbus."""

        try:
            _LOGGER.debug(
                "Reading component InverterCommon(for_unit(%s))", self.inverter_unit_id
            )
            await self.hub.component_update(self.inverter_unit_id, self.inverter_common)

            _log_component_fields(f"I{self.inverter_unit_id}", self.inverter_common)

            self.hub.inverter_common[self.inverter_unit_id] = self.inverter_common

        except (ModbusConnectionError, ModbusProtocolError) as e:
            raise DeviceInvalid(
                f"Error reading inverter ID {self.inverter_unit_id} at InverterCommon: {e}"
            ) from e

        except ModbusTimeoutError as err:
            raise DeviceInvalid(
                f"No response from Device ID {self.inverter_unit_id}"
            ) from err

        except ModbusExceptionError as err:
            raise DeviceInvalid(
                f"ID {self.inverter_unit_id} is not a SunSpec inverter."
            ) from err

        if DETECT_EVSE_REGEX.match(self.inverter_common.C_Model):
            raise DeviceIsEVSE(f"Model {self.inverter_common.C_Model}")

        if not self.inverter_common.has_sunspec_header():
            raise DeviceInvalid(
                f"ID {self.inverter_unit_id} is not a SunSpec inverter."
            )

        self.manufacturer = self.inverter_common.C_Manufacturer
        self.model = self.inverter_common.C_Model
        self.option = self.inverter_common.C_Option
        self.serial = self.inverter_common.C_SerialNumber
        self.device_address = self.inverter_common.C_Device_address
        self.name = f"{self.hub.hub_id.capitalize()} I{self.inverter_unit_id}"
        self.uid_base = f"{self.model}_{self.serial}"

        try:
            this_ver = _parse_se_version(self.inverter_common.C_Version)
            self._use_status_vendor4 = this_ver >= AwesomeVersion(
                STATUS_VENDOR4_VERSION,
                ensure_strategy=AwesomeVersionStrategy.SIMPLEVER,
            )
            self._use_mmppt_units = this_ver >= AwesomeVersion(
                MMPPT_UNITS_VERSION,
                ensure_strategy=AwesomeVersionStrategy.SIMPLEVER,
            )
        except (
            AwesomeVersionCompareException,
            AwesomeVersionStrategyException,
            ValueError,
        ) as e:
            _LOGGER.warning(
                "Could not parse inverter version %r: %s",
                self.inverter_common.C_Version,
                e,
            )
            self._use_status_vendor4 = False
            self._use_mmppt_units = False

        self.inverter_data.restrict_status_vendor4(self._use_status_vendor4)

        is_multi_mppt = False

        if self.use_mmppt_units:
            try:
                _LOGGER.debug(
                    "Reading component MmpptCommon(for_unit(%s))", self.inverter_unit_id
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.mmppt_common
                )

                _log_component_fields(
                    f"I{self.inverter_unit_id} MMPPT", self.mmppt_common
                )

                if (
                    SunSpecNotImpl.UINT16
                    in (self.mmppt_common.mmppt_DID, self.mmppt_common.mmppt_Units)
                    or self.mmppt_common.mmppt_DID != 160
                    or self.mmppt_common.mmppt_Units not in [2, 3]
                ):
                    _LOGGER.debug("I%s is NOT Multiple MPPT", self.inverter_unit_id)

                else:
                    _LOGGER.debug("I%s is Multiple MPPT", self.inverter_unit_id)
                    is_multi_mppt = True

            except ModbusConnectionError as e:
                raise ModbusConnectionError(
                    f"Connection error reading inverter ID {self.inverter_unit_id} at MmpptCommon: {e}"
                ) from e

            except ModbusProtocolError as e:
                raise ModbusProtocolError(
                    f"Protocol error reading inverter ID {self.inverter_unit_id} at MmpptCommon: {e}"
                ) from e

            except ModbusTimeoutError as e:
                raise ModbusTimeoutError(
                    f"Timeout error reading inverter ID {self.inverter_unit_id} at MmpptCommon: {e}"
                ) from e

            except ModbusExceptionError:
                _LOGGER.debug("I%s is NOT Multiple MPPT", self.inverter_unit_id)
        else:
            _LOGGER.debug(
                "I%s is NOT Multiple MPPT (firmware does not support MMPPT units)",
                self.inverter_unit_id,
            )

        self.hub.mmppt_common[self.inverter_unit_id] = (
            self.mmppt_common if is_multi_mppt else None
        )

        if is_multi_mppt:
            for unit_index in range(self.mmppt_common.mmppt_Units):
                self.mmppt_units.append(SolarEdgeMMPPTUnit(self, self.hub, unit_index))
                _LOGGER.debug("I%s MMPPT Unit %s", self.inverter_unit_id, unit_index)

    async def init_der_storage(self, der_storage_models) -> None:
        """Set up DER Storage Capacity (SunSpec model 713) blocks.

        Not documented by SolarEdge. Reported in
        https://github.com/WillCodeForCats/solaredge-modbus-multi/discussions/1055
        Independent of the proprietary battery block; both can be present on the
        same inverter. Every model 713 block that reads successfully is kept, in
        scan order; its 1-based scan position is kept in der_storage_scan_ids.
        """
        for der_id, der_storage_model in enumerate(der_storage_models, 1):
            der = DERStorageCapacity(
                self.hub.connection.for_unit(self.inverter_unit_id),
                der_storage_model,
            )
            try:
                _LOGGER.debug(
                    "Reading component DERStorageCapacity(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(self.inverter_unit_id, der)

            except (ModbusError, SunSpecError) as e:
                _LOGGER.debug("I%s_storage_%s: %s", self.inverter_unit_id, der_id, e)
                continue

            _log_component_fields(f"I{self.inverter_unit_id}_storage_{der_id}", der)
            self.der_storage.append(der)
            self.der_storage_scan_ids.append(der_id)
            _LOGGER.debug(
                "Found I%s DER Storage Capacity %s", self.inverter_unit_id, der_id
            )

    async def read_der_storage(self) -> None:
        """Refresh DER Storage Capacity blocks if any DER sensor is enabled."""
        # Entities register as listeners only when enabled; skip the read if
        # every DER sensor is disabled.
        if not self.der_storage_listeners:
            return

        for der_id, der in enumerate(self.der_storage, 1):
            try:
                _LOGGER.debug(
                    "Reading component DERStorageCapacity(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(self.inverter_unit_id, der)

            except ModbusConnectionError as e:
                raise ModbusConnectionError(
                    f"Connection error reading inverter ID {self.inverter_unit_id} "
                    f"at DERStorageCapacity: {e}"
                ) from e

            except ModbusProtocolError as e:
                raise ModbusProtocolError(
                    f"Protocol error reading inverter ID {self.inverter_unit_id} "
                    f"at DERStorageCapacity: {e}"
                ) from e

            except ModbusTimeoutError as e:
                raise ModbusTimeoutError(
                    f"Timeout error reading inverter ID {self.inverter_unit_id} "
                    f"at DERStorageCapacity: {e}"
                ) from e

            except SunSpecError as e:
                raise ModbusProtocolError(
                    "DER Storage Capacity model shifted or invalid reading "
                    f"inverter ID {self.inverter_unit_id} at DERStorageCapacity: {e}"
                ) from e

            _log_component_fields(f"I{self.inverter_unit_id}_storage_{der_id}", der)

    async def read_modbus_data(self) -> None:  # noqa: C901
        """Read and update dynamic modbus registers."""

        try:
            _LOGGER.debug(
                "Reading component InverterCommon(for_unit(%s))", self.inverter_unit_id
            )
            await self.hub.component_update(self.inverter_unit_id, self.inverter_common)

            _LOGGER.debug(
                "Reading component InverterData(for_unit(%s))", self.inverter_unit_id
            )
            await self.hub.component_update(self.inverter_unit_id, self.inverter_data)

            _log_component_fields(f"I{self.inverter_unit_id}", self.inverter_data)

            if (
                self.inverter_data.C_SunSpec_DID == SunSpecNotImpl.UINT16
                or self.inverter_data.C_SunSpec_DID not in [101, 102, 103]
                or self.inverter_data.C_SunSpec_Length != 50
            ):
                raise DeviceInvalid(f"Inverter {self.inverter_unit_id} not usable.")

        except ModbusConnectionError as e:
            raise ModbusConnectionError(
                f"Connection error reading inverter ID {self.inverter_unit_id} at InverterData: {e}"
            ) from e

        except ModbusProtocolError as e:
            raise ModbusProtocolError(
                f"Protocol error reading inverter ID {self.inverter_unit_id} at InverterData: {e}"
            ) from e

        except ModbusTimeoutError as e:
            raise ModbusTimeoutError(
                f"Timeout error reading inverter ID {self.inverter_unit_id} at InverterData: {e}"
            ) from e

        await self.read_der_storage()

        """ Multiple MPPT Extension """
        if (
            self.use_mmppt_units
            and self.hub.mmppt_common[self.inverter_unit_id] is not None
        ):
            try:
                _LOGGER.debug(
                    "Reading component MmpptData(for_unit(%s))", self.inverter_unit_id
                )
                await self.hub.component_update(self.inverter_unit_id, self.mmppt_data)

                _log_component_fields(f"I{self.inverter_unit_id}", self.mmppt_data)

                for unit_index, mmppt_unit_data in enumerate(self.mmppt_data.units):
                    _log_component_fields(
                        f"I{self.inverter_unit_id} MMPPT{unit_index}", mmppt_unit_data
                    )

            except ModbusConnectionError as e:
                raise ModbusConnectionError(
                    f"Connection error reading inverter ID {self.inverter_unit_id} at MmpptData: {e}"
                ) from e

            except ModbusProtocolError as e:
                raise ModbusProtocolError(
                    f"Protocol error reading inverter ID {self.inverter_unit_id} at MmpptData: {e}"
                ) from e

            except ModbusTimeoutError as e:
                raise ModbusTimeoutError(
                    f"Timeout error reading inverter ID {self.inverter_unit_id} at MmpptData: {e}"
                ) from e

        """ Global Dynamic Power Control and Status """
        if self.hub.option_detect_extras and self.global_power_control is not False:
            try:
                _LOGGER.debug(
                    "Reading component GlobalDynamicPowerControl(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.global_power_control_data
                )
                self.global_power_control = True
                self._gpc_timeouts_count = 0

                _log_component_fields(
                    f"I{self.inverter_unit_id}", self.global_power_control_data
                )

                ir.async_delete_issue(
                    self.hub.hass, DOMAIN, self._feature_timeout_issue_id("gpc")
                )

            except (IllegalDataAddressError, IllegalFunctionError):
                self.global_power_control = False
                self._gpc_timeouts_count = 0
                _LOGGER.debug(
                    "I%s: global power control NOT available", self.inverter_unit_id
                )

            except (
                ModbusConnectionError,
                ModbusProtocolError,
                ModbusTimeoutError,
                ModbusExceptionError,
            ):
                # Anything other than a definitive rejection above is treated
                self._gpc_timeouts_count += 1
                give_up = self._gpc_timeouts_count >= RetrySettings.FeatureProbeTimeouts

                if give_up:
                    self.global_power_control = False
                    self._gpc_timeouts_count = 0
                    ir.async_create_issue(
                        self.hub.hass,
                        DOMAIN,
                        self._feature_timeout_issue_id("gpc"),
                        is_fixable=True,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="detect_timeout_gpc",
                        translation_placeholders={
                            "device_id": str(self.inverter_unit_id),
                            "host": self.hub.hub_host,
                        },
                        data={
                            "entry_id": self.hub.entry_id,
                            "inverter_unit_id": self.inverter_unit_id,
                        },
                    )
                    _LOGGER.debug(
                        "I%s: The inverter did not respond while reading data for "
                        "Global Dynamic Power Controls. These entities will be "
                        "unavailable.",
                        self.inverter_unit_id,
                    )
                else:
                    _LOGGER.debug(
                        "I%s: global power control read failed (%s of %s times) before "
                        "disabling.",
                        self.inverter_unit_id,
                        self._gpc_timeouts_count,
                        RetrySettings.FeatureProbeTimeouts,
                    )

        """ Advanced Power Control: Power Control Block """
        if self.hub.option_detect_extras and self.advanced_power_control is not False:
            try:
                _LOGGER.debug(
                    "Reading component AdvancedPowerControl(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.advanced_power_control_data
                )
                self.advanced_power_control = True
                self._apc_timeouts_count = 0

                _log_component_fields(
                    f"I{self.inverter_unit_id}", self.advanced_power_control_data
                )

                ir.async_delete_issue(
                    self.hub.hass, DOMAIN, self._feature_timeout_issue_id("apc")
                )

            except (IllegalDataAddressError, IllegalFunctionError):
                self.advanced_power_control = False
                self._apc_timeouts_count = 0
                _LOGGER.debug(
                    "I%s: advanced power control NOT available", self.inverter_unit_id
                )

            except (
                ModbusConnectionError,
                ModbusProtocolError,
                ModbusTimeoutError,
                ModbusExceptionError,
            ):
                self._apc_timeouts_count += 1
                give_up = self._apc_timeouts_count >= RetrySettings.FeatureProbeTimeouts

                if give_up:
                    self.advanced_power_control = False
                    self._apc_timeouts_count = 0
                    ir.async_create_issue(
                        self.hub.hass,
                        DOMAIN,
                        self._feature_timeout_issue_id("apc"),
                        is_fixable=True,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="detect_timeout_apc",
                        translation_placeholders={
                            "device_id": str(self.inverter_unit_id),
                            "host": self.hub.hub_host,
                        },
                        data={
                            "entry_id": self.hub.entry_id,
                            "inverter_unit_id": self.inverter_unit_id,
                        },
                    )
                    _LOGGER.debug(
                        "I%s: The inverter did not respond while reading data for "
                        "Advanced Power Controls. These entities will be unavailable.",
                        self.inverter_unit_id,
                    )
                else:
                    _LOGGER.debug(
                        "I%s: advanced power control read failed (%s of %s times) "
                        "before disabling.",
                        self.inverter_unit_id,
                        self._apc_timeouts_count,
                        RetrySettings.FeatureProbeTimeouts,
                    )

        """ Enhanced Dynamic Power Control """
        if self.hub.option_detect_extras and self.enhanced_power_control is not False:
            try:
                _LOGGER.debug(
                    "Reading component EnhancedDynamicPowerControl(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.enhanced_power_control_data
                )
                self.enhanced_power_control = True
                self._edpc_timeouts_count = 0

                _log_component_fields(
                    f"I{self.inverter_unit_id}", self.enhanced_power_control_data
                )

                ir.async_delete_issue(
                    self.hub.hass, DOMAIN, self._feature_timeout_issue_id("edpc")
                )

            except (IllegalDataAddressError, IllegalFunctionError):
                self.enhanced_power_control = False
                self._edpc_timeouts_count = 0
                _LOGGER.debug(
                    "I%s: enhanced dynamic power control NOT available",
                    self.inverter_unit_id,
                )

            except (
                ModbusConnectionError,
                ModbusProtocolError,
                ModbusTimeoutError,
                ModbusExceptionError,
            ):
                self._edpc_timeouts_count += 1
                give_up = (
                    self._edpc_timeouts_count >= RetrySettings.FeatureProbeTimeouts
                )

                if give_up:
                    self.enhanced_power_control = False
                    self._edpc_timeouts_count = 0
                    ir.async_create_issue(
                        self.hub.hass,
                        DOMAIN,
                        self._feature_timeout_issue_id("edpc"),
                        is_fixable=True,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="detect_timeout_edpc",
                        translation_placeholders={
                            "device_id": str(self.inverter_unit_id),
                            "host": self.hub.hub_host,
                        },
                        data={
                            "entry_id": self.hub.entry_id,
                            "inverter_unit_id": self.inverter_unit_id,
                        },
                    )
                    _LOGGER.debug(
                        "I%s: The inverter did not respond while reading data for "
                        "Enhanced Dynamic Power Controls. These entities will be "
                        "unavailable.",
                        self.inverter_unit_id,
                    )
                else:
                    _LOGGER.debug(
                        "I%s: enhanced dynamic power control read failed (%s of %s "
                        "times) before disabling.",
                        self.inverter_unit_id,
                        self._edpc_timeouts_count,
                        RetrySettings.FeatureProbeTimeouts,
                    )

        """ Power Control Options: Site Limit Control """
        if self.hub.option_site_limit_control and self.site_limit_control is not False:
            try:
                _LOGGER.debug(
                    "Reading component SiteLimitControl(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.site_limit_control_data
                )
                self.site_limit_control = True

                _log_component_fields(
                    f"I{self.inverter_unit_id}", self.site_limit_control_data
                )

            except ModbusExceptionError:
                # Before v4.0.0 we were reading Ext_Prod_Max in its own detection block.
                # revisit with own block or exclude Ext_Prod_Max and retry
                self.site_limit_control = False
                _LOGGER.debug(
                    "I%s: site limit control NOT available", self.inverter_unit_id
                )

            except ModbusConnectionError as e:
                raise ModbusConnectionError(
                    f"Connection error reading inverter ID {self.inverter_unit_id} "
                    f"at SiteLimitControl: {e}"
                ) from e

            except ModbusProtocolError as e:
                raise ModbusProtocolError(
                    f"Protocol error reading inverter ID {self.inverter_unit_id} "
                    f"at SiteLimitControl: {e}"
                ) from e

            except ModbusTimeoutError as e:
                raise ModbusTimeoutError(
                    f"Timeout error reading inverter ID {self.inverter_unit_id} "
                    f"at SiteLimitControl: {e}"
                ) from e

        """ Power Control Options: Storage Control """
        if self.hub.option_storage_control and self.storage_control is not False:
            if self.has_battery is None:
                self.has_battery = False
                for battery in self.hub.batteries:
                    if self.inverter_unit_id == battery.inverter_unit_id:
                        self.has_battery = True

            try:
                _LOGGER.debug(
                    "Reading component StorageControl(for_unit(%s))",
                    self.inverter_unit_id,
                )
                await self.hub.component_update(
                    self.inverter_unit_id, self.storage_control_data
                )
                self.storage_control = True

                _log_component_fields(
                    f"I{self.inverter_unit_id}", self.storage_control_data
                )

            except ModbusExceptionError:
                self.storage_control = False
                _LOGGER.debug(
                    "I%s: storage control NOT available", self.inverter_unit_id
                )

            except ModbusConnectionError as e:
                raise ModbusConnectionError(
                    f"Connection error reading inverter ID {self.inverter_unit_id} "
                    f"at StorageControl: {e}"
                ) from e

            except ModbusProtocolError as e:
                raise ModbusProtocolError(
                    f"Protocol error reading inverter ID {self.inverter_unit_id} "
                    f"at StorageControl: {e}"
                ) from e

            except ModbusTimeoutError as e:
                raise ModbusTimeoutError(
                    f"Timeout error reading inverter ID {self.inverter_unit_id} "
                    f"at StorageControl: {e}"
                ) from e

    async def write(
        self, component, field: str, value, count_write: bool = True
    ) -> None:
        """Write a Component field.

        count_write=False is for dynamic setpoints that don't count against
        flash wear the write count sensor is meant to track.
        """
        await self.hub.component_write(self.inverter_unit_id, component, field, value)

        if not count_write:
            return

        self.write_count += 1
        for listener in list(self.write_count_listeners):
            listener()

    async def write_lim_ctl_mode_bits(self, clear_mask: int, set_mask: int) -> int:
        """Clear and set bits in E_Lim_Ctl_Mode, keeping the other bits.

        The site limit switches and the limit control mode select share a
        register, so we need a lock for each one. Returns the value written.
        """
        async with self._lim_ctl_mode_lock:
            try:
                await async_update_with_retry(self.site_limit_control_data)
            except ModbusError as e:
                raise HomeAssistantError(
                    f"Unable to read site limit control mode from inverter ID "
                    f"{self.inverter_unit_id}: {e}"
                ) from e

            current = self.site_limit_control_data.E_Lim_Ctl_Mode
            if current is None or current == SunSpecNotImpl.UINT16:
                raise HomeAssistantError(
                    f"Site limit control mode is not available on inverter ID "
                    f"{self.inverter_unit_id}."
                )

            new_bits = (current & ~clear_mask) | set_mask
            await self.write(self.site_limit_control_data, "E_Lim_Ctl_Mode", new_bits)
            return new_bits

    @property
    def fw_version(self) -> str | None:
        """Return the fw version."""
        return getattr(self.inverter_common, "C_Version", None)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid_base)},
            name=self.name,
            manufacturer=self.manufacturer,
            model=self.model,
            serial_number=self.serial,
            sw_version=self.fw_version,
            hw_version=self.option,
        )

    @property
    def device_registry_id(self) -> str | None:
        """Return the current device registry ID, or None if not registered."""
        device = dr.async_get(self.hub.hass).async_get_device_by_identifier(
            (DOMAIN, self.uid_base), self.hub.entry_id
        )
        return device.id if device is not None else None

    @property
    def enhanced_power_control_device_info(self) -> ChildDeviceInfo:
        """Return the device info of the Enhanced Dynamic Power Control child."""
        return ChildDeviceInfo(
            identifiers={(DOMAIN, f"{self.uid_base}_edpc")},
            name="Enhanced Dynamic Power Control",
            parent_device_id=self.device_registry_id,
        )

    @property
    def is_mmppt(self) -> bool:
        """Return True if mmppt."""
        return self.hub.mmppt_common[self.inverter_unit_id] is not None

    @property
    def use_status_vendor4(self) -> bool:
        """Return the use status vendor4."""
        return self._use_status_vendor4

    @property
    def use_mmppt_units(self) -> bool:
        """Return the use mmppt units."""
        return self._use_mmppt_units

    @property
    def has_storage_control(self) -> bool | None:
        """Return True if storage control."""
        return self.storage_control

    @property
    def has_global_power_control(self) -> bool | None:
        """Return True if global power control."""
        return self.global_power_control

    @property
    def has_advanced_power_control(self) -> bool | None:
        """Return True if advanced power control."""
        return self.advanced_power_control

    @property
    def has_enhanced_power_control(self) -> bool | None:
        """Return True if enhanced dynamic power control."""
        return self.enhanced_power_control

    @property
    def has_site_limit_control(self) -> bool | None:
        """Return True if site limit control."""
        return self.site_limit_control


class SolarEdgeSystem:
    """Defines the virtual SolarEdge system device.

    This device holds values calculated from the other devices on the hub.
    It does not read any Modbus registers of its own, and never alters the
    values of the devices it reads from.

    The power values follow the template sensors for a system without batteries
    from the wiki page Template-Sensors-for-Power-and-Energy, with the inputs
    summed across all inverters. Self consumption (pv_load) is the exception: it
    uses solar_ac_power instead of the inverter DC power, so it doesn't include
    the inverter conversion loss.

    Sign conventions of the inputs:
        inverter DC power: positive is flowing from the DC bus to the inverter
        inverter AC power: positive is flowing from the inverter to the site
        meter AC power: positive is exported to the grid
    """

    manufacturer = "SolarEdge"
    model = "Virtual System"

    def __init__(self, hub: SolarEdgeModbusMultiHub) -> None:
        """Initialize the solar edge system."""
        self.hub = hub
        self.uid_base = f"{hub.entry_id}_system"
        self.name = f"{hub.hub_id.capitalize()} System"
        # meter uid_base -> scope, set by the select entities once restored
        self.production_meter_scopes: dict[str, MeterScope] = {}

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid_base)},
            name=self.name,
            manufacturer=self.manufacturer,
            model=self.model,
        )

    @property
    def export_import_meters(self) -> list:
        """Return the meters with the Export+Import role."""
        return [m for m in self.hub.meters if m.meter_role == MeterRole.EXPORT_IMPORT]

    @property
    def production_meters(self) -> list:
        """Return the meters with the Production role."""
        return [m for m in self.hub.meters if m.meter_role == MeterRole.PRODUCTION]

    @property
    def has_storage(self) -> bool:
        """Return True if battery detection found any batteries on the hub.

        SunSpec DER storage (model 713) is not counted: inverters can report
        it with no battery connected.
        """
        return bool(self.hub.batteries)

    @property
    def power_keys(self) -> list[str]:
        """Return the keys of power_values that apply to this hub."""
        if self.has_storage:
            return []

        keys = ["solar_generation"]
        if self.export_import_meters:
            keys += ["consumption", "grid_load", "pv_grid", "pv_load"]
        return keys

    def _sum_inverters(self, value_fn) -> float | None:
        """Return value_fn summed over all inverters, or None if any is missing.

        A configured inverter skipped during setup would make the total too low,
        so the total is None until it is found.
        """
        if self.hub.skipped_inverter_ids:
            return None
        return self._sum_all(value_fn(i) for i in self.hub.inverters)

    @property
    def power_values(self) -> dict[str, float | None]:
        """Return the system power values in watts, None where an input is invalid.

        Only valid for a system without batteries.
        """
        solar = self._sum_inverters(self._inverter_dc_power)
        iac = self._sum_inverters(self._inverter_ac_power)
        m = self._sum_all(self._meter_ac_power(x) for x in self.export_import_meters)

        pv_grid = self._calc(lambda m: max(m, 0), m)
        return {
            "solar_generation": solar,
            "consumption": self._calc(lambda iac, m: iac - m, iac, m),
            "grid_load": self._calc(lambda m: abs(min(m, 0)), m),
            "pv_grid": pv_grid,
            "pv_load": self._calc(
                lambda s, g: max(s - g, 0), self.solar_ac_power, pv_grid
            ),
        }

    def production_meter_scope(self, meter) -> MeterScope:
        """Return what a Production meter measures, Inverter Only by default.

        Modbus can't tell whether a meter measures the whole site or only the
        inverter it is part of, so the user sets it.
        """
        return self.production_meter_scopes.get(meter.uid_base, MeterScope.INVERTER)

    @property
    def site_production_meters(self) -> list:
        """Return the Production meters set to measure the whole site."""
        return [
            m
            for m in self.production_meters
            if self.production_meter_scope(m) == MeterScope.SITE
        ]

    def _inverter_production_meters(self, inverter) -> list:
        """Return the Production meters that measure only this inverter."""
        return [
            m
            for m in self.production_meters
            if m.inverter_unit_id == inverter.inverter_unit_id
            and self.production_meter_scope(m) == MeterScope.INVERTER
        ]

    @property
    def solar_ac_source(self) -> str:
        """Return where solar_ac_power comes from: meter, inverter, or mixed."""
        if self.site_production_meters:
            return "meter"
        metered = [
            bool(self._inverter_production_meters(i)) for i in self.hub.inverters
        ]
        if metered and all(metered):
            return "meter"
        if any(metered):
            return "mixed"
        return "inverter"

    @property
    def solar_ac_power(self) -> float | None:
        """Return the total solar AC power in watts, None if an input is invalid.

        Production meters set to Whole Site are summed and used alone. Otherwise
        each inverter uses its own Inverter Only Production meters if it has any,
        or its AC power. An inverter charging batteries from the grid is not
        solar production, so its AC power is limited to zero or more.

        Whole Site meters don't need every inverter, but the per inverter total
        is None while a configured inverter is skipped.

        The value is None until every Production meter scope is set, so a
        reported value never uses the default in place of a restored scope.

        With batteries the value is None. The batteries are DC coupled, so both
        the inverter AC power and a Production meter on the inverter AC output
        include battery discharge, which can't be separated from solar.
        Batteries that were not found can't be checked for.
        """
        if self.has_storage:
            return None
        if any(
            m.uid_base not in self.production_meter_scopes
            for m in self.production_meters
        ):
            return None
        if site_meters := self.site_production_meters:
            return self._sum_all(self._meter_ac_power(m) for m in site_meters)
        return self._sum_inverters(self._inverter_solar_ac_power)

    def _inverter_solar_ac_power(self, inverter) -> float | None:
        """Return the solar AC power of one inverter, None if an input is invalid."""
        if meters := self._inverter_production_meters(inverter):
            return self._sum_all(self._meter_ac_power(m) for m in meters)
        return self._calc(lambda v: max(v, 0), self._inverter_ac_power(inverter))

    @staticmethod
    def _inverter_ac_power(inverter) -> float | None:
        return scale_sunspec_int16(
            inverter.inverter_data.AC_Power, inverter.inverter_data.AC_Power_SF
        )

    @staticmethod
    def _inverter_dc_power(inverter) -> float | None:
        return scale_sunspec_int16(
            inverter.inverter_data.I_DC_Power, inverter.inverter_data.I_DC_Power_SF
        )

    @staticmethod
    def _meter_ac_power(meter) -> float | None:
        return scale_sunspec_int16(
            meter.meter_data.AC_Power, meter.meter_data.AC_Power_SF
        )

    @staticmethod
    def _sum_all(values) -> float | None:
        """Return the sum of values, or None if any value is None or there are none."""
        values = list(values)
        if not values or any(value is None for value in values):
            return None
        return sum(values)

    @staticmethod
    def _calc(fn, *args) -> float | None:
        """Return fn(*args), or None if any argument is None."""
        if any(arg is None for arg in args):
            return None
        return fn(*args)


class SolarEdgeMMPPTUnit:
    """Defines a SolarEdge inverter MMPPT unit."""

    def __init__(
        self, inverter: SolarEdgeInverter, hub: SolarEdgeModbusMultiHub, unit: int
    ) -> None:
        """Initialize the solar edge mmppt unit."""
        self.inverter = inverter
        self.hub = hub
        self.unit = unit
        self.mmppt_key = f"mmppt_{self.unit}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.inverter.uid_base, self.mmppt_key)},
            name=f"{self.inverter.name} MPPT{self.unit}",
            manufacturer=self.inverter.manufacturer,
            model=self.inverter.model,
            hw_version=f"ID {self.mmppt_id}",
            serial_number=f"{self.mmppt_idstr}",
            via_device_id=self.inverter.device_registry_id,
        )

    @property
    def mmppt_id(self) -> str:
        """Return the mmppt id."""
        return self.inverter.mmppt_data.units[self.unit].ID

    @property
    def mmppt_idstr(self) -> str:
        """Return the mmppt idstr."""
        return self.inverter.mmppt_data.units[self.unit].IDStr


class SolarEdgeMeter:
    """Defines a SolarEdge meter."""

    def __init__(
        self, device_id: int, meter_id: int, hub: SolarEdgeModbusMultiHub
    ) -> None:
        """Initialize the solar edge meter."""
        self.inverter_unit_id = device_id
        self.hub = hub
        self.meter_id = meter_id
        self.has_parent = True
        self.inverter_common = self.hub.inverter_common[self.inverter_unit_id]
        self.mmppt_common = self.hub.mmppt_common[self.inverter_unit_id]
        self.parent_inverter: SolarEdgeInverter | None = None

        try:
            self.start_address = METER_REG_BASE[self.meter_id]
        except KeyError as err:
            raise DeviceInvalid(f"Invalid meter_id {self.meter_id}") from err

        if self.mmppt_common is not None:
            if self.mmppt_common.mmppt_Units == 2:
                self.start_address = self.start_address + 50
            elif self.mmppt_common.mmppt_Units == 3:
                self.start_address = self.start_address + 70
            else:
                raise DeviceInvalid(
                    f"Invalid mmppt_Units value {self.mmppt_common.mmppt_Units}"
                )

        self.base_offset = self.start_address - METER_REG_BASE[1]

        self.meter_info = MeterInfo(
            self.hub.connection.for_unit(self.inverter_unit_id),
            base_offset=self.base_offset,
        )
        self.meter_data = MeterData(
            self.hub.connection.for_unit(self.inverter_unit_id),
            base_offset=self.base_offset,
        )

    async def init_device(self) -> None:
        """Init device."""
        try:
            _LOGGER.debug(
                "Reading component MeterInfo(for_unit(%s),base_offset=%s)",
                self.inverter_unit_id,
                self.base_offset,
            )
            await self.hub.component_update(self.inverter_unit_id, self.meter_info)

            _log_component_fields(
                f"I{self.inverter_unit_id}M{self.meter_id}", self.meter_info
            )

            if (
                self.meter_info.C_SunSpec_DID == SunSpecNotImpl.UINT16
                or self.meter_info.C_SunSpec_DID != 0x0001
                or self.meter_info.C_SunSpec_Length != 65
            ):
                raise DeviceInvalid(
                    f"Meter I{self.inverter_unit_id}M{self.meter_id} ident incorrect or not installed."
                )

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:
            raise DeviceInvalid(
                f"Error reading MeterInfo(for_unit({self.inverter_unit_id}),base_offset={self.base_offset}): {e}"
            ) from e

        except ModbusExceptionError as err:
            raise DeviceInvalid(
                f"Meter I{self.inverter_unit_id}M{self.meter_id}: unsupported address"
            ) from err

        self.manufacturer = self.meter_info.C_Manufacturer
        self.model = self.meter_info.C_Model
        self.option = self.meter_info.C_Option
        self.fw_version = self.meter_info.C_Version
        self.serial = self.meter_info.C_SerialNumber
        self.device_address = self.meter_info.C_Device_address
        self.name = (
            f"{self.hub.hub_id.capitalize()} I{self.inverter_unit_id} M{self.meter_id}"
        )

        inverter_model = self.inverter_common.C_Model
        inerter_serial = self.inverter_common.C_SerialNumber
        self.uid_base = f"{inverter_model}_{inerter_serial}_M{self.meter_id}"

    async def read_modbus_data(self) -> None:
        """Read modbus data."""
        try:
            _LOGGER.debug(
                "Reading component MeterData(for_unit(%s),base_offset=%s)",
                self.inverter_unit_id,
                self.base_offset,
            )
            await self.hub.component_update(self.inverter_unit_id, self.meter_data)

        except ModbusConnectionError as e:
            raise ModbusConnectionError(
                f"Connection error reading inverter ID {self.inverter_unit_id} at MeterData: {e}"
            ) from e

        except ModbusProtocolError as e:
            raise ModbusProtocolError(
                f"Protocol error reading inverter ID {self.inverter_unit_id} at MeterData: {e}"
            ) from e

        except ModbusTimeoutError as e:
            raise ModbusTimeoutError(
                f"Timeout error reading inverter ID {self.inverter_unit_id} at MeterData: {e}"
            ) from e

        _log_component_fields(
            f"I{self.inverter_unit_id}M{self.meter_id}", self.meter_data
        )

        if (
            self.meter_data.C_SunSpec_DID == SunSpecNotImpl.UINT16
            or self.meter_data.C_SunSpec_DID not in [201, 202, 203, 204]
            or self.meter_data.C_SunSpec_Length != 105
        ):
            raise DeviceInvalid(
                f"Meter {self.meter_id} ident incorrect or not installed."
            )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid_base)},
            name=self.name,
            manufacturer=self.manufacturer,
            model=self.model,
            serial_number=self.serial,
            sw_version=self.fw_version,
            hw_version=self.option,
            via_device_id=self.via_device_id,
        )

    @property
    def via_device_id(self) -> str | None:
        """Return the device registry ID of the parent device."""
        if self.parent_inverter is None:
            return None
        return self.parent_inverter.device_registry_id

    @property
    def meter_role(self) -> MeterRole:
        """Return the meter role reported in C_Option."""
        option = (getattr(self, "option", None) or "").strip(" \x00").lower()
        try:
            return MeterRole(option)
        except ValueError:
            return MeterRole.UNKNOWN


class SolarEdgeBattery:
    """Defines a SolarEdge battery."""

    def __init__(
        self, device_id: int, battery_id: int, hub: SolarEdgeModbusMultiHub
    ) -> None:
        """Initialize the solar edge battery."""
        self.inverter_unit_id = device_id
        self.hub = hub
        self.battery_id = battery_id
        self.has_parent = True
        self.inverter_common = self.hub.inverter_common[self.inverter_unit_id]
        self.parent_inverter: SolarEdgeInverter | None = None

        try:
            self.base_offset = BATTERY_REG_BASE[self.battery_id] - BATTERY_REG_BASE[1]
        except KeyError as err:
            raise DeviceInvalid(f"Invalid battery_id {self.battery_id}") from err

        self.battery_info = BatteryInfo(
            self.hub.connection.for_unit(self.inverter_unit_id),
            base_offset=self.base_offset,
        )
        self.battery_data = BatteryData(
            self.hub.connection.for_unit(self.inverter_unit_id),
            base_offset=self.base_offset,
        )

    async def init_device(self) -> None:
        """Init device."""
        try:
            _LOGGER.debug(
                "Reading component BatteryInfo(for_unit(%s),base_offset=%s)",
                self.inverter_unit_id,
                self.base_offset,
            )
            # On a shared connection the request can wait in line behind other
            # consumers, which request_timeout does not account for. There the
            # probe gets a fixed limit, but never less than one of our requests.
            probe_timeout = (
                max(SHARED_BATTERY_PROBE_TIMEOUT, self.hub.request_timeout)
                if isinstance(self.hub.connection, SharedUnits)
                else self.hub.request_timeout
            )
            async with asyncio.timeout(probe_timeout):
                # only try battery once during init, otherwise this takes too long
                await self.hub.component_update(
                    self.inverter_unit_id, self.battery_info
                )

            _log_component_fields(
                f"I{self.inverter_unit_id}B{self.battery_id}", self.battery_info
            )

        except TimeoutError as err:
            raise DeviceInvalid(
                f"Timeout BatteryInfo(for_unit({self.inverter_unit_id}),base_offset={self.base_offset})"
            ) from err

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:
            raise DeviceInvalid(
                f"Error reading BatteryInfo(for_unit({self.inverter_unit_id}),base_offset={self.base_offset}): {e}"
            ) from e

        except ModbusExceptionError as err:
            raise DeviceInvalid(
                f"Battery I{self.inverter_unit_id}B{self.battery_id}: unsupported address"
            ) from err

        if (
            float_to_hex(self.battery_info.B_RatedEnergy) == hex(SunSpecNotImpl.FLOAT32)
            or self.battery_info.B_RatedEnergy <= 0
        ):
            raise DeviceInvalid(f"Battery {self.battery_id} not usable (rating <=0)")

        self.manufacturer = self.battery_info.B_Manufacturer
        self.model = self.battery_info.B_Model
        self.option = ""
        self.fw_version = self.battery_info.B_Version
        self.serial = self.battery_info.B_SerialNumber
        self.device_address = self.battery_info.B_Device_Address
        self.name = (
            f"{self.hub.hub_id.capitalize()} "
            f"I{self.inverter_unit_id} B{self.battery_id}"
        )

        inverter_model = self.inverter_common.C_Model
        inerter_serial = self.inverter_common.C_SerialNumber
        self.uid_base = f"{inverter_model}_{inerter_serial}_B{self.battery_id}"

    async def read_modbus_data(self) -> None:
        """Read modbus data."""
        try:
            _LOGGER.debug(
                "Reading component BatteryData(for_unit(%s),base_offset=%s)",
                self.inverter_unit_id,
                self.base_offset,
            )
            await self.hub.component_update(self.inverter_unit_id, self.battery_data)

        except ModbusConnectionError as e:
            raise ModbusConnectionError(
                f"Connection error reading inverter ID {self.inverter_unit_id} at BatteryData: {e}"
            ) from e

        except ModbusProtocolError as e:
            raise ModbusProtocolError(
                f"Protocol error reading inverter ID {self.inverter_unit_id} at BatteryData: {e}"
            ) from e

        except ModbusTimeoutError as e:
            raise ModbusTimeoutError(
                f"Timeout error reading inverter ID {self.inverter_unit_id} at BatteryData: {e}"
            ) from e

        _log_component_fields(
            f"I{self.inverter_unit_id}B{self.battery_id}", self.battery_data
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid_base)},
            name=self.name,
            manufacturer=self.manufacturer,
            model=self.model,
            serial_number=self.serial,
            sw_version=self.fw_version,
            via_device_id=self.via_device_id,
        )

    @property
    def via_device_id(self) -> str | None:
        """Return the device registry ID of the parent device."""
        if self.parent_inverter is None:
            return None
        return self.parent_inverter.device_registry_id

    @property
    def allow_battery_energy_reset(self) -> bool:
        """Return the allow battery energy reset."""
        return self.hub.allow_battery_energy_reset

    @property
    def battery_rating_adjust(self) -> int:
        """Return the battery rating adjust."""
        return self.hub.battery_rating_adjust

    @property
    def battery_energy_reset_cycles(self) -> int:
        """Return the battery energy reset cycles."""
        return self.hub.battery_energy_reset_cycles


class SolarEdgeEVSE:
    """Class that defines a SolarEdge EVSE."""

    def __init__(self, device_id: int, hub: SolarEdgeModbusMultiHub) -> None:
        """Initialize the solar edge evse."""
        self.evse_unit_id = device_id
        self.hub = hub
        self.has_parent = False
        self.sunspec_models = None

        self.evse_common = EvseCommon(self.hub.connection.for_unit(self.evse_unit_id))

    async def init_device(self) -> None:
        """Set up data about the device from modbus."""

        try:
            _LOGGER.debug(
                "Reading component EvseCommon(for_unit(%s))", self.evse_unit_id
            )
            await self.hub.component_update(self.evse_unit_id, self.evse_common)

            _log_component_fields(f"E{self.evse_unit_id}", self.evse_common)

        except (ModbusConnectionError, ModbusProtocolError, ModbusTimeoutError) as e:
            raise DeviceInvalid(
                f"Error reading evse ID {self.evse_unit_id} at EvseCommon: {e}"
            ) from e

        except ModbusExceptionError as err:
            raise DeviceInvalid(f"ID {self.evse_unit_id} is not SunSpec.") from err

        if not self.evse_common.has_sunspec_header():
            raise DeviceInvalid(f"ID {self.evse_unit_id} is not SunSpec.")

        self.manufacturer = self.evse_common.C_Manufacturer
        self.model = self.evse_common.C_Model
        self.option = self.evse_common.C_Option
        self.serial = self.evse_common.C_SerialNumber
        self.device_address = self.evse_common.C_Device_address
        self.name = f"{self.hub.hub_id.capitalize()} E{self.evse_unit_id}"
        self.uid_base = f"{self.model}_{self.serial}"

    async def read_modbus_data(self) -> None:
        """Read and update dynamic modbus registers."""

        try:
            _LOGGER.debug(
                "Reading component EvseCommon(for_unit(%s))", self.evse_unit_id
            )
            await self.hub.component_update(self.evse_unit_id, self.evse_common)

            _log_component_fields(f"E{self.evse_unit_id}", self.evse_common)

        except ModbusExceptionError:
            _LOGGER.error("E%s: EVSE register(s) NOT available", self.evse_unit_id)

        except ModbusConnectionError as e:
            raise ModbusConnectionError(
                f"Connection error reading evse ID {self.evse_unit_id} at EvseCommon: {e}"
            ) from e

        except ModbusProtocolError as e:
            raise ModbusProtocolError(
                f"Protocol error reading evse ID {self.evse_unit_id} at EvseCommon: {e}"
            ) from e

        except ModbusTimeoutError as e:
            raise ModbusTimeoutError(
                f"Timeout error reading evse ID {self.evse_unit_id} at EvseCommon: {e}"
            ) from e

    @property
    def fw_version(self) -> str | None:
        """Return the fw version."""
        return getattr(self.evse_common, "C_Version", None)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid_base)},
            name=self.name,
            manufacturer=self.manufacturer,
            model=self.model,
            serial_number=self.serial,
            sw_version=self.fw_version,
            hw_version=self.option,
        )
