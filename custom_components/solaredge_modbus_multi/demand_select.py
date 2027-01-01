"""The SolarEdge Modbus Multi grid demand select module.

Selects here set how grid demand is calculated. Internal: not a modbus write.
"""

from __future__ import annotations

import logging

from homeassistant.components.select import DOMAIN as SELECT_DOMAIN, SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DEMAND_MODE, DemandMode
from .coordinator import SolarEdgeConfigEntry, SolarEdgeCoordinator
from .entity import SolarEdgeDemandSettingEntity

_LOGGER = logging.getLogger(__name__)

DEMAND_MODE_BY_OPTION = {option: mode for mode, option in DEMAND_MODE.items()}


def async_demand_select_entities(
    hass: HomeAssistant,
    hub,
    config_entry: SolarEdgeConfigEntry,
    coordinator: SolarEdgeCoordinator,
) -> list[SelectEntity]:
    """Return the grid demand selects of each Export+Import meter."""
    entities: list[SelectEntity] = []
    for meter in hub.meters:
        if not meter.has_demand:
            continue
        entity = DemandMeasurement(meter, config_entry, coordinator)
        if entity.is_disabled(er.async_get(hass)):
            # A disabled entity is never added, so it can't restore a mode.
            meter.demand.mode = DemandMode.IMPORT
        else:
            entities.append(entity)
    return entities


class DemandMeasurement(SolarEdgeDemandSettingEntity, SelectEntity):
    """Whether export within an interval is subtracted from the grid demand."""

    _entity_domain = SELECT_DOMAIN
    _attr_icon = "mdi:scale-balance"
    _attr_name = "Measurement"

    def __init__(self, meter, config_entry, coordinator):
        """Initialize the demand measurement."""
        super().__init__(meter, config_entry, coordinator)
        self._attr_unique_id = f"{meter.uid_base}_demand_measurement"
        self._attr_options = list(DEMAND_MODE.values())

    async def async_added_to_hass(self) -> None:
        """Restore the last mode, Import Only if there is none."""
        await super().async_added_to_hass()
        mode = DemandMode.IMPORT
        if (last_state := await self.async_get_last_state()) is not None:
            mode = DEMAND_MODE_BY_OPTION.get(last_state.state, mode)
        self._set_mode(mode)

    @property
    def current_option(self) -> str | None:
        """Return the current option, None until it is restored."""
        return DEMAND_MODE.get(self._platform.demand.mode)

    async def async_select_option(self, option: str) -> None:
        """Select option."""
        _LOGGER.debug("set %s to %s", self.unique_id, option)
        self._set_mode(DEMAND_MODE_BY_OPTION[option])

    def _set_mode(self, mode: DemandMode) -> None:
        """Set the mode and update the sensors."""
        self._platform.demand.mode = mode
        self.coordinator.async_update_listeners()
