"""Config flow for the SolarEdge Modbus Multi integration."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from typing import Any

from homeassistant import config_entries
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import voluptuous as vol

from .const import (
    BYPASS_DEVICE_CHECK,
    DEFAULT_NAME,
    DOMAIN,
    SETUP_MANUAL,
    SETUP_SCAN_FAST,
    SETUP_SCAN_FULL,
    SETUP_TYPE,
    ZEROCONF_PROBE_TIMEOUT,
    ConfDefaultFlag,
    ConfDefaultInt,
    ConfDefaultStr,
    ConfName,
)
from .helpers import default_virtual_system, device_list_from_string, host_valid
from .scanner import ScannerConnectionError, SolarEdgeDeviceScanner

_LOGGER = logging.getLogger(__name__)

# NumberSelector returns a float, but these values are stored as integers. There
# is no min or max because the flow steps check the range, which gives the user a
# translated error.
INTEGER_SELECTOR = vol.All(
    NumberSelector(NumberSelectorConfig(mode=NumberSelectorMode.BOX)),
    vol.Coerce(int),
)


def generate_config_schema(step_id: str, user_input: dict[str, Any]) -> vol.Schema:
    """Generate config flow or repair schema."""
    schema: dict[vol.Marker, Any] = {}

    if step_id == "user":
        schema |= {
            vol.Required(CONF_NAME, default=user_input[CONF_NAME]): TextSelector()
        }

    if step_id in ["reconfigure", "confirm", "user"]:
        schema |= {
            vol.Required(CONF_HOST, default=user_input[CONF_HOST]): TextSelector(),
            vol.Required(CONF_PORT, default=user_input[CONF_PORT]): INTEGER_SELECTOR,
            vol.Required(
                f"{ConfName.DEVICE_LIST}",
                default=user_input[ConfName.DEVICE_LIST],
            ): TextSelector(),
        }

    return vol.Schema(schema)


class SolaredgeModbusMultiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for SolarEdge Modbus Multi."""

    VERSION = 2
    MINOR_VERSION = 3

    def __init__(self) -> None:
        """Initialize the config flow."""
        super().__init__()
        self._scan_task = None
        self._scan_user_input = None
        self._scan_task_result = None
        self._pending_entry = None
        self._discovered = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Create the options flow for SolarEdge Modbus Multi."""
        return SolaredgeModbusMultiOptionsFlowHandler()

    @staticmethod
    async def _async_port_open(
        host: str, port: int, timeout: float = ZEROCONF_PROBE_TIMEOUT
    ) -> bool:
        """Check if a TCP port actually accepts connections.

        mDNS only confirms a device advertised itself, not that its Modbus TCP
        port is actually reachable.
        """
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
        except (OSError, asyncio.TimeoutError):
            return False

        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass

        await asyncio.sleep(1.0)
        return True

    async def _async_update_progress_bar(self, scanned: int, total: int) -> None:
        try:
            progress = scanned / total if total > 0 else 0
            self.async_update_progress(progress)
        except asyncio.CancelledError:
            pass

    async def _async_scan_devices(self, user_input: dict[str, Any]) -> list[int]:
        """Scanner job for async_create_task."""
        scanner = SolarEdgeDeviceScanner(
            host=user_input[CONF_HOST],
            port=user_input[CONF_PORT],
            scan_retries=2,
            scan_timeout=0.7,
        )

        try:
            await scanner.connect()

            if self.init_info[SETUP_TYPE] == SETUP_SCAN_FAST:
                device_range = list(range(1, 33))
            elif self.init_info[SETUP_TYPE] == SETUP_SCAN_FULL:
                device_range = list(range(1, 248))
            else:
                raise HomeAssistantError(  # noqa: TRY301
                    f"Unknown setup type: {self.init_info[SETUP_TYPE]}"
                )

            scan_return = await scanner.scan_list(
                device_range,
                progress_callback=self._async_update_progress_bar,
            )

        except Exception as e:  # noqa: BLE001
            scan_return = e

        finally:
            await scanner.disconnect()
            await asyncio.sleep(1.0)

        return scan_return

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[SETUP_SCAN_FAST, SETUP_SCAN_FULL, SETUP_MANUAL],
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a SolarEdge Modbus/TCP gateway discovered via mDNS."""
        host = discovery_info.host.lower()
        port = discovery_info.port
        hostname = discovery_info.hostname.rstrip(".").lower()
        discovered_ips = {ip.lower() for ip in discovery_info.addresses}

        # A manually configured entry may use the mDNS hostname, a DNS
        # name that resolves to the same device, or a different one of
        # the device's advertised addresses. unique_id is host:port,
        # so none of those would match this discovery's unique_id even
        # though it's the same device.
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data.get(CONF_PORT) != port:
                continue

            existing_host = entry.data.get(CONF_HOST, "").lower()

            if existing_host in discovered_ips or existing_host == hostname:
                return self.async_abort(reason="already_configured")

            try:
                ipaddress.ip_address(existing_host)
                continue  # an IP that didn't match above is a different host
            except ValueError:
                pass  # not an IP - may be a DNS name, try resolving it

            try:
                addr_info = await asyncio.wait_for(
                    self.hass.loop.getaddrinfo(existing_host, None), timeout=5.0
                )
            except (OSError, asyncio.TimeoutError):
                continue

            if {info[4][0].lower() for info in addr_info} & discovered_ips:
                return self.async_abort(reason="already_configured")

        await self.async_set_unique_id(f"{host}:{port}")
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        if not await self._async_port_open(host, port):
            return self.async_abort(reason="cannot_connect")

        self._discovered = {CONF_HOST: host, CONF_PORT: port}
        self.context["title_placeholders"] = {"host": host}

        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm setup of a discovered SolarEdge Modbus/TCP gateway."""
        if user_input is not None:
            self.init_info = {SETUP_TYPE: SETUP_SCAN_FAST}

            return await self.async_step_scan_ask_host(
                {
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_HOST: self._discovered[CONF_HOST],
                    CONF_PORT: self._discovered[CONF_PORT],
                }
            )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema(
                {vol.Optional(CONF_NAME, default=DEFAULT_NAME): TextSelector()}
            ),
            description_placeholders={
                CONF_HOST: self._discovered[CONF_HOST],
                CONF_PORT: str(self._discovered[CONF_PORT]),
            },
        )

    async def async_step_scan_fast(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step scan fast."""
        self.init_info = {SETUP_TYPE: SETUP_SCAN_FAST}
        return await self.async_step_scan_ask_host()

    async def async_step_scan_full(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step scan full."""
        self.init_info = {SETUP_TYPE: SETUP_SCAN_FULL}
        return await self.async_step_scan_ask_host()

    async def async_step_manual_list(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step manual list."""
        return await self.async_step_manual()

    async def async_step_scan_ask_host(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the scan step - ask for host/port and perform scan with progress."""
        errors = {}

        # If we have a scan task running, show progress
        if self._scan_task:
            if not self._scan_task.done():
                return self.async_show_progress(
                    step_id="scan_ask_host",
                    progress_action="scanning_for_inverters",
                    progress_task=self._scan_task,
                )

            self._scan_task_result = await self._scan_task
            self._scan_task = None

            return self.async_show_progress_done(next_step_id="scan_complete")

        # Process user input and validate
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].lower()

            if not host_valid(user_input[CONF_HOST]):
                errors[CONF_HOST] = "invalid_host"
            elif not 1 <= user_input[CONF_PORT] <= 65535:
                errors[CONF_PORT] = "invalid_tcp_port"
            else:
                new_unique_id = f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                await self.async_set_unique_id(new_unique_id)

                self._abort_if_unique_id_configured()

                # Store user input and create scan task
                self._scan_user_input = user_input
                self._scan_task = self.hass.async_create_task(
                    self._async_scan_devices(user_input),
                    f"Scan for SolarEdge inverters at {user_input[CONF_HOST]}:{user_input[CONF_PORT]}",
                )

                # Show progress immediately
                return self.async_show_progress(
                    step_id="scan_ask_host",
                    progress_action="scanning_for_inverters",
                    progress_task=self._scan_task,
                )

        else:
            user_input = {
                CONF_NAME: DEFAULT_NAME,
                CONF_HOST: "",
                CONF_PORT: ConfDefaultInt.PORT,
                ConfName.DEVICE_LIST: ConfDefaultStr.DEVICE_LIST,
            }

        return self.async_show_form(
            step_id="scan_ask_host",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_NAME, default=user_input[CONF_NAME]
                    ): TextSelector(),
                    vol.Required(
                        CONF_HOST, default=user_input[CONF_HOST]
                    ): TextSelector(),
                    vol.Required(
                        CONF_PORT, default=user_input[CONF_PORT]
                    ): INTEGER_SELECTOR,
                },
            ),
            errors=errors,
        )

    async def async_step_scan_complete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Complete the scan and create the config entry."""

        host = self._scan_user_input[CONF_HOST]
        port = self._scan_user_input[CONF_PORT]

        if isinstance(self._scan_task_result, Exception):
            _LOGGER.error(
                "Scan for inverters at %s:%s failed: %s",
                host,
                port,
                self._scan_task_result,
            )
            return self.async_abort(reason="scan_failed")

        if not self._scan_task_result:
            return self.async_abort(
                reason="no_inverters_found",
                description_placeholders={"host": host, "port": str(port)},
            )

        self._scan_user_input[ConfName.DEVICE_LIST] = self._scan_task_result

        self._pending_entry = {
            "title": self._scan_user_input[CONF_NAME],
            "data": self._scan_user_input,
        }

        return await self.async_step_features_info()

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the manual config flow step."""
        errors = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].lower()
            user_input[ConfName.DEVICE_LIST] = re.sub(
                r"\s+", "", user_input[ConfName.DEVICE_LIST], flags=re.UNICODE
            )

            if not host_valid(user_input[CONF_HOST]):
                errors[CONF_HOST] = "invalid_host"
            elif not 1 <= user_input[CONF_PORT] <= 65535:
                errors[CONF_PORT] = "invalid_tcp_port"
            elif user_input[BYPASS_DEVICE_CHECK]:
                try:
                    device_list = device_list_from_string(
                        user_input[ConfName.DEVICE_LIST]
                    )
                except HomeAssistantError as e:
                    errors[ConfName.DEVICE_LIST] = f"{e}"
                else:
                    if not 1 <= len(device_list) <= 32:
                        errors[ConfName.DEVICE_LIST] = "invalid_inverter_count"
                    else:
                        user_input[ConfName.DEVICE_LIST] = device_list

                        new_unique_id = (
                            f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                        )
                        await self.async_set_unique_id(new_unique_id)

                        self._abort_if_unique_id_configured()

                        del user_input[BYPASS_DEVICE_CHECK]
                        self._pending_entry = {
                            "title": user_input[CONF_NAME],
                            "data": user_input,
                        }

                        return await self.async_step_features_info()
            else:
                scanner = SolarEdgeDeviceScanner(
                    host=user_input[CONF_HOST],
                    port=user_input[CONF_PORT],
                    scan_retries=3,
                    scan_timeout=0.5,
                )

                try:
                    device_list = device_list_from_string(
                        user_input[ConfName.DEVICE_LIST]
                    )

                    await scanner.connect()

                    scan_return = await scanner.check_list(device_list)

                except ScannerConnectionError as e:
                    _LOGGER.debug("Device ID check failed: %s", e)
                    errors[CONF_HOST] = "cannot_connect"
                    placeholders = {
                        "host": user_input[CONF_HOST],
                        "port": str(user_input[CONF_PORT]),
                    }

                except HomeAssistantError as e:
                    errors[ConfName.DEVICE_LIST] = f"{e}"

                else:
                    if scan_return["other_devices"]:
                        errors[ConfName.DEVICE_LIST] = "other_devices"
                        placeholders = {
                            "device_ids": ", ".join(
                                map(str, scan_return["other_devices"])
                            )
                        }
                    elif scan_return["no_response"]:
                        errors[ConfName.DEVICE_LIST] = "no_response"
                        placeholders = {
                            "device_ids": ", ".join(
                                map(str, scan_return["no_response"])
                            )
                        }
                    elif not 1 <= len(scan_return["inverters"]) <= 32:
                        errors[ConfName.DEVICE_LIST] = "invalid_inverter_count"
                    else:
                        user_input[ConfName.DEVICE_LIST] = scan_return["inverters"]

                        new_unique_id = (
                            f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                        )
                        await self.async_set_unique_id(new_unique_id)

                        self._abort_if_unique_id_configured()

                        del user_input[BYPASS_DEVICE_CHECK]
                        self._pending_entry = {
                            "title": user_input[CONF_NAME],
                            "data": user_input,
                        }

                        return await self.async_step_features_info()

                finally:
                    await scanner.disconnect()
                    await asyncio.sleep(1.0)

        else:
            user_input = {
                CONF_NAME: DEFAULT_NAME,
                CONF_HOST: "",
                CONF_PORT: ConfDefaultInt.PORT,
                ConfName.DEVICE_LIST: ConfDefaultStr.DEVICE_LIST,
                BYPASS_DEVICE_CHECK: False,
            }

        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_NAME, default=user_input[CONF_NAME]
                    ): TextSelector(),
                    vol.Required(
                        CONF_HOST, default=user_input[CONF_HOST]
                    ): TextSelector(),
                    vol.Required(
                        CONF_PORT, default=user_input[CONF_PORT]
                    ): INTEGER_SELECTOR,
                    vol.Required(
                        f"{ConfName.DEVICE_LIST}",
                        default=user_input[ConfName.DEVICE_LIST],
                    ): TextSelector(),
                    vol.Optional(
                        BYPASS_DEVICE_CHECK,
                        default=user_input.get(BYPASS_DEVICE_CHECK, False),
                    ): BooleanSelector(),
                },
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_features_info(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Inform the user that batteries and controls are opt-in after setup."""
        if user_input is not None:
            entry = self._pending_entry
            self._pending_entry = None

            return self.async_create_entry(title=entry["title"], data=entry["data"])

        return self.async_show_form(
            step_id="features_info",
            data_schema=vol.Schema({}),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the reconfigure flow step."""
        errors = {}
        config_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )

        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].lower()
            user_input[ConfName.DEVICE_LIST] = re.sub(
                r"\s+", "", user_input[ConfName.DEVICE_LIST], flags=re.UNICODE
            )

            try:
                inverter_count = len(
                    device_list_from_string(user_input[ConfName.DEVICE_LIST])
                )
            except HomeAssistantError as e:
                errors[ConfName.DEVICE_LIST] = f"{e}"

            else:
                if not host_valid(user_input[CONF_HOST]):
                    errors[CONF_HOST] = "invalid_host"
                elif not 1 <= user_input[CONF_PORT] <= 65535:
                    errors[CONF_PORT] = "invalid_tcp_port"
                elif not 1 <= inverter_count <= 32:
                    errors[ConfName.DEVICE_LIST] = "invalid_inverter_count"
                else:
                    user_input[ConfName.DEVICE_LIST] = device_list_from_string(
                        user_input[ConfName.DEVICE_LIST]
                    )

                    # unique_id may not be host:port forever. Only update
                    # if it still looks like the host:port format.
                    # Otherwise leave alone. A host/port change here is
                    # a reconnect, not evidence the device itself changed.
                    old_unique_id = (
                        f"{config_entry.data.get(CONF_HOST)}:"
                        f"{config_entry.data.get(CONF_PORT)}"
                    )

                    if config_entry.unique_id == old_unique_id:
                        new_unique_id = (
                            f"{user_input[CONF_HOST]}:{user_input[CONF_PORT]}"
                        )

                        if new_unique_id != config_entry.unique_id:
                            self._async_abort_entries_match(
                                {
                                    "host": user_input[CONF_HOST],
                                    "port": user_input[CONF_PORT],
                                }
                            )
                    else:
                        new_unique_id = config_entry.unique_id

                    return self.async_update_reload_and_abort(
                        config_entry,
                        unique_id=new_unique_id,
                        data={**config_entry.data, **user_input},
                        reason="reconfigure_successful",
                    )
        else:
            reconfig_device_list = ",".join(
                str(device)
                for device in config_entry.data.get(
                    ConfName.DEVICE_LIST, ConfDefaultStr.DEVICE_LIST
                )
            )

            user_input = {
                CONF_HOST: config_entry.data.get(CONF_HOST),
                CONF_PORT: config_entry.data.get(CONF_PORT, ConfDefaultInt.PORT),
                ConfName.DEVICE_LIST: reconfig_device_list,
            }

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=generate_config_schema("reconfigure", user_input),
            errors=errors,
        )


class SolaredgeModbusMultiOptionsFlowHandler(OptionsFlowWithReload):
    """Handle an options flow for SolarEdge Modbus Multi."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial options flow step."""
        errors = {}

        if user_input is not None:
            if (
                user_input[CONF_SCAN_INTERVAL] < 1
                or user_input[CONF_SCAN_INTERVAL] > 86400
            ):
                errors[CONF_SCAN_INTERVAL] = "invalid_scan_interval"
            elif (
                user_input[ConfName.REQUEST_TIMEOUT] < 1
                or user_input[ConfName.REQUEST_TIMEOUT] > 60
            ):
                errors[ConfName.REQUEST_TIMEOUT] = "invalid_request_timeout"
            elif (
                user_input[ConfName.SLEEP_AFTER_WRITE] < 0
                or user_input[ConfName.SLEEP_AFTER_WRITE] > 60
            ):
                errors[ConfName.SLEEP_AFTER_WRITE] = "invalid_sleep_interval"
            elif user_input[ConfName.DETECT_BATTERIES] is True:
                self.init_info = user_input
                return await self.async_step_battery_options()
            elif user_input[ConfName.ADV_PWR_CONTROL] is True:
                self.init_info = user_input
                return await self.async_step_adv_pwr_ctl()

            else:
                return self.async_create_entry(title="", data=user_input)

        else:
            user_input = {
                CONF_SCAN_INTERVAL: self.config_entry.options.get(
                    CONF_SCAN_INTERVAL, ConfDefaultInt.SCAN_INTERVAL
                ),
                ConfName.CLOSE_AFTER_POLLING: self.config_entry.options.get(
                    ConfName.CLOSE_AFTER_POLLING,
                    bool(ConfDefaultFlag.CLOSE_AFTER_POLLING),
                ),
                ConfName.DETECT_METERS: self.config_entry.options.get(
                    ConfName.DETECT_METERS, bool(ConfDefaultFlag.DETECT_METERS)
                ),
                ConfName.DETECT_BATTERIES: self.config_entry.options.get(
                    ConfName.DETECT_BATTERIES, bool(ConfDefaultFlag.DETECT_BATTERIES)
                ),
                ConfName.DETECT_EXTRAS: self.config_entry.options.get(
                    ConfName.DETECT_EXTRAS, bool(ConfDefaultFlag.DETECT_EXTRAS)
                ),
                ConfName.VIRTUAL_SYSTEM: self.config_entry.options.get(
                    ConfName.VIRTUAL_SYSTEM,
                    default_virtual_system(
                        self.config_entry.data.get(
                            ConfName.DEVICE_LIST, [ConfDefaultStr.DEVICE_LIST]
                        )
                    ),
                ),
                ConfName.ADV_PWR_CONTROL: self.config_entry.options.get(
                    ConfName.ADV_PWR_CONTROL, bool(ConfDefaultFlag.ADV_PWR_CONTROL)
                ),
                ConfName.REQUEST_TIMEOUT: self.config_entry.options.get(
                    ConfName.REQUEST_TIMEOUT, ConfDefaultInt.REQUEST_TIMEOUT
                ),
                ConfName.SLEEP_AFTER_WRITE: self.config_entry.options.get(
                    ConfName.SLEEP_AFTER_WRITE, ConfDefaultInt.SLEEP_AFTER_WRITE
                ),
            }

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=user_input[CONF_SCAN_INTERVAL],
                    ): INTEGER_SELECTOR,
                    vol.Optional(
                        f"{ConfName.CLOSE_AFTER_POLLING}",
                        default=user_input[ConfName.CLOSE_AFTER_POLLING],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.DETECT_METERS}",
                        default=user_input[ConfName.DETECT_METERS],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.DETECT_BATTERIES}",
                        default=user_input[ConfName.DETECT_BATTERIES],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.DETECT_EXTRAS}",
                        default=user_input[ConfName.DETECT_EXTRAS],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.VIRTUAL_SYSTEM}",
                        default=user_input[ConfName.VIRTUAL_SYSTEM],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.ADV_PWR_CONTROL}",
                        default=user_input[ConfName.ADV_PWR_CONTROL],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.REQUEST_TIMEOUT}",
                        default=user_input[ConfName.REQUEST_TIMEOUT],
                    ): INTEGER_SELECTOR,
                    vol.Optional(
                        f"{ConfName.SLEEP_AFTER_WRITE}",
                        default=user_input[ConfName.SLEEP_AFTER_WRITE],
                    ): INTEGER_SELECTOR,
                },
            ),
            errors=errors,
        )

    async def async_step_battery_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Battery Options."""
        errors = {}

        if user_input is not None:
            if (
                user_input[ConfName.BATTERY_RATING_ADJUST] < 0
                or user_input[ConfName.BATTERY_RATING_ADJUST] > 100
            ):
                errors[ConfName.BATTERY_RATING_ADJUST] = "invalid_percent"
            else:
                if self.init_info[ConfName.ADV_PWR_CONTROL] is True:
                    self.init_info = {**self.init_info, **user_input}
                    return await self.async_step_adv_pwr_ctl()

                return self.async_create_entry(
                    title="", data={**self.init_info, **user_input}
                )

        else:
            user_input = {
                ConfName.ALLOW_BATTERY_ENERGY_RESET: self.config_entry.options.get(
                    ConfName.ALLOW_BATTERY_ENERGY_RESET,
                    bool(ConfDefaultFlag.ALLOW_BATTERY_ENERGY_RESET),
                ),
                ConfName.BATTERY_ENERGY_RESET_CYCLES: self.config_entry.options.get(
                    ConfName.BATTERY_ENERGY_RESET_CYCLES,
                    ConfDefaultInt.BATTERY_ENERGY_RESET_CYCLES,
                ),
                ConfName.BATTERY_RATING_ADJUST: self.config_entry.options.get(
                    ConfName.BATTERY_RATING_ADJUST,
                    ConfDefaultInt.BATTERY_RATING_ADJUST,
                ),
            }

        return self.async_show_form(
            step_id="battery_options",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        f"{ConfName.ALLOW_BATTERY_ENERGY_RESET}",
                        default=user_input[ConfName.ALLOW_BATTERY_ENERGY_RESET],
                    ): BooleanSelector(),
                    vol.Optional(
                        f"{ConfName.BATTERY_ENERGY_RESET_CYCLES}",
                        default=user_input[ConfName.BATTERY_ENERGY_RESET_CYCLES],
                    ): vol.All(
                        NumberSelector(
                            NumberSelectorConfig(min=0, mode=NumberSelectorMode.BOX)
                        ),
                        vol.Coerce(int),
                    ),
                    vol.Optional(
                        f"{ConfName.BATTERY_RATING_ADJUST}",
                        default=user_input[ConfName.BATTERY_RATING_ADJUST],
                    ): INTEGER_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_adv_pwr_ctl(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Power Control Options."""
        errors = {}

        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.init_info, **user_input}
            )

        user_input = {
            ConfName.ADV_STORAGE_CONTROL: self.config_entry.options.get(
                ConfName.ADV_STORAGE_CONTROL,
                bool(ConfDefaultFlag.ADV_STORAGE_CONTROL),
            ),
            ConfName.ADV_SITE_LIMIT_CONTROL: self.config_entry.options.get(
                ConfName.ADV_SITE_LIMIT_CONTROL,
                bool(ConfDefaultFlag.ADV_SITE_LIMIT_CONTROL),
            ),
        }

        return self.async_show_form(
            step_id="adv_pwr_ctl",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        f"{ConfName.ADV_STORAGE_CONTROL}",
                        default=user_input[ConfName.ADV_STORAGE_CONTROL],
                    ): BooleanSelector(),
                    vol.Required(
                        f"{ConfName.ADV_SITE_LIMIT_CONTROL}",
                        default=user_input[ConfName.ADV_SITE_LIMIT_CONTROL],
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )
