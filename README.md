# SolarEdge Modbus Multi

[![hacs_badge](https://img.shields.io/badge/HACS%20%7C%20Marketplace-Default-41BDF5.svg?style=for-the-badge)](https://contributors.home-assistant.io/marketplace/)

This integration provides Modbus/TCP local polling to one or more SolarEdge inverters for Home Assistant.
Each inverter can support three meters and three batteries. It works with single inverters, multiple inverters
(leader/follower systems), meters, batteries, and controls. The work in this repository is also being used in
other libraries and integrations.

Controls are supported, but you need to enable them. By default, only features which are officially documented
by SolarEdge are enabled: inverters, synergy inverters, and meters. All of the battery (read only) and control
features (read/write battery and limit controls) can be enabled by configuring the hub after you add it to your
Home Assistant. Support for batteries and controls is from documentation not publicly available from SolarEdge
or through user discovery not supported by SolarEdge.

All known modbus data has been added to this integration. If something is missing it's because there isn't
any modbus data available for it, or it hasn't been discovered yet in modbus captures.

## Features

- Home Assistant Auto Discovery (Zeroconf) support.
- Inverter support for 1 to 32 SolarEdge inverters.
- Meter support for 1 to 3 meters per inverter.
- Battery support for 1 to 3 batteries per inverter (SolarEdge proprietary).
- SunSpec DER Storage Capacity reporting (SunSpec model 713).
- Supports site limit and storage controls.
- Automatically detects meters and batteries.
- Supports Three Phase Inverters with Synergy Technology.
- Polling frequency configuration option (1 to 86400 seconds).
- Discovers inverters with Fast Scan (IDs 1–32), Complete Scan (IDs 1–247), or manual device ID list.
- Connects locally using Modbus/TCP - no cloud dependencies.
- Informational sensor for device and its attributes
- Error sensors for inverters and meters show the current error or meter events as text with the code.
- Shows the cause of faults and status changes in the Home Assistant activity log.
- User friendly: Config Flow, Options, Repair Issues, and Reconfiguration.
- Virtual System device with whole-site power flows calculated across all inverters, on by default for leader/follower systems.
- Grid demand and peak demand for Export+Import meters, with a configurable interval and billing day.

### Virtual System Device

In a leader/follower system the site's totals for solar generation, consumption, and grid flows are not available
from any single device. Other integrations require you to create template sensors to add the entities together, which can be difficult
to set up and maintain.

SolarEdge Modbus Multi creates a System device that does work this for you. It is on by default when the hub has more than one
inverter, and off for a single inverter. Change it with **Enable Virtual System Device** in the integration options.

- Inputs are added together across every inverter on the hub, and across every meter set up as Export+Import.
- All inputs come from the same poll, so a total never mixes old and new readings.
- If any input is unavailable, the sensor is unavailable. It never falls back to 0.
- The individual sensors of your inverters and meters are not changed.

Sensors provided:

- Solar Generation, Consumption, Grid Import, Grid Export, and Self Consumption.
  These follow the wiki's [template sensors](https://github.com/WillCodeForCats/solaredge-modbus-multi/wiki/Template-Sensors-for-Power-and-Energy) for systems without batteries,
  except Self Consumption, which is Solar AC Power minus Grid Export.
- Solar AC Power: from Production meters if you have any, otherwise from the inverters' AC output.

Limitations:

- Systems with batteries are not supported yet and get no System sensors.
- If two inverters are set up with the same physical meter, that meter is counted twice.

Virtual System is a new feature: please open an issue if you have suggestions for virtual sensors that can replace a template.

### Grid Demand

Some utilities charge for peak demand, which is the most energy used in any one interval, such as 15 minutes. It is given in
kW: the kWh used in 15 minutes times 4. It is not the highest momentary power, so a brief spike has little effect. Each
Export+Import meter has a Grid Demand device that calculates it from the meter's energy counters:

- Last Interval is the demand of the last completed interval.
- Peak Today is the highest completed interval since midnight. Its attributes have the time of the peak, and
  yesterday's peak. The last interval of the day completes after midnight, so use yesterday's peak for a full day.
- Peak This Billing Period is the highest completed interval since the billing period started. Its attributes have
  the start of the period, the time of the peak, and the last period's peak.
- Sum of Daily Peaks adds up the peak of each day since the billing period started, including today so far. This method
  is from the NV Energy tariff (Schedule OD-1-DDP, facilities charge). Its attributes have the start of the period, the
  number of days counted, and the last period's sum and days. A day that could not be measured is not counted. This
  sensor is disabled by default. The daily peaks are still stored, so it can be enabled later without losing them.
- **Billing Day** sets the day of the month the billing period starts, from 1 (default) to 28. It can be changed at any
  time without losing the peaks. Your utility's billing dates may move by a few days each month.
- **Interval** sets the length in minutes, 15 by default. Use any length of 5 minutes or more that divides a day evenly,
  such as 15, 30, or 60. Intervals are aligned to the clock, starting at midnight. Changing the length restarts the peaks.
- **Measurement** sets how the energy is counted. Import Only (default) ignores export. Import Minus Export subtracts
  the energy exported during the same interval. Check with your utility for which one applies.

A Consumption meter can't be used, because it measures the home's total load, including what solar and batteries supply,
and not what comes from the grid.

An interval that starts or ends during an outage longer than 10% of the interval (90 seconds for 15 minutes) is skipped. The polling
frequency must also be shorter than that. Your utility uses its own meter, so expect small differences from your bill.

<!-- ha-marketplace:exclude-start -->

## Installation

Install with Marketplace (Home Assistant 2026.11 and later): Go to **Settings** → **Marketplace** and search for "SolarEdge Modbus Multi".

Install with [HACS](https://hacs.xyz) (before Home Assistant 2026.11): Search for "SolarEdge Modbus Multi" in the default repository.

Either way, you can also use this link to open the integration's page directly:

[![Open your Home Assistant instance and open a repository in the Marketplace or the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=WillCodeForCats&repository=solaredge-modbus-multi&category=integration)

OR

Download the [latest release](https://github.com/WillCodeForCats/solaredge-modbus-multi/releases) and copy the `solaredge_modbus_multi` folder into to your Home Assistant `config/custom_components` folder.

After rebooting Home Assistant, this integration can be configured through the integration setup UI.
It also supports options, repair issues, and reconfiguration through the user interface.
<!-- ha-marketplace:exclude-end -->

## Configuration

[WillCodeForCats/solaredge-modbus-multi/wiki/Configuration](https://github.com/WillCodeForCats/solaredge-modbus-multi/wiki/Configuration)

Inverter site limit and battery storage controls are disabled by default: not all inverters support controls.
You will need to enable Power Control Options after adding your inverter hub in the integration.

### Documentation

[WillCodeForCats/solaredge-modbus-multi/wiki](https://github.com/WillCodeForCats/solaredge-modbus-multi/wiki)

### Minimum Required Versions

- Home Assistant 2026.9.0
- modbus-connection 4.10.0 or newer

## Specifications

[WillCodeForCats/solaredge-modbus-multi/tree/main/doc](https://github.com/WillCodeForCats/solaredge-modbus-multi/tree/main/doc)

## Language Translations

Translations are manually generated from English with Google Translate or using Claude. Native speaker corrections are welcome.
Correct the file in `custom_components/translations` and submit it through a pull request. If you are unsure how to
do that, please open an issue and copy/paste the changes or attach the updated file.

## Crediting Our Work

There are other integrations and libraries that have included this work directly or indirectly. If you have used this
work the author would appreciate it if you would include a prominent credit and link to this repository so that your
users are aware of its origin. All of the original research on inverter behavior and undocumented features found
here was curated by hand in a pre-AI era. If you use issues previously reported, or a user's diagnostic data as
test cases or to generate code, including user feedback, please also extend credit to that user for their
contributions as well as this repository, preferably with a direct link to the issue.

## Project Sponsors

- [@bertybuttface](https://github.com/bertybuttface)
- [@dominikamann](https://github.com/dominikamann)
- [@maksyms](https://github.com/maksyms)
- [@pwo108](https://github.com/pwo108)
- [@barrown](https://github.com/barrown)
