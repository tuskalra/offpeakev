# Keep it running

## Linux with systemd
Put your tokens in `~/.config/offpeakev/env` (one `NAME=value` per line, then `chmod 600` it) and create
`~/.config/systemd/user/offpeakev.service`, with the path to where you cloned it:

```ini
[Unit]
Description=offpeakev

[Service]
ExecStart=%h/offpeakev/.venv/bin/offpeakev run
EnvironmentFile=-%h/.config/offpeakev/env
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```
```bash
systemctl --user enable --now offpeakev
loginctl enable-linger        # keeps it running when you are not logged in
journalctl --user -u offpeakev -f
```

## Know when it stops
A program cannot warn you that it has died. `offpeakev status --check` exits with 2 if the last update is more than
five minutes old and 1 if there is a critical warning, so any monitor can watch it.

## Watchdog for Home Assistant
If offpeakev or its computer dies while the charger is paused, the charger stays paused. This automation in Home
Assistant switches charging back on in time, whatever happened. Pick an hour that leaves enough time to charge:

```yaml
alias: Charger watchdog
triggers:
  - trigger: time
    at: "04:00:00"
conditions:
  - condition: state
    entity_id: switch.my_charger_charging
    state: "off"
    for: "12:00:00"
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.my_charger_charging
```
Twelve hours without a single resume is unusual. If offpeakev is alive and did it on purpose, it treats this as a
charge you started yourself.

## Files
`status.json` in the state directory holds the plan, goals and warnings, for dashboards. `state.json` is its memory;
deleting it is safe, goals are then counted from zero.
