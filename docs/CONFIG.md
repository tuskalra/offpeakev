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
| `currency` | what the provider delivers | `SEK` or `EUR` for elprisetjustnu; for the others, which deliver EUR, only a label: set it if you use `multiplier` to convert |
| `multiplier`, `add` | `1.0`, `0.0` | What you pay = feed × multiplier + add, for VAT, markup and grid fee per kWh |
| `refresh_minutes` | `30` | How often to fetch |
| `token_env` | `ENTSOE_TOKEN` | Name of the environment variable with your ENTSO-E token |
| `file`, `synthetic`, `minutes` | | For `static`: a JSON file of `{"start", "minutes", "price"}`, or made-up prices |

The feeds give the bare market price. Adding your fees does not change which hours are cheapest, but it makes
`price_cap` and the cost estimate match your bill.

## [charger]
`type` is `simulated`, `homeassistant` or `ocpp`. `power_kw` (default 7.4) is the most your charger **and car** can do
together. Many plug-in hybrids draw only 3 to 4 kW even from an 11 kW charger. If unsure, guess low: a guess that is too
high makes the first plan too short. offpeakev then measures what the car really draws (from the power sensor or the
energy meter), uses the lower of the two, and replans every minute with what has been delivered so far. Each type has its own table, see [CHARGERS.md](CHARGERS.md).

## [schedule]
| Setting | Default | Meaning |
|---|---|---|
| `enabled` | `true` | A daily goal |
| `ready_by` | `07:00` | Local time |
| `energy_kwh` | `10` | Most energy to add by then. The car stops by itself when full, so round up |
| `must_reach` | `false` | `true`: goes above `price_cap` if it must, and a miss is a critical warning |
| `target_percent` | off | Charge to this battery %. Needs `[car]`. If the sensor drops out, its last value counts until the car is unplugged; after that, and after offpeakev was off for more than ten minutes, it charges what the last value asks for, or `energy_kwh` if that is more, with a warning, until the car reports a new one |
| `trip_window_hours` | `36` | Trips are bought within this many hours before they must be ready. Does not change the daily goal |

## [[trip]] and [calendar]
```toml
[[trip]]                          # repeat for more trips
ready_by = "2026-12-24T07:00"
energy_kwh = 40
label = "Christmas"

[calendar]
source = "https://example.com/my-calendar.ics"   # or a file path
```
Any event whose title or description contains `offpeakev: 40 kWh` becomes a trip. The event's **start** is when you leave,
and the kWh are what the charger delivers, so add about 10 % for charging losses. With `[car]` set up, `offpeakev: 80%`
works too: until the car reports a battery % after it was plugged in, it charges what the last reading asks for (the whole % if there is none), with a warning. Try it without any setup: `offpeakev demo --trip`.

| Question | Answer |
|---|---|
| When is the car ready? | `buffer_minutes` (30) before the event starts. An all-day event: at `all_day_ready_by` (07:00) |
| Which time zone? | The event's own; without one, `timezone` from your config |
| I move, change or delete the event | The plan follows at the next refresh, `refresh_minutes` (30) |
| The event repeats | **Not supported yet.** It is skipped and you get a warning. Add the single dates as separate events |
| The text is mistyped, e.g. `offpeakev: 40` | Skipped, with a warning |
| The calendar cannot be read, or is suddenly a sign-in page | Trips already known are kept, also after a restart, with a warning |
| The trip needs more than there is time for | A warning at once, and it charges as much as it can |
| I charged, drove, and plugged in again before the trip | The count starts again, because that energy is gone. Any unplugging offpeakev sees counts: it may be another car. It looks once per `tick_seconds`; a swap in between can be noticed only if the charger has a session energy meter or speaks OCPP. If that meter also starts at zero whenever charging is paused or resumed, a swap right then goes unnoticed |
| It is already less than `buffer_minutes` before I leave | It charges until the event starts, and warns that the car was not ready in time |

The calendar is only read, never written.

A private calendar link is a password: anyone who has it can read your calendar. Keep the config file readable only by
you (`init` creates it that way).

Energy charged while a trip and the daily goal are both open counts for both. A trip opens `trip_window_hours` before it must be
ready (its start minus `buffer_minutes`); what was charged earlier does not count for it. With a meter that reports late this is an estimate, on the high side.

## [safety]
| Setting | Default | Meaning |
|---|---|---|
| `price_cap` | off | Most to pay per kWh for optional charging. Trips may exceed it, with a warning |
| `on_no_prices` | `charge_now` | or `wait`. Without prices the cap cannot be checked, so `charge_now` may cost more than `price_cap` |
| `full_detect_minutes` | `10` | The car refusing current this long means: stop buying, it is probably full |
| `stall_minutes`, `stall_kw` | `15`, `0.3` | "Charging" below this power for this long means the same. Without a power sensor: ten times as long without the energy meter moving |
| `respect_manual`, `manual_max_hours` | `true`, `6` | A charge someone else starts is left alone until it stops, at most this long. After that offpeakev is in charge again. `168` is a week |
| `power_derate` | `0.9` | Plan with this share of the power, as a margin |
| `bridge_gap_minutes` | `15` | Charge through gaps up to this length to spare the charger's relay, but never through an hour above `price_cap` |
| `min_switch_minutes` | `10` | At least this long between switching on and off, for the same reason. Not when the goal is reached, the price goes above `price_cap`, a deadline would be missed, or you use `boost` or `hold` |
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
`token_env` names the variable with an access token. Your own server without https needs `allow_http = true`; the messages and the token then travel unencrypted. The same warning is sent at most once per `cooldown_minutes` (360). `offpeakev check --notify` sends a test message.

Without this, warnings are only in the log and in `status.json`, where nobody looks at three in the morning.

## [dashboard], optional
| Setting | Default | Meaning |
|---|---|---|
| `enabled` | `false`, but `offpeakev init` writes `true` | Show the [dashboard](RUNNING.md#the-dashboard) while `offpeakev run` is running |
| `host` | `127.0.0.1` | This computer only. `0.0.0.0` lets everyone on your home network look |
| `port` | `8321` | |
| `allowed_names` | none | Other names you reach it by, such as `["pi.home"]`. Addresses and this computer's own name always work |
| `only_from` | none | For a proxy that checks who is looking: answer this one address only, whatever name was used. If the proxy runs elsewhere, also set `host = "0.0.0.0"` |
