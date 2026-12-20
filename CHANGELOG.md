# Changelog

## 0.2.1
Faults that an outside review found. Update if you use a battery % or paste your own watchdog.
- **A trip such as `offpeakev: 80%` was not charged** when the parked car sent no new battery % after it was plugged in. Now the
  last reading counts, or the whole % if there is none, until the car reports again.
- A power sensor that froze could hide a car that had stopped charging.
- The [watchdog automation](docs/CHARGERS.md#2-the-watchdog) in the docs could send a message every five minutes when the car was full or away.
  If you pasted it, paste the new one. The Home Assistant app was not affected.
- The app waits up to five minutes for entities that come back late after a power cut.
- OCPP: after a restart, energy that was already delivered in the same session still counts.
- The slow end of one charge no longer makes the next one start too early, and late meter readings are no longer thrown away.
- `currency`: aWATTar and ENTSO-E prices are in EUR, and calling them SEK is now an error. The example config no longer sets it.
- `check` also reads the power and energy sensors and the watchdog automation when no car is plugged in.
- Calendar: old events no longer give warnings, and Outlook time zone names are read correctly.
- Docker: commands work without `-c`, and a warning no longer marks the container as unhealthy.
- `prices.minutes` must be 15, 30 or 60, and `dashboard.only_from` for another computer needs `host = "0.0.0.0"`.

## 0.2.0
- Home Assistant app: install it from inside Home Assistant. It finds your charger's entities, and makes the safety timer
  and its automation itself.
- `watchdog_automation`: offpeakev refuses to pause while the automation you name there is missing or off.
- `[dashboard] only_from`: for a proxy that checks who is looking.

## 0.1.0
First version, with a dashboard: cheapest-hour planner with deadlines, calendar trips, simulated, Home Assistant and OCPP 1.6J chargers,
prices for Sweden, Germany, Austria and (experimental) ENTSO-E. Tested on one physical charger (Zaptec Pro, through Home Assistant).
