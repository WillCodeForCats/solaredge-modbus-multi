"""The SolarEdge Modbus Multi number module."""

from __future__ import annotations

import logging
import math

from homeassistant.components.number import NumberEntity
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfReactivePower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BatteryLimit, SunSpecNotImpl
from .coordinator import SolarEdgeConfigEntry
from .entity import SolarEdgeEntity
from .helpers import float_to_hex

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SolarEdgeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Setup entry."""
    hub = config_entry.runtime_data.hub
    coordinator = config_entry.runtime_data.coordinator

    entities = []

    for inverter in hub.inverters:
        """Dynamic Power Control and Power Control Block"""
        if hub.option_detect_extras:
            entities.append(
                SolarEdgeActivePowerLimitSet(inverter, config_entry, coordinator)
            )
            entities.append(SolarEdgeCosPhiSet(inverter, config_entry, coordinator))
            entities.append(SolarEdgePowerReduce(inverter, config_entry, coordinator))
            entities.append(SolarEdgeCurrentLimit(inverter, config_entry, coordinator))

        """ Power Control Options: Storage Control """
        if hub.option_storage_control:
            entities.append(StorageACChargeLimit(inverter, config_entry, coordinator))
            entities.append(StorageBackupReserve(inverter, config_entry, coordinator))
            entities.append(StorageCommandTimeout(inverter, config_entry, coordinator))
            entities.append(StorageChargeLimit(inverter, config_entry, coordinator))
            entities.append(StorageDischargeLimit(inverter, config_entry, coordinator))

        """ Power Control Options: Site Limit Control """
        if hub.option_site_limit_control:
            entities.append(SolarEdgeSiteLimit(inverter, config_entry, coordinator))
            entities.append(
                SolarEdgeExternalProductionMax(inverter, config_entry, coordinator)
            )

    if entities:
        async_add_entities(entities)


class SolarEdgeNumberBase(SolarEdgeEntity, NumberEntity):
    """Representation of a solar edge number base."""

    _attr_entity_category = EntityCategory.CONFIG


class StorageACChargeLimit(SolarEdgeNumberBase):
    """Representation of a storage ac charge limit."""

    _attr_icon = "mdi:lightning-bolt"
    _attr_name = "AC Charge Limit"
    _attr_native_min_value = 0

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_storage_ac_charge_limit"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        ac_charge_limit = self._platform.storage_control_data.ac_charge_limit
        return (
            super().available
            and self._platform.has_storage_control
            and ac_charge_limit is not None
            and float_to_hex(ac_charge_limit) != hex(SunSpecNotImpl.FLOAT32)
            and ac_charge_limit >= 0
            # Available for AC charge policies 2 & 3
            and self._platform.storage_control_data.ac_charge_policy in [2, 3]
        )

    @property
    def native_unit_of_measurement(self) -> str | None:
        # kWh in AC policy "Fixed Energy Limit", % in AC policy "Percent of Production"
        """Return the native unit of measurement."""
        if self._platform.storage_control_data.ac_charge_policy == 2:
            return UnitOfEnergy.KILO_WATT_HOUR
        if self._platform.storage_control_data.ac_charge_policy == 3:
            return PERCENTAGE
        return None

    @property
    def native_max_value(self) -> int:
        # 100MWh in AC policy "Fixed Energy Limit"
        """Return the native max value."""
        if self._platform.storage_control_data.ac_charge_policy == 2:
            return 100000000
        if self._platform.storage_control_data.ac_charge_policy == 3:
            return 100
        return 0

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.storage_control_data.ac_charge_limit)

    async def async_set_native_value(self, value: float) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.storage_control_data, "ac_charge_limit", float(value)
        )
        self.coordinator.async_update_listeners()


class StorageBackupReserve(SolarEdgeNumberBase):
    """Representation of a storage backup reserve."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_icon = "mdi:battery-positive"
    _attr_name = "Backup Reserve"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_storage_backup_reserve"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        backup_reserve = self._platform.storage_control_data.backup_reserve
        return (
            super().available
            and self._platform.has_storage_control
            and backup_reserve is not None
            and float_to_hex(backup_reserve) != hex(SunSpecNotImpl.FLOAT32)
            and 0 <= backup_reserve <= 100
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.storage_control_data.backup_reserve)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.storage_control_data, "backup_reserve", int(value)
        )
        self.coordinator.async_update_listeners()


