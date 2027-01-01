"""The SolarEdge Modbus Multi select module."""

from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    ACTIVE_REACTIVE_PREFERENCE,
    COSPHI_Q_PREFERENCE,
    LIMIT_CONTROL,
    LIMIT_CONTROL_MODE,
    REACTIVE_POWER_CONFIG,
    STORAGE_AC_CHARGE_POLICY,
    STORAGE_CONTROL_MODE,
    STORAGE_MODE,
    SunSpecNotImpl,
)
from .coordinator import SolarEdgeConfigEntry
from .demand_select import async_demand_select_entities
from .entity import SolarEdgeEnhancedPowerControlEntity, SolarEdgeEntity
from .virtual_select import async_virtual_system_select_entities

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
        """Power Control Options: Storage Control"""
        if hub.option_storage_control:
            entities.append(StorageControlMode(inverter, config_entry, coordinator))
            entities.append(StorageACChargePolicy(inverter, config_entry, coordinator))
            entities.append(StorageDefaultMode(inverter, config_entry, coordinator))
            entities.append(StorageCommandMode(inverter, config_entry, coordinator))

        """ Power Control Options: Site Limit Control """
        if hub.option_site_limit_control:
            entities.append(
                SolaredgeLimitControlMode(inverter, config_entry, coordinator)
            )
            entities.append(SolaredgeLimitControl(inverter, config_entry, coordinator))

        """ Power Control Block """
        if hub.option_detect_extras:
            entities.append(
                SolarEdgeReactivePowerMode(inverter, config_entry, coordinator)
            )
            entities.append(
                SolarEdgeActiveReactivePreference(inverter, config_entry, coordinator)
            )
            entities.append(
                SolarEdgeCosPhiQPreference(inverter, config_entry, coordinator)
            )

    if hub.option_virtual_system:
        entities.extend(
            async_virtual_system_select_entities(hass, hub, config_entry, coordinator)
        )

    entities.extend(async_demand_select_entities(hass, hub, config_entry, coordinator))

    if entities:
        async_add_entities(entities)


def get_key(d, search):
    """Return the key."""
    for k, v in d.items():
        if v == search:
            return k
    return None


class SolarEdgeSelectBase(SolarEdgeEntity, SelectEntity):
    """Representation of a solar edge select base."""

    _attr_entity_category = EntityCategory.CONFIG


class StorageControlMode(SolarEdgeSelectBase):
    """Representation of a storage control mode."""

    _attr_name = "Storage Control Mode"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the storage control mode."""
        super().__init__(platform, config_entry, coordinator)
        self._options = STORAGE_CONTROL_MODE
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_storage_control_mode"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        control_mode = self._platform.storage_control_data.control_mode
        return (
            super().available
            and self._platform.has_storage_control
            and control_mode != SunSpecNotImpl.UINT16
            and control_mode in self._options
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[self._platform.storage_control_data.control_mode]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.storage_control_data, "control_mode", new_mode
        )
        self.coordinator.async_update_listeners()


class StorageACChargePolicy(SolarEdgeSelectBase):
    """Representation of a storage ac charge policy."""

    _attr_name = "AC Charge Policy"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the storage ac charge policy."""
        super().__init__(platform, config_entry, coordinator)
        self._options = STORAGE_AC_CHARGE_POLICY
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_ac_charge_policy"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        ac_charge_policy = self._platform.storage_control_data.ac_charge_policy
        return (
            super().available
            and self._platform.has_storage_control
            and ac_charge_policy != SunSpecNotImpl.UINT16
            and ac_charge_policy in self._options
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[self._platform.storage_control_data.ac_charge_policy]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.storage_control_data, "ac_charge_policy", new_mode
        )
        self.coordinator.async_update_listeners()


class StorageDefaultMode(SolarEdgeSelectBase):
    """Representation of a storage default mode."""

    _attr_name = "Storage Default Mode"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the storage default mode."""
        super().__init__(platform, config_entry, coordinator)
        self._options = STORAGE_MODE
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_storage_default_mode"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        default_mode = self._platform.storage_control_data.default_mode
        return (
            super().available
            and self._platform.has_storage_control
            and default_mode != SunSpecNotImpl.UINT16
            and default_mode in self._options
            # Available only in remote control mode
            and self._platform.storage_control_data.control_mode == 4
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[self._platform.storage_control_data.default_mode]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.storage_control_data, "default_mode", new_mode
        )
        self.coordinator.async_update_listeners()


class StorageCommandMode(SolarEdgeSelectBase):
    """Representation of a storage command mode."""

    _attr_name = "Storage Command Mode"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the storage command mode."""
        super().__init__(platform, config_entry, coordinator)
        self._options = STORAGE_MODE
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_storage_command_mode"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity registry enabled default."""
        return self._platform.has_battery is True

    @property
    def available(self) -> bool:
        """Return the available."""
        command_mode = self._platform.storage_control_data.command_mode
        return (
            super().available
            and self._platform.has_storage_control
            and command_mode != SunSpecNotImpl.UINT16
            and command_mode in self._options
            # Available only in remote control mode
            and self._platform.storage_control_data.control_mode == 4
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[self._platform.storage_control_data.command_mode]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.storage_control_data,
            "command_mode",
            new_mode,
            count_write=False,
        )
        self.coordinator.async_update_listeners()


