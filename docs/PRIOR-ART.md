# Prior art and credits

Price-based charging is not new. These projects came first and shaped our idea of what good looks like.
No code was copied from any of them. Checked 19 December 2026.

| Project | Licence | What it is | How we differ |
|---|---|---|---|
| [evcc](https://github.com/evcc-io/evcc) | MIT, with parts excluded | Full energy manager: solar surplus, very many chargers, plans by time and charge level | It plans charging before a departure too. We are far smaller; we found no calendar-driven trips in its documentation |
| [EV Smart Charging](https://github.com/jonasbkarlsson/ev_smart_charging) | MIT | Home Assistant integration, cheapest hours from a battery % sensor | We work from the charger and need no battery % |
| [nordpool_planner](https://github.com/dala318/nordpool_planner) | MIT | Home Assistant helper: cheapest window of N hours | Not specific to cars |
| [lbbrhzn/ocpp](https://github.com/lbbrhzn/ocpp) | MIT | OCPP server inside Home Assistant | Connects chargers; you can combine it with offpeakev |

Built on (optional): [ocpp](https://github.com/mobilityhouse/ocpp) by The Mobility House (MIT) and
[websockets](https://github.com/python-websockets/websockets) (BSD-3-Clause).
The ENTSO-E area codes are public identifiers, cross-checked with [entsoe-py](https://github.com/EnergieID/entsoe-py).

Prices: [Elpriset just nu.se](https://www.elprisetjustnu.se), [aWATTar](https://www.awattar.de),
[ENTSO-E Transparency Platform](https://transparency.entsoe.eu) with your own token. Nord Pool is not supported because
redistribution rights have to be bought separately.

If we described your project wrongly, please open an issue and we will fix it.
