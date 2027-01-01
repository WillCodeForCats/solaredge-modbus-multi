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
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from .const import DOMAIN, DemandBillingDayLimit, DemandIntervalLimit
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

    def set_default(self) -> None:
        """Use the default value."""
        super().set_default()
        self._check_polling()

    def _set_value(self, value: int) -> None:
        """Set the value and update the sensors."""
        super()._set_value(value)
        self._check_polling()

    async def async_will_remove_from_hass(self) -> None:
        """Clear the repair issue if this is because the device was disabled."""
        await super().async_will_remove_from_hass()
        self._check_polling()

    def _device_disabled(self, hass: HomeAssistant) -> bool:
        """Return True if the Grid Demand device is disabled."""
        device = dr.async_get(hass).async_get_child_device_by_identifier(
            (DOMAIN, f"{self._platform.uid_base}_demand"), self.config_entry_id
        )
        return device is not None and device.disabled

    def _check_polling(self) -> None:
        """Raise a repair issue if polling is too slow to measure any interval.

        There is no issue if the Grid Demand device is disabled.
        """
        hass = self.coordinator.hass  # self.hass is not set if disabled
        issue_id = f"demand_polling_too_slow_{self._platform.uid_base}"
        polling = self.coordinator.update_interval
        limit = self._platform.demand.max_boundary_gap

        # Polls are always a little further apart than the polling frequency.
        if polling < limit or self._device_disabled(hass):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            return

        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="demand_polling_too_slow",
            translation_placeholders={
                "meter": self._platform.name,
                "polling": f"{polling.total_seconds():g}",
                "limit": f"{limit.total_seconds():g}",
                "interval": str(self._platform.demand.interval),
            },
        )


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