class StorageCommandTimeout(SolarEdgeNumberBase):
    """Representation of a storage command timeout."""

    _attr_native_min_value = 0
    _attr_native_max_value = 86400  # 24h
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_icon = "mdi:clock-end"
    _attr_name = "Storage Command Timeout"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_storage_command_timeout"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        command_timeout = self._platform.storage_control_data.command_timeout
        return (
            super().available
            and self._platform.has_storage_control
            and command_timeout is not None
            and command_timeout != SunSpecNotImpl.UINT32
            and command_timeout <= 86400
            # Available only in remote control mode
            and self._platform.storage_control_data.control_mode == 4
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.storage_control_data.command_timeout)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.storage_control_data,
            "command_timeout",
            int(value),
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class StorageChargeLimit(SolarEdgeNumberBase):
    """Representation of a storage charge limit."""

    _attr_native_min_value = 0
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt"
    _attr_name = "Storage Charge Limit"
    _attr_native_max_value = BatteryLimit.ChargeMax

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_storage_charge_limit"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        charge_limit = self._platform.storage_control_data.charge_limit
        return (
            super().available
            and self._platform.has_storage_control
            and charge_limit is not None
            and float_to_hex(charge_limit) != hex(SunSpecNotImpl.FLOAT32)
            and charge_limit >= 0
            # Available only in remote control mode
            and self._platform.storage_control_data.control_mode == 4
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.storage_control_data.charge_limit)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.storage_control_data,
            "charge_limit",
            int(value),
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class StorageDischargeLimit(SolarEdgeNumberBase):
    """Representation of a storage discharge limit."""

    _attr_native_min_value = 0
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt"
    _attr_name = "Storage Discharge Limit"
    _attr_native_max_value = BatteryLimit.DischargeMax

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_storage_discharge_limit"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        discharge_limit = self._platform.storage_control_data.discharge_limit
        return (
            super().available
            and self._platform.has_storage_control
            and discharge_limit is not None
            and float_to_hex(discharge_limit) != hex(SunSpecNotImpl.FLOAT32)
            and discharge_limit >= 0
            # Available only in remote control mode
            and self._platform.storage_control_data.control_mode == 4
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.storage_control_data.discharge_limit)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.storage_control_data,
            "discharge_limit",
            int(value),
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class SolarEdgeSiteLimit(SolarEdgeNumberBase):
    """Representation of a solar edge site limit."""

    _attr_native_min_value = 0
    _attr_native_max_value = 1000000
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt"
    _attr_name = "Site Limit"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_site_limit"

    @property
    def available(self) -> bool:
        """Return the available."""
        e_site_limit = self._platform.site_limit_control_data.E_Site_Limit
        e_lim_ctl_mode = self._platform.site_limit_control_data.E_Lim_Ctl_Mode
        return (
            super().available
            and self._platform.has_site_limit_control
            and e_site_limit is not None
            and float_to_hex(e_site_limit) != hex(SunSpecNotImpl.FLOAT32)
            and e_lim_ctl_mode is not None
            and (
                (e_lim_ctl_mode >> 0) & 1
                or (e_lim_ctl_mode >> 1) & 1
                or (e_lim_ctl_mode >> 2) & 1
            )
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        if self._platform.site_limit_control_data.E_Site_Limit < 0:
            return 0

        return int(self._platform.site_limit_control_data.E_Site_Limit)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.site_limit_control_data, "E_Site_Limit", int(value)
        )
        self.coordinator.async_update_listeners()


class SolarEdgeExternalProductionMax(SolarEdgeNumberBase):
    """Representation of a solar edge external production max."""

    _attr_native_min_value = 0
    _attr_native_max_value = 1000000
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt"
    _attr_name = "External Production Max"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_external_production_max"

    @property
    def available(self) -> bool:
        """Return the available."""
        ext_prod_max = self._platform.site_limit_control_data.Ext_Prod_Max
        e_lim_ctl_mode = self._platform.site_limit_control_data.E_Lim_Ctl_Mode
        return (
            super().available
            and self._platform.has_site_limit_control
            and ext_prod_max is not None
            and float_to_hex(ext_prod_max) != hex(SunSpecNotImpl.FLOAT32)
            and ext_prod_max >= 0
            and e_lim_ctl_mode is not None
            and (e_lim_ctl_mode >> 10) & 1
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return int(self._platform.site_limit_control_data.Ext_Prod_Max)

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.site_limit_control_data, "Ext_Prod_Max", int(value)
        )
        self.coordinator.async_update_listeners()


