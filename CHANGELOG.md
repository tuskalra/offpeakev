# Changelog

## 0.2.0
- Home Assistant app: install it from inside Home Assistant. It finds your charger's entities, and makes the safety timer
  and its automation itself.
- `watchdog_automation`: offpeakev refuses to pause while the automation you name there is missing or off.
- `[dashboard] only_from`: for a proxy that checks who is looking.

## 0.1.0
First version, with a dashboard: cheapest-hour planner with deadlines, calendar trips, simulated, Home Assistant and OCPP 1.6J chargers,
prices for Sweden, Germany, Austria and (experimental) ENTSO-E. Tested on one physical charger (Zaptec Pro, through Home Assistant).
