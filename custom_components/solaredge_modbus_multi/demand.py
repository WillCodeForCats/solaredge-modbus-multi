"""Grid demand calculation for an Export+Import meter.

Demand is the energy used in a fixed interval, given as power: the kWh used in 15
minutes times 4 is the demand in kW. It is not the highest momentary power. The
energy comes from the meter counters instead of from power samples. The counters
keep counting between polls and while Home Assistant restarts.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.util import dt as dt_util

from .const import DemandBillingDayLimit, DemandIntervalLimit, DemandMode

_LOGGER = logging.getLogger(__name__)

# Longest time between two readings on either side of an interval boundary, as a
# fraction of the interval. The energy at the boundary is estimated from them.
MAX_BOUNDARY_GAP = 0.1

# Days of peaks to keep: at least the current and the last billing period.
PEAK_DAYS = 63


class DemandTracker:
    """Tracks grid demand per interval, and the highest demand of each day.

    Intervals are aligned to the local clock, and belong to the day they start
    in. Both modes are always calculated, so changing the mode keeps the peaks.

    The interval, mode, and billing day are None until their entities set them, so
    a default is never used in place of a restored setting.
    """

    def __init__(self) -> None:
        """Initialize the demand tracker."""
        self.interval: int | None = None  # minutes
        self.mode: DemandMode | None = None
        self.billing_day: int | None = None
        self._clear()

    def _clear(self) -> None:
        """Clear everything measured."""
        # interval length the values below were measured with
        self._measured_interval: int | None = None

        # serial number of the meter the readings are from
        self._source: str | None = None

        # start of the current interval, and the energy (imported, exported) in
        # Wh at that time. The energy is None if the start was not seen.
        self._start: datetime | None = None
        self._start_energy: tuple[float, float] | None = None
        self._last_time: datetime | None = None
        self._last_energy: tuple[float, float] | None = None

        # demand in kW of the last interval, None if it was not fully measured
        self._demand: dict[str, float] | None = None

        # local date -> mode -> (demand in kW, start of the interval)
        self._peaks: dict[str, dict[str, tuple[float, str]]] = {}

    @staticmethod
    def valid_interval(minutes: float) -> bool:
        """Return True if this is whole minutes and divides a day evenly."""
        return (
            DemandIntervalLimit.MIN <= minutes <= DemandIntervalLimit.MAX
            and minutes % 1 == 0
            and 1440 % minutes == 0
        )

    @staticmethod
    def valid_billing_day(day: float) -> bool:
        """Return True if a billing period can start on this day of the month."""
        return (
            DemandBillingDayLimit.MIN <= day <= DemandBillingDayLimit.MAX
            and day % 1 == 0
        )

    @property
    def max_boundary_gap(self) -> timedelta:
        """Return the longest time between readings that can measure an interval."""
        return timedelta(minutes=self.interval) * MAX_BOUNDARY_GAP

    @property
    def demand(self) -> float | None:
        """Return the demand in kW of the last completed interval."""
        if self.mode is None or self._demand is None:
            return None
        return self._demand[self.mode]

    def peak(self, day: date) -> tuple[float, str] | None:
        """Return the highest demand of a local day and when it started."""
        if self.mode is None:
            return None
        return self._peaks.get(day.isoformat(), {}).get(self.mode)

    def billing_start(self, day: date) -> date | None:
        """Return the first day of the billing period that contains day."""
        if self.billing_day is None:
            return None
        if day.day < self.billing_day:
            day = day.replace(day=1) - timedelta(days=1)
        return day.replace(day=self.billing_day)

    def _billing_peaks(self, day: date) -> list[tuple[float, str]]:
        """Return the peak of each day in the billing period that contains day."""
        if self.mode is None or (first := self.billing_start(day)) is None:
            return []
        return [
            peaks[self.mode]
            for peak_day, peaks in self._peaks.items()
            if self.billing_start(date.fromisoformat(peak_day)) == first
        ]

    def billing_peak(self, day: date) -> tuple[float, str] | None:
        """Return the highest demand of the billing period that contains day."""
        return max(self._billing_peaks(day), key=lambda peak: peak[0], default=None)

    def billing_sum(self, day: date) -> tuple[float, int] | None:
        """Return the sum of the daily peaks of the billing period that contains day.

        The second value is the number of days that have a peak.
        """
        if not (peaks := self._billing_peaks(day)):
            return None
        return sum(peak[0] for peak in peaks), len(peaks)

    def update(self, time: datetime, energy: tuple[float, float], source: str) -> None:
        """Add a reading of the total (imported, exported) energy in Wh.

        Repeating a reading with the same time has no effect.
        """
        if self.interval is None:
            return

        if self._measured_interval != self.interval:
            # Peaks of different interval lengths can't be compared.
            self._clear()
            self._measured_interval = self.interval

        if self._last_time is not None and time <= self._last_time:
            return

        if source != self._source:
            self._restart(source)

        if self._last_energy is not None:
            import_reset, export_reset = (
                new < last * 0.99
                for new, last in zip(energy, self._last_energy, strict=True)
            )
            if energy[1] == 0 and self._last_energy[1] > 0 and not import_reset:
                return  # 0 is also the not accumulated value, so not a reading
            if import_reset or export_reset:
                _LOGGER.debug("Demand: meter energy was reset, restarting")
                self._restart(source)
            else:
                # Same firmware issue as the energy sensors: ignore a minor decrease
                energy = (
                    max(energy[0], self._last_energy[0]),
                    max(energy[1], self._last_energy[1]),
                )

        start = self._interval_start(time)
        if start != self._start:
            self._next_interval(start, time, energy)

        self._last_time = time
        self._last_energy = energy

    def _restart(self, source: str) -> None:
        """Forget the readings, but keep the peaks."""
        self._source = source
        self._start = None
        self._start_energy = None
        self._last_time = None
        self._last_energy = None
        self._demand = None

    def _interval_start(self, time: datetime) -> datetime:
        """Return the start of the interval that contains time, in UTC."""
        local = dt_util.as_local(time)
        minutes = local.hour * 60 + local.minute
        hour, minute = divmod(minutes - minutes % self.interval, 60)
        return dt_util.as_utc(
            local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        )

    def _next_interval(
        self, start: datetime, time: datetime, energy: tuple[float, float]
    ) -> None:
        """Complete the current interval and begin the one at start."""
        length = timedelta(minutes=self.interval)
        boundary = self._energy_at(start, time, energy, self.max_boundary_gap)

        self._demand = None
        if (
            boundary is not None
            and self._start_energy is not None
            and self._start + length == start
        ):
            self._complete(boundary)
        elif self._start is not None:
            _LOGGER.debug("Demand: interval at %s was not fully measured", self._start)

        self._start = start
        self._start_energy = boundary

    def _energy_at(
        self,
        boundary: datetime,
        time: datetime,
        energy: tuple[float, float],
        max_gap: timedelta,
    ) -> tuple[float, float] | None:
        """Return the energy at boundary, between the last reading and this one.

        None if the readings are too far apart to divide the energy between the
        intervals on either side.
        """
        if self._last_time is None or time - self._last_time > max_gap:
            return None
        fraction = (boundary - self._last_time) / (time - self._last_time)
        imported, exported = (
            last + (new - last) * fraction
            for new, last in zip(energy, self._last_energy, strict=True)
        )
        return imported, exported

    def _complete(self, end_energy: tuple[float, float]) -> None:
        """Set the demand of the current interval and update the peaks."""
        hours = self.interval / 60
        imported = (end_energy[0] - self._start_energy[0]) / 1000 / hours
        exported = (end_energy[1] - self._start_energy[1]) / 1000 / hours
        self._demand = {
            DemandMode.IMPORT.value: imported,
            DemandMode.NET.value: max(imported - exported, 0.0),
        }

        local_start = dt_util.as_local(self._start)
        day = local_start.date()
        peaks = self._peaks.setdefault(day.isoformat(), {})
        for mode, demand in self._demand.items():
            if mode not in peaks or demand > peaks[mode][0]:
                peaks[mode] = (demand, local_start.isoformat())

        oldest = (day - timedelta(days=PEAK_DAYS)).isoformat()
        self._peaks = {d: p for d, p in self._peaks.items() if d >= oldest}

    def as_dict(self) -> dict[str, Any]:
        """Return the measured values to store."""
        return {
            "interval": self._measured_interval,
            "source": self._source,
            "start": self._start.isoformat() if self._start else None,
            "start_energy": self._start_energy,
            "last_time": self._last_time.isoformat() if self._last_time else None,
            "last_energy": self._last_energy,
            "demand": self._demand,
            "peaks": self._peaks,
        }

    def restore(self, data: dict[str, Any]) -> None:
        """Restore stored values, unless newer ones are already present.

        Each sensor stores a copy, which is old if the sensor was disabled. The
        newest readings are used, and the peaks of all copies are merged.
        """
        try:
            restored = DemandTracker()
            restored._measured_interval = data["interval"]
            restored._source = data["source"]
            restored._start = self._parse_time(data["start"])
            restored._start_energy = self._parse_energy(data["start_energy"])
            restored._last_time = self._parse_time(data["last_time"])
            restored._last_energy = self._parse_energy(data["last_energy"])
            if data["demand"] is not None:
                restored._demand = {m.value: data["demand"][m] for m in DemandMode}
            restored._peaks = {
                date.fromisoformat(day).isoformat(): {
                    m.value: (peaks[m][0], peaks[m][1]) for m in DemandMode
                }
                for day, peaks in data["peaks"].items()
            }
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
            _LOGGER.debug("Demand: ignoring invalid stored data: %r", e)
            return

        if restored._last_time is None:
            return

        if self._last_time is not None and self._last_time >= restored._last_time:
            self._merge_peaks(restored)
            return

        restored._merge_peaks(self)
        restored.interval = self.interval
        restored.mode = self.mode
        restored.billing_day = self.billing_day
        self.__dict__.update(restored.__dict__)

    def _merge_peaks(self, other: DemandTracker) -> None:
        """Keep the higher peak of each day and mode, if the interval is the same."""
        if other._measured_interval != self._measured_interval:
            return
        for day, other_peaks in other._peaks.items():
            peaks = self._peaks.setdefault(day, {})
            for mode, peak in other_peaks.items():
                if mode not in peaks or peak[0] > peaks[mode][0]:
                    peaks[mode] = peak

    @staticmethod
    def _parse_time(value: str | None) -> datetime | None:
        """Return a stored time."""
        return None if value is None else datetime.fromisoformat(value)

    @staticmethod
    def _parse_energy(value: list[float] | None) -> tuple[float, float] | None:
        """Return a stored (imported, exported) energy."""
        if value is None:
            return None
        imported, exported = value
        return float(imported), float(exported)
