"""Diagnostics support for SolarEdge Modbus Multi Device."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .components import component_to_dict
from .const import DATA_YAML
from .coordinator import SolarEdgeConfigEntry
from .helpers import float_to_hex

REDACT_CONFIG = {"unique_id", "host"}
REDACT_INVERTER = {"identifiers", "C_SerialNumber", "serial_number"}
REDACT_METER = {"identifiers", "C_SerialNumber", "serial_number", "via_device"}
REDACT_BATTERY = {
    "identifiers",
    "B_SerialNumber",
    "serial_number",
    "via_device",
}
REDACT_EVSE = {"identifiers", "C_SerialNumber", "serial_number"}
REDACT_SYSTEM = {"identifiers"}


def format_values(format_input) -> Any:
    """Format values."""
    if isinstance(format_input, dict):
        formatted_dict = {}
        for name, value in iter(format_input.items()):
            if isinstance(value, dict):
                display_value = format_values(value)
            elif isinstance(value, float):
                display_value = float_to_hex(value)
            else:
                display_value = hex(value) if isinstance(value, int) else value

            formatted_dict[name] = display_value

        return formatted_dict

    return format_input


def _sunspec_scan(inverter) -> list[dict[str, Any]] | None:
    """The inverter's SunSpec model scan."""
    if inverter.sunspec_models is None:
        return None
    return [
        {"model_id": model.model_id, "address": model.address, "length": model.length}
        for model in inverter.sunspec_models.chain
    ]


def _inverter_model(inverter) -> dict[str, Any]:
    """Build the inverter's model dict fresh from its live components."""
    model: dict[str, Any] = component_to_dict(inverter.inverter_data)
    model.update(component_to_dict(inverter.mmppt_data))
    for unit_index, mmppt_unit_data in enumerate(inverter.mmppt_data.units):
        model[f"mmppt_{unit_index}"] = component_to_dict(mmppt_unit_data)
    model.update(component_to_dict(inverter.global_power_control_data))
    model.update(component_to_dict(inverter.advanced_power_control_data))
    model.update(component_to_dict(inverter.enhanced_power_control_data))
    model.update(component_to_dict(inverter.site_limit_control_data))
    return model


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: SolarEdgeConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = config_entry.runtime_data.hub
    dependency_versions = config_entry.runtime_data.dependency_versions

    data: dict[str, Any] = {
        "tmodbus_version": dependency_versions["tmodbus"],
        "modbus_connection_version": dependency_versions["modbus-connection"],
        "config_entry": async_redact_data(config_entry.as_dict(), REDACT_CONFIG),
        "yaml": async_redact_data(hass.data[DATA_YAML], REDACT_CONFIG),
    }

    for inverter in hub.inverters:
        inverter: dict[str, Any] = {
            f"inverter_unit_id_{inverter.inverter_unit_id}": {
                "device_info": inverter.device_info,
                "global_power_control": inverter.global_power_control,
                "advanced_power_control": inverter.advanced_power_control,
                "enhanced_power_control": inverter.enhanced_power_control,
                "site_limit_control": inverter.site_limit_control,
                "common": component_to_dict(inverter.inverter_common),
                "model": format_values(_inverter_model(inverter)),
                "mmppt": format_values(component_to_dict(inverter.mmppt_common)),
                "storage_control": format_values(
                    component_to_dict(inverter.storage_control_data)
                ),
                "sunspec_models": _sunspec_scan(inverter),
                "use_status_vendor4": inverter.use_status_vendor4,
                "use_mmppt_units": inverter.use_mmppt_units,
                "has_battery": inverter.has_battery,
                "has_storage_control": inverter.has_storage_control,
                "has_global_power_control": inverter.has_global_power_control,
                "has_advanced_power_control": inverter.has_advanced_power_control,
                "has_enhanced_power_control": inverter.has_enhanced_power_control,
                "has_site_limit_control": inverter.has_site_limit_control,
            }
        }

        data.update(async_redact_data(inverter, REDACT_INVERTER))

    for meter in hub.meters:
        meter: dict[str, Any] = {
            f"meter_id_I{meter.inverter_unit_id}_M{meter.meter_id}": {
                "device_info": meter.device_info,
                "inverter_unit_id": meter.inverter_unit_id,
                "common": component_to_dict(meter.meter_info),
                "model": format_values(component_to_dict(meter.meter_data)),
            }
        }
        data.update(async_redact_data(meter, REDACT_METER))

    for battery in hub.batteries:
        battery: dict[str, Any] = {
            f"battery_id_I{battery.inverter_unit_id}_B{battery.battery_id}": {
                "device_info": battery.device_info,
                "inverter_unit_id": battery.inverter_unit_id,
                "common": component_to_dict(battery.battery_info),
                "model": format_values(component_to_dict(battery.battery_data)),
            }
        }
        data.update(async_redact_data(battery, REDACT_BATTERY))

    for inverter in hub.inverters:
        for der_id, der in enumerate(inverter.der_storage, 1):
            der_storage: dict[str, Any] = {
                f"der_storage_id_I{inverter.inverter_unit_id}_storage_{der_id}": {
                    "inverter_unit_id": inverter.inverter_unit_id,
                    "model": format_values(component_to_dict(der)),
                }
            }
            data.update(der_storage)

    for evse in hub.evses:
        evse: dict[str, Any] = {
            f"evse_unit_id_{evse.evse_unit_id}": {
                "device_info": evse.device_info,
                "model": format_values(component_to_dict(evse.evse_common)),
                "sunspec_models": _sunspec_scan(evse),
            }
        }
        data.update(async_redact_data(evse, REDACT_EVSE))

    if hub.option_virtual_system:
        system = hub.system
        power_values = system.power_values
        virtual_system: dict[str, Any] = {
            "virtual_system": {
                "device_info": system.device_info,
                "has_storage": system.has_storage,
                "skipped_inverter_ids": hub.skipped_inverter_ids,
                "export_import_meters": [
                    f"I{meter.inverter_unit_id}_M{meter.meter_id}"
                    for meter in system.export_import_meters
                ],
                # Not keyed by uid_base because it contains the serial number.
                # None is a scope that has not been set yet.
                "production_meter_scopes": {
                    f"I{meter.inverter_unit_id}_M{meter.meter_id}": (
                        system.production_meter_scopes.get(meter.uid_base)
                    )
                    for meter in system.production_meters
                },
                "solar_ac_source": system.solar_ac_source,
                "solar_ac_power": system.solar_ac_power,
                "power_values": {key: power_values[key] for key in system.power_keys},
            }
        }
        data.update(async_redact_data(virtual_system, REDACT_SYSTEM))

    return data
