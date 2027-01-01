"""The SolarEdge Modbus Multi grid demand sensor module.

These sensors are on the Grid Demand child device of an Export+Import meter.
The energy data is from modbus, but demand is calculated internally.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.util import dt as dt_util

from .coordinator import SolarEdgeConfigEntry, SolarEdgeCoordinator
from .entity import SolarEdgeDemandEntity


def async_demand_sensor_entities(
    hub, config_entry: SolarEdgeConfigEntry, coordinator: SolarEdgeCoordinator
) -> list[SensorEntity]:
    """Return the grid demand sensors of each Export+Import meter."""
    return [
        cls(meter, config_entry, coordinator)
        for meter in hub.meters
        if meter.has_demand
        for cls in (
            GridDemand,
            PeakGridDemand,
            BillingPeakGridDemand,
            BillingSumGridDemand,
        )
    ]


class GridDemandBase(SolarEdgeDemandEntity, SensorEntity, RestoreEntity):
    """Base for the grid demand sensors.

    Each sensor updates and stores the shared demand tracker, so any of them works
    with the others disabled. The tracker ignores a poll it already has.
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_suggested_display_precision = 2

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Return the demand tracker values to store."""
        return RestoredExtraData(self._platform.demand.as_dict())

    async def async_added_to_hass(self) -> None:
        """Restore the demand tracker."""
        await super().async_added_to_hass()
        if (last_data := await self.async_get_last_extra_data()) is not None:
            self._platform.demand.restore(last_data.as_dict())
        self._update_demand()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_demand()
        super()._handle_coordinator_update()

    def _update_demand(self) -> None:
        """Add the last poll to the demand tracker."""
        time = self.coordinator.last_update_success_time
        if self.coordinator.last_update_success and time is not None:
            self._platform.update_demand(time)


class GridDemand(GridDemandBase):
    """Energy from the grid in the last completed interval, as power."""

    _attr_icon = "mdi:transmission-tower-import"
    _attr_name = "Last Interval"

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the grid demand."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_grid_demand"

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        return self._platform.demand.demand


class PeakGridDemandBase(GridDemandBase):
    """Base for the peak grid demand sensors, which can start over at midnight."""

    _attr_icon = "mdi:chart-bell-curve"

    async def async_added_to_hass(self) -> None:
        """Write the state at midnight, even if the devices are offline."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_change(
                self.hass, self._handle_midnight, hour=0, minute=0, second=0
            )
        )

    @callback
    def _handle_midnight(self, _now) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return True, the peak is still valid while the devices are offline."""
        return True


class PeakGridDemand(PeakGridDemandBase):
    """Highest grid demand of the intervals completed today."""

    _attr_name = "Peak Today"

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the peak grid demand."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_peak_grid_demand_today"

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        peak = self._platform.demand.peak(dt_util.now().date())
        return None if peak is None else peak[0]

    @property
    def extra_state_attributes(self):
        """Return when the peak interval started, and the peak of yesterday.

        The last interval of a day completes after midnight, so only the
        yesterday values always include it.
        """
        today = dt_util.now().date()
        peak = self._platform.demand.peak(today)
        yesterday = self._platform.demand.peak(today - timedelta(days=1))
        return {
            "peak_time": None if peak is None else peak[1],
            "yesterday_peak": None if yesterday is None else round(yesterday[0], 3),
            "yesterday_peak_time": None if yesterday is None else yesterday[1],
        }


class BillingPeakGridDemand(PeakGridDemandBase):
    """Highest grid demand of the intervals completed this billing period."""

    _attr_name = "Peak This Billing Period"

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the billing period peak grid demand."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_peak_grid_demand_billing_period"

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        peak = self._platform.demand.billing_peak(dt_util.now().date())
        return None if peak is None else peak[0]

    @property
    def extra_state_attributes(self):
        """Return when the period and peak started, and the last period's peak.

        The last interval of a period completes after midnight, so only the last
        period values always include it.
        """
        demand = self._platform.demand
        today = dt_util.now().date()
        start = demand.billing_start(today)
        peak = demand.billing_peak(today)
        last = None if start is None else demand.billing_peak(start - timedelta(days=1))
        return {
            "period_start": None if start is None else start.isoformat(),
            "peak_time": None if peak is None else peak[1],
            "last_period_peak": None if last is None else round(last[0], 3),
            "last_period_peak_time": None if last is None else last[1],
        }


class BillingSumGridDemand(PeakGridDemandBase):
    """Sum of the highest grid demand of each day this billing period.

    Today's peak so far is included. Disabled by default because only NV Energy is
    known to use this method.
    """

    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:sigma"
    _attr_name = "Sum of Daily Peaks"

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the billing period sum of daily peaks."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_sum_grid_demand_billing_period"

    @property
    def native_value(self) -> float | None:
        """Return the native value."""
        total = self._platform.demand.billing_sum(dt_util.now().date())
        return None if total is None else total[0]

    @property
    def extra_state_attributes(self):
        """Return when the period started, the days counted, and the last period.

        A day without any fully measured interval is not counted.
        """
        demand = self._platform.demand
        today = dt_util.now().date()
        start = demand.billing_start(today)
        total = demand.billing_sum(today)
        last = None if start is None else demand.billing_sum(start - timedelta(days=1))
        return {
            "period_start": None if start is None else start.isoformat(),
            "days": None if total is None else total[1],
            "last_period_sum": None if last is None else round(last[0], 3),
            "last_period_days": None if last is None else last[1],
        }
