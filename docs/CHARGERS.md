# Connect your charger

**Only one physical charger has been tried so far.** Treat the first nights as a test: `offpeakev check`, then
`offpeakev plan`, then `offpeakev run` while you are at home, and not the night before an important trip.

You can always go back: stop offpeakev and it asks the charger to resume. If your charger ignores that, resume it in its own app.

## Tested chargers
| Charger | Connected through | Result |
|---|---|---|
| Zaptec Pro, with a Tesla Model Y | Home Assistant 2026.12, as a switch and a state sensor made for the test. Not the Zaptec integration | 19 December 2026, about an hour with made-up prices. Started, paused, started again, and gave the charger back when stopped. Killed while paused: the watchdog (set to 10 minutes) had the car charging again after just under 10. The car confirmed the charging, up to 11 kW |

What that test taught us: the first start needed a second try, and the first pause took about 8 minutes to hold, while offpeakev
repeated it every minute. It now waits for the charger to react. The new version paused the charger once, within seconds, but
such a slow reaction has only been replayed in the automated tests.

Tried yours? Please fill in a [charger report](https://github.com/tuskalra/offpeakev/issues/new?template=charger_report.yml).

## Home Assistant
Using the [Home Assistant app](../homeassistant-app/DOCS.md)? Then steps 1 and 2 are done for you.

### 1. The charger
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
energy_entity = "sensor.my_charger_energy"    # optional; a session meter is best, a lifetime meter works; energy_unit = "kWh" or "Wh"
watchdog_timer = "timer.offpeakev"            # see step 2
```
```bash
export HA_TOKEN="paste-your-token"
```

For a current limit instead of a switch: `control = "current"`, `control_entity = "number.my_charger_limit"`,
`current_on = 16`, `current_off = 0`. Some chargers refuse values below 6 A; then use a switch.

### 2. The watchdog
A switch that is off stays off. If offpeakev or its computer died while your car was paused, the car would stay
uncharged, so offpeakev refuses to start without this safety net. It restarts a timer in Home Assistant for as long as
it wants the car paused. If it dies, the timer runs out and the automation below switches charging back on. offpeakev checks that the timer
runs, but it cannot see whether you made the automation, or whether it works: try it, step 3. The timer is not stopped when charging
resumes: it runs out and switches on what is already on.

1. In Home Assistant: Settings, Devices & services, Helpers, Create helper, **Timer**. Name it `offpeakev` and tick
   **Restore**.
2. Settings, Automations & scenes, Create automation, menu (three dots), Edit in YAML. Paste this, with your own
   switch, your own status sensor and the words it shows when charging is paused, when there is no car and when the car is full, and save:

```yaml
alias: offpeakev watchdog
mode: restart
triggers:
  - trigger: event
    event_type: timer.finished
    event_data:
      entity_id: timer.offpeakev
  - trigger: homeassistant
    event: start
  - trigger: time_pattern
    minutes: "/5"
conditions:
  - condition: state
    entity_id: timer.offpeakev
    state: idle
  - condition: template        # only after a recent pause: later, an "off" is yours
    value_template: "{{ now() - states['timer.offpeakev'].last_changed < timedelta(hours=6) }}"
  - condition: not
    conditions:
      - condition: state
        entity_id: sensor.my_charger_status
        state: "disconnected"
  - condition: or
    conditions:
      - condition: state
        entity_id: switch.my_charger_charging
        state: "off"
      - condition: state
        entity_id: sensor.my_charger_status
        state: "paused"
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.my_charger_charging
  - delay: "00:01:00"
  - if:
      - condition: state
        entity_id: timer.offpeakev
        state: idle
      - condition: not         # some switches show "off" when there is no car, or when it is full
        conditions:
          - condition: state
            entity_id: sensor.my_charger_status
            state: ["disconnected", "completed"]
      - condition: or
        conditions:
          - condition: state
            entity_id: switch.my_charger_charging
            state: "off"
          - condition: state
            entity_id: sensor.my_charger_status
            state: "paused"
    then:
      - action: persistent_notification.create
        data:
          title: Car charger
          message: The charger still looks paused although offpeakev does not ask for a pause. Trying again every 5 minutes.
          notification_id: offpeakev_watchdog
```
3. Try it: pause the charger by hand, go to Developer tools, Actions, run **Timer: Start** on `timer.offpeakev` with a
   duration of 10 seconds. The charger must switch on when it ends.

The second trigger covers a power cut in which Home Assistant was down when the timer ended. The third tries again if the
charger ignored the command; it looks at the status sensor too, because some switches show "on" although nothing happened. It also means that a pause you set by hand ends within five minutes, for six hours after offpeakev's last pause: switch the automation off if you want the charger to stay off. `watchdog_minutes`
(30, between 10 and 240) is how long a pause may outlive offpeakev. With `control = "current"`, let the automation set
the number back to your normal current instead. If you have another safety net, `no_watchdog = true` turns this off. With
`watchdog_automation = "automation.offpeakev_watchdog"` offpeakev also refuses to pause while that automation is missing or off.

### 3. State words
 Every integration names its states differently. `offpeakev check` prints the word yours uses. If it is
not recognised, offpeakev sends nothing and tells you (a pause already sent then runs out by itself). Teach it the words (a table you write replaces the default one):

```toml
[charger.homeassistant.status_map]
unplugged = ["disconnected"]
ready = ["awaiting_start"]
charging = ["charging"]
suspended_by_car = ["completed"]
suspended_by_charger = ["paused"]
fault = ["error"]
```
The one that matters most is `suspended_by_car`: the car is connected and *chooses* not to draw. Usually it is full, but
its own charge limit or timer looks the same, so offpeakev stops buying and tells you if a goal was still open. Turn off
charging timers in the car. Watch the sensor once when your car finishes charging to find your word.

With a meter that starts at zero for each car, the count is the charger's own. A lifetime meter works too, but it is less certain: after an
interruption of more than ten minutes, or when it appears late, what it shows cannot be tied to this car, and offpeakev
rather buys too much. Without a meter it is an estimate from the power, or from
`power_kw` if there is no power reading either: the plan can then stop too early if the car charges slower than that. If no power reading has arrived for four minutes
the result is called a guess, with a warning. A meter that updates rarely is fine, but then up to one update's worth of energy
can be bought too much.

## OCPP 1.6J
**New. Tested with a simulated charger. Looking for the first person to confirm it on a real one.** For chargers whose settings let you enter your own OCPP server. Many chargers tied to a maker's or operator's cloud do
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

Pausing uses a charging profile with limit 0 and an end time `failsafe_minutes` (30) ahead, renewed while the pause
should last. A charger that follows the standard drops the profile at its end time, so a crash cannot leave it paused for
good. Smart charging profiles are an optional part of OCPP 1.6 and chargers differ, so test this on yours: pause, stop
the computer hard, and see that charging resumes. Other settings: `connector` (1), `stack_level` (0; raise it if your charger
ignores the pause), `id_tag`, `allowed_tags` (empty accepts every card), `timeout` (20 seconds).

The connection is not encrypted. Keep it on your home network, never open the port to the internet.

`offpeakev check` and `plan` do not wait for an OCPP charger to call in, so they report it as not connected. Use `run`
and look at `offpeakev status`.