class SolarEdgeActivePowerLimitSet(SolarEdgeNumberBase):
    """Global Dynamic Power Control: Set Inverter Active Power Limit."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_mode = "slider"
    _attr_icon = "mdi:percent"
    _attr_name = "Active Power Limit"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_active_power_limit_set"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_global_power_control is True

    @property
    def available(self) -> bool:
        """Return the available."""
        i_power_limit = self._platform.global_power_control_data.I_Power_Limit
        return (
            super().available
            and self._platform.has_global_power_control
            and i_power_limit is not None
            and i_power_limit != SunSpecNotImpl.UINT16
            and 0 <= i_power_limit <= 100
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return self._platform.global_power_control_data.I_Power_Limit

    async def async_set_native_value(self, value: int) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.global_power_control_data,
            "I_Power_Limit",
            int(value),
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class SolarEdgeCosPhiSet(SolarEdgeNumberBase):
    """Global Dynamic Power Control: Set Inverter CosPhi."""

    _attr_native_min_value = -1.0
    _attr_native_max_value = 1.0
    _attr_native_step = 0.1
    _attr_mode = "slider"
    _attr_icon = "mdi:angle-acute"
    _attr_name = "CosPhi"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_cosphi_set"

    @property
    def available(self) -> bool:
        """Return the available."""
        i_cosphi = self._platform.global_power_control_data.I_CosPhi
        return (
            super().available
            and self._platform.has_global_power_control
            and i_cosphi is not None
            and float_to_hex(i_cosphi) != hex(SunSpecNotImpl.FLOAT32)
            and -1.0 <= i_cosphi <= 1.0
        )

    @property
    def native_value(self) -> float:
        """Return the native value."""
        return round(self._platform.global_power_control_data.I_CosPhi, 1)

    async def async_set_native_value(self, value: float) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.global_power_control_data,
            "I_CosPhi",
            float(value),
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class SolarEdgeEnhancedPowerControlNumber(SolarEdgeNumberBase):
    """Enhanced Dynamic Power Control: float32 setting."""

    _field: str
    _count_write = True
    _precision = 0

    @property
    def available(self) -> bool:
        """Return the available."""
        value = getattr(self._platform.enhanced_power_control_data, self._field)
        return (
            super().available
            and self._platform.has_enhanced_power_control is True
            and value is not None
            and float_to_hex(value) != hex(SunSpecNotImpl.FLOAT32)
            and self.native_min_value <= value <= self.native_max_value
        )

    @property
    def native_value(self) -> float:
        """Return the native value."""
        value = getattr(self._platform.enhanced_power_control_data, self._field)
        if self._precision == 0:
            return round(value)
        return round(value, self._precision)

    async def async_set_native_value(self, value: float) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.enhanced_power_control_data,
            self._field,
            float(value),
            count_write=self._count_write,
        )
        self.coordinator.async_update_listeners()


class SolarEdgePowerReduce(SolarEdgeNumberBase):
    """Limits the inverter's maximum output power from 0-100%."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_mode = "slider"
    _attr_icon = "mdi:percent"
    _attr_name = "Power Reduce"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_power_reduce"

    @property
    def available(self) -> bool:
        """Return the available."""
        power_reduce = self._platform.advanced_power_control_data.PowerReduce
        return (
            super().available
            and self._platform.has_advanced_power_control
            and power_reduce is not None
            and float_to_hex(power_reduce) != hex(SunSpecNotImpl.FLOAT32)
            and 0 <= power_reduce <= 100
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return round(self._platform.advanced_power_control_data.PowerReduce, 0)

    async def async_set_native_value(self, value: float) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.advanced_power_control_data, "PowerReduce", float(value)
        )
        self.coordinator.async_update_listeners()


class SolarEdgeCurrentLimit(SolarEdgeNumberBase):
    """Limits the inverter's maximum output current."""

    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_native_min_value = 0
    _attr_native_max_value = 256
    _attr_icon = "mdi:current-ac"
    _attr_name = "Current Limit"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_max_current"

    @property
    def available(self) -> bool:
        """Return the available."""
        max_current = self._platform.advanced_power_control_data.MaxCurrent
        return (
            super().available
            and self._platform.has_advanced_power_control
            and max_current is not None
            and float_to_hex(max_current) != hex(SunSpecNotImpl.FLOAT32)
            and 0 <= max_current <= 256
        )

    @property
    def native_value(self) -> int:
        """Return the native value."""
        return round(self._platform.advanced_power_control_data.MaxCurrent, 0)

    async def async_set_native_value(self, value: float) -> None:
        """Set native value."""
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        await self._platform.write(
            self._platform.advanced_power_control_data, "MaxCurrent", float(value)
        )
        self.coordinator.async_update_listeners()
