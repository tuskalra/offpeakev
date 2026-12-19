# Connect your charger

Always in this order: `offpeakev check`, then `offpeakev plan`, then `offpeakev run` with someone at home the first night.

## Home Assistant
If Home Assistant shows your charger, offpeakev can use it. You need:
- something that pauses and resumes charging: a `switch`, or a `number` that sets the current limit
- a sensor with the charger's state (ideally also power and energy)

In Home Assistant open your profile, Security, and create a long-lived access token. Then:

```toml
[charger]
type = "homeassistant"
power_kw = 11

[charger.homeassistant]
url = "http://homeassistant.local:8123"
token_env = "HA_TOKEN"
status_entity = "sensor.my_charger_status"
control_entity = "switch.my_charger_charging"
power_entity = "sensor.my_charger_power"      # optional; power_unit = "W" (default) or "kW"
energy_entity = "sensor.my_charger_energy"    # optional; session or lifetime meter; energy_unit = "kWh" or "Wh"
```
```bash
export HA_TOKEN="paste-your-token"
```

For a current limit instead of a switch: `control = "current"`, `control_entity = "number.my_charger_limit"`,
`current_on = 16`, `current_off = 0`. Some chargers refuse values below 6 A; then use a switch.

**State words.** Every integration names its states differently. `offpeakev check` prints the word yours uses. If it is
not recognised, offpeakev sends nothing and tells you. Teach it the words (a table you write replaces the default one):

```toml
[charger.homeassistant.status_map]
unplugged = ["disconnected"]
ready = ["awaiting_start"]
charging = ["charging"]
suspended_by_car = ["completed"]
suspended_by_charger = ["paused"]
fault = ["error"]
```
The one that matters most is `suspended_by_car`: the car is connected and *chooses* not to draw. That is how offpeakev
knows it is full. Watch the sensor once when your car finishes charging to find your word.

## OCPP 1.6J
For chargers whose settings let you enter your own OCPP server. Many chargers tied to a maker's or operator's cloud do
not, and changing the server disconnects you from that cloud.

```bash
.venv/bin/pip install ".[ocpp]"
```
```toml
[charger]
type = "ocpp"
power_kw = 11

[charger.ocpp]
charge_point_id = "garage"     # the name your charger uses at the end of its OCPP address
host = "0.0.0.0"               # listen on the home network; the default 127.0.0.1 is this computer only
port = 9000
password_env = "OCPP_PASSWORD" # recommended, if your charger supports a password (basic authentication)
```
In the charger, set the server to `ws://<address of this computer>:9000/`; some want `/garage` added, some add it.

Pausing uses a charging profile with limit 0 that expires after `failsafe_minutes` (30) unless renewed, so a crash
cannot leave the charger paused for good. Other settings: `connector` (1), `stack_level` (0; raise it if your charger
ignores the pause), `id_tag`, `allowed_tags` (empty accepts every card), `timeout` (20 seconds).

The connection is not encrypted. Keep it on your home network, never open the port to the internet.

`offpeakev check` and `plan` do not wait for an OCPP charger to call in, so they report it as not connected. Use `run`
and look at `offpeakev status`.
