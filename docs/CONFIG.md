# Configuration

One TOML file, by default `~/.config/offpeakev/config.toml`. `offpeakev init` writes a working example.
A misspelled setting is an error, so a typo can never silently switch off something you rely on.

## Top level
| Setting | Default | Meaning |
|---|---|---|
| `timezone` | `Europe/Stockholm` | Your IANA time zone |
| `state_dir` | `~/.local/state/offpeakev` | Where `state.json` and `status.json` live |

## [prices]
| Setting | Default | Meaning |
|---|---|---|
| `provider` | `elprisetjustnu` | `elprisetjustnu` (SE1-SE4), `awattar` (DE, AT), `entsoe` (own token), `static` |
| `zone` | `SE3` | Price zone. For `entsoe`: e.g. `FI`, `NO1`, `DK1`, `NL`, `DE_LU`, or a 16-character EIC code |
| `currency` | `SEK` | `SEK` or `EUR` for elprisetjustnu; a label for the others, which deliver EUR |
| `multiplier`, `add` | `1.0`, `0.0` | What you pay = feed × multiplier + add, for VAT, markup and grid fee per kWh |
| `refresh_minutes` | `30` | How often to fetch |
| `token_env` | `ENTSOE_TOKEN` | Name of the environment variable with your ENTSO-E token |
| `file`, `synthetic`, `minutes` | | For `static`: a JSON file of `{"start", "minutes", "price"}`, or made-up prices |

The feeds give the bare market price. Adding your fees does not change which hours are cheapest, but it makes
`price_cap` and the cost estimate match your bill.

## [charger]
`type` is `simulated`, `homeassistant` or `ocpp`. `power_kw` (default 7.4) is the most your charger **and car** can do
together; if unsure, guess low, because a guess that is too high makes plans too short. Once a real power reading is
seen, the lower of the two is used. Each type has its own table, see [CHARGERS.md](CHARGERS.md).

## [schedule]
| Setting | Default | Meaning |
|---|---|---|
| `enabled` | `true` | A daily goal |
| `ready_by` | `07:00` | Local time |
| `energy_kwh` | `10` | Most energy to add by then. The car stops by itself when full, so round up |
| `must_reach` | `false` | `true`: goes above `price_cap` if it must, and a miss is a critical warning |
| `target_percent` | off | Charge to this battery %. Needs `[car]` |
| `trip_window_hours` | `36` | Trips are bought within this many hours before they start |

## [[trip]] and [calendar]
```toml
[[trip]]                          # repeat for more trips
ready_by = "2026-12-24T07:00"
energy_kwh = 40
label = "Christmas"

[calendar]
source = "https://example.com/my-calendar.ics"   # or a file path
```
Any event whose title or description contains `offpeakev: 40 kWh` becomes a trip. With `[car]` set up,
`offpeakev: 80%` works too. `buffer_minutes` (default 30) is how long before the event the car should be ready; an
all-day event means ready by `all_day_ready_by` (default 07:00). The calendar is only read, never written.

A private calendar link is a password: anyone who has it can read your calendar. Keep the config file readable only by
you (`chmod 600`). Repeating events are not supported yet and are reported as skipped.

If a trip and the daily goal overlap, the same energy counts for both, so the bigger one decides.

## [safety]
| Setting | Default | Meaning |
|---|---|---|
| `price_cap` | off | Most to pay per kWh for optional charging. Trips may exceed it, with a warning |
| `on_no_prices` | `charge_now` | or `wait` |
| `full_detect_minutes` | `10` | The car refusing current this long means full |
| `stall_minutes`, `stall_kw` | `15`, `0.3` | "Charging" below this power for this long also means full |
| `respect_manual`, `manual_max_hours` | `true`, `6` | Leave a charge alone that someone started after we paused |
| `power_derate` | `0.9` | Plan with this share of the power, as a margin |
| `bridge_gap_minutes` | `15` | Charge through gaps up to this length to spare the charger's relay |
| `tick_seconds` | `60` | How often to look |
| `command_grace_seconds` | `180` | Time the charger gets to react |
| `unreachable_warn_after` | `3` | Failed reads or commands in a row before a warning |
| `prices_stale_hours` | `6` | Warn if prices have not refreshed for this long |
| `plug_warn_hours` | `12` | Warn if a trip is this close and no car is plugged in |
| `release_on_exit` | `true` | Let the charger charge normally when offpeakev is stopped |

## [car], optional
```toml
[car]
adapter = "ha_sensor"
battery_kwh = 60
[car.ha_sensor]
url = "http://homeassistant.local:8123"
entity = "sensor.my_car_battery"
```

## [notify], optional
`ntfy_url = "https://ntfy.sh/a-long-random-topic"`. On the public server anyone who knows the topic can read it.
`token_env` names the variable with an access token. The same warning is sent at most once per `cooldown_minutes` (360).
