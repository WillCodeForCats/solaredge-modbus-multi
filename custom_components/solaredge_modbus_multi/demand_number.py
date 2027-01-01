"""The SolarEdge Modbus Multi grid demand number module.

Numbers here set how grid demand is calculated. Internal: not a modbus write.
"""

from __future__ import annotations

import logging

from homeassistant.components.number import (
    DOMAIN as NUMBER_DOMAIN,
    NumberEntity,
    NumberMode,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import DemandBillingDayLimit, DemandIntervalLimit
from .coordinator import SolarEdgeConfigEntry, SolarEdgeCoordinator
from .demand import DemandTracker
from .entity import SolarEdgeDemandSettingEntity

_LOGGER = logging.getLogger(__name__)


def async_demand_number_entities(
    hass: HomeAssistant,
    hub,
    config_entry: SolarEdgeConfigEntry,
    coordinator: SolarEdgeCoordinator,
) -> list[NumberEntity]:
    """Return the grid demand numbers of each Export+Import meter."""
    entities: list[NumberEntity] = []
    for meter in hub.meters:
        if not meter.has_demand:
            continue
        for cls in (DemandInterval, DemandBillingDay):
            entity = cls(meter, config_entry, coordinator)
            if entity.is_disabled(er.async_get(hass)):
                # A disabled entity is never added, so it can't restore a setting.
                entity.set_default()
            else:
                entities.append(entity)
    return entities


class DemandNumberBase(SolarEdgeDemandSettingEntity, NumberEntity):
    """Base for the grid demand numbers, which are attributes of the tracker."""

    _entity_domain = NUMBER_DOMAIN
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1
    _key: str
    _default: int
    _invalid_message: str

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the demand number."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_demand_{self._key}"

    def _valid(self, value: float) -> bool:
        """Return True if the value can be used."""
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        """Restore the last value, or the default if there is none."""
        await super().async_added_to_hass()
        value = self._default
        if (last_state := await self.async_get_last_state()) is not None:
            try:
                restored = float(last_state.state)
            except ValueError:
                _LOGGER.debug("%s has no valid state to restore", self.unique_id)
            else:
                if self._valid(restored):
                    value = int(restored)
        self._set_value(value)

    @property
    def native_value(self) -> int | None:
        """Return the native value, None until it is restored."""
        return getattr(self._platform.demand, self._key)

    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        if not self._valid(value):
            raise ServiceValidationError(f"{self._invalid_message}: {value:g}")
        _LOGGER.debug("set %s to %s", self.unique_id, value)
        self._set_value(int(value))

    def set_default(self) -> None:
        """Use the default value."""
        setattr(self._platform.demand, self._key, self._default)

    def _set_value(self, value: int) -> None:
        """Set the value and update the sensors."""
        setattr(self._platform.demand, self._key, value)
        self.coordinator.async_update_listeners()


class DemandInterval(DemandNumberBase):
    """Length of the grid demand interval. A change restarts the peaks."""

    _attr_icon = "mdi:timer-outline"
    _attr_name = "Interval"
    _attr_native_min_value = DemandIntervalLimit.MIN
    _attr_native_max_value = DemandIntervalLimit.MAX
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _key = "interval"
    _default = int(DemandIntervalLimit.DEFAULT)
    _invalid_message = (
        "Interval must be whole minutes and divide a day into equal parts, "
        "for example 15, 30, or 60 minutes"
    )

    def _valid(self, value: float) -> bool:
        """Return True if the value can be used."""
        return DemandTracker.valid_interval(value)


class DemandBillingDay(DemandNumberBase):
    """Day of the month the billing period starts. A change keeps the peaks."""

    _attr_icon = "mdi:calendar-start"
    _attr_name = "Billing Day"
    _attr_native_min_value = DemandBillingDayLimit.MIN
    _attr_native_max_value = DemandBillingDayLimit.MAX
    _key = "billing_day"
    _default = int(DemandBillingDayLimit.DEFAULT)
    _invalid_message = "Billing Day must be a whole number from 1 to 28"

    def _valid(self, value: float) -> bool:
        """Return True if the value can be used."""
        return DemandTracker.valid_billing_day(value)