class SolaredgeLimitControlMode(SolarEdgeSelectBase):
    """Representation of a solaredge limit control mode."""

    _attr_name = "Limit Control Mode"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the solaredge limit control mode."""
        super().__init__(platform, config_entry, coordinator)
        self._options = LIMIT_CONTROL_MODE
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_limit_control_mode"

    @property
    def available(self) -> bool:
        """Return the available."""
        value = self._platform.site_limit_control_data.E_Lim_Ctl_Mode
        return (
            super().available
            and self._platform.has_site_limit_control
            and value is not None
            and value != SunSpecNotImpl.UINT16
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        value = self._platform.site_limit_control_data.E_Lim_Ctl_Mode

        if (value >> 0) & 1:
            return self._options[0]

        if (value >> 1) & 1:
            return self._options[1]

        if (value >> 2) & 1:
            return self._options[2]

        return self._options[None]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        new_mode = get_key(self._options, option)
        set_mask = 0 if new_mode is None else 1 << int(new_mode)

        set_bits = await self._platform.write_lim_ctl_mode_bits(0b111, set_mask)
        _LOGGER.debug("set %s bits %s", self.unique_id, format(set_bits, "016b"))
        self.coordinator.async_update_listeners()


class SolaredgeLimitControl(SolarEdgeSelectBase):
    """Representation of a solaredge limit control."""

    _attr_name = "Limit Control"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the solaredge limit control."""
        super().__init__(platform, config_entry, coordinator)
        self._options = LIMIT_CONTROL
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_limit_control"

    @property
    def available(self) -> bool:
        """Return the available."""
        value = self._platform.site_limit_control_data.E_Lim_Ctl
        return (
            super().available
            and self._platform.has_site_limit_control
            and value is not None
            and value != SunSpecNotImpl.UINT16
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[self._platform.site_limit_control_data.E_Lim_Ctl]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.site_limit_control_data, "E_Lim_Ctl", new_mode
        )
        self.coordinator.async_update_listeners()


class SolarEdgeReactivePowerMode(SolarEdgeSelectBase):
    """Representation of a solar edge reactive power mode."""

    _attr_name = "Reactive Power Mode"

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the solar edge reactive power mode."""
        super().__init__(platform, config_entry, coordinator)
        self._options = REACTIVE_POWER_CONFIG
        self._attr_options = list(self._options.values())
        self._attr_unique_id = f"{platform.uid_base}_reactive_power_mode"

    @property
    def available(self) -> bool:
        """Return the available."""
        value = self._platform.advanced_power_control_data.ReactivePwrConfig
        return (
            super().available
            and self._platform.has_advanced_power_control
            and value is not None
            and value != SunSpecNotImpl.INT32
            and value in self._options
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[
            self._platform.advanced_power_control_data.ReactivePwrConfig
        ]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        new_mode = get_key(self._options, option)
        await self._platform.write(
            self._platform.advanced_power_control_data, "ReactivePwrConfig", new_mode
        )
        self.coordinator.async_update_listeners()


class SolarEdgeEnhancedPowerControlSelect(
    SolarEdgeEnhancedPowerControlEntity, SolarEdgeSelectBase
):
    """Enhanced Dynamic Power Control: uint16 option register."""

    _field: str
    _options: dict[int, str]

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_options = list(self._options.values())

    @property
    def available(self) -> bool:
        """Return the available."""
        value = getattr(self._platform.enhanced_power_control_data, self._field)
        return (
            super().available
            and self._platform.has_enhanced_power_control is True
            and value is not None
            and value in self._options
        )

    @property
    def current_option(self) -> str:
        """Return the current option."""
        return self._options[
            getattr(self._platform.enhanced_power_control_data, self._field)
        ]

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        await self._platform.write(
            self._platform.enhanced_power_control_data,
            self._field,
            get_key(self._options, option),
        )
        self.coordinator.async_update_listeners()


class SolarEdgeActiveReactivePreference(SolarEdgeEnhancedPowerControlSelect):
    """Enhanced Dynamic Power Control: which power limit the inverter meets first."""

    _field = "ActiveReactivePreference"
    _options = ACTIVE_REACTIVE_PREFERENCE
    _attr_name = "Active/Reactive Preference"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_active_reactive_preference"


class SolarEdgeCosPhiQPreference(SolarEdgeEnhancedPowerControlSelect):
    """Enhanced Dynamic Power Control: reactive power controlled by CosPhi or Q."""

    _field = "CosPhiQPreference"
    _options = COSPHI_Q_PREFERENCE
    _attr_name = "CosPhi/Q Preference"
    _attr_entity_registry_enabled_default = False

    def __init__(self, platform, config_entry, coordinator):
        """Initialize the entity."""
        super().__init__(platform, config_entry, coordinator)
        self._attr_unique_id = f"{platform.uid_base}_cosphi_q_preference"
