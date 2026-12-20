# Keep it running

offpeakev has to be running to plan your charging, so put it on something that is always on: a Raspberry Pi, a home
server, the computer that runs Home Assistant. A laptop that sleeps is a poor choice: while it sleeps nothing is
planned, and your car simply charges as if offpeakev were not there.

## Home Assistant app
The shortest way if your Home Assistant has an app store: [the guide](../homeassistant-app/DOCS.md). Home Assistant then starts it,
updates it and shows its page. Nothing below is needed. It works with chargers that Home Assistant can switch, not with OCPP.

## Docker
In your clone:
```bash
mkdir -p data
printf "PUID=$(id -u)\nPGID=$(id -g)\n" > .env                      # your own user, so it can write in data/
docker compose run --rm offpeakev init                        # a simulated setup that is safe to run
docker compose up -d
docker compose logs -f
```
Your settings and its memory are in `data/`. Tokens go in `.env`, such as `HA_TOKEN=...`. To see the dashboard, add
`host = "0.0.0.0"` under `[dashboard]` in `data/config.toml`, then `docker compose restart`. After a change in `.env`, run `docker compose up -d`
instead. Inside a container names ending in `.local` usually do not work: write the IP address of Home Assistant in `url`. After `git pull`, update with
`docker compose up -d --build`. The other commands work inside it: `docker compose exec offpeakev offpeakev plan`.

## The dashboard
```toml
[dashboard]
enabled = true
```
Then open <http://localhost:8321>. It only shows, it cannot change anything, and it loads nothing from the internet.

To see it on your phone, set `host = "0.0.0.0"` (with Docker also change the `ports` line in `compose.yaml`) and open
`http://<address of this computer>:8321`. In the share menu, **Add to Home Screen** gives it an icon. If you reach it by a name of your
own, or this is Docker and you use the name of the computer, list it: `allowed_names = ["pi.home", "raspberrypi.local"]`.

There is no password: everyone on your home network can then see when you charge and what your trips are called. Never open
this port to the internet.

## Linux with systemd
Put your tokens in `~/.config/offpeakev/env` (one `NAME=value` per line, then `chmod 600` it). The service files expect
your clone in `~/offpeakev`; edit the path in them if it is elsewhere.

```bash
mkdir -p ~/.config/systemd/user
cp contrib/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now offpeakev.service offpeakev-watch.timer
loginctl enable-linger        # keeps it running when you are not logged in
journalctl --user -u offpeakev -f
```

## What happens when it stops
| | The charger |
|---|---|
| You stop it normally | is asked to resume; if it ignores that, the pause runs out as in the next row |
| It crashes, is killed, or the computer loses power | resumes when the pause runs out: after 30 minutes, or what you set with `watchdog_minutes` or `failsafe_minutes`. OCPP: the pause has an end time, which the charger must respect. Home Assistant: the [watchdog timer](CHARGERS.md#2-the-watchdog) |
| It cannot read the charger, or does not understand its state | the same: the pause is not renewed and runs out |
| It starts again | it reads what it saved, checks the charger, and continues: energy already delivered still counts. After more than ten minutes it cannot know whether the car was driven. Then only what the charger's session meter shows counts. With a lifetime meter or no meter it starts from zero: rather too much than too little |

This is built so that a fault costs you a bad price, not an empty car. It still depends on your charger obeying, and
with Home Assistant on the watchdog automation being there and switched on. So test it once yourself: wait until the charger is
paused, pull the plug of the computer, and see that charging resumes.

## Know that it stopped
A program cannot tell you that it has died, so something else must. `offpeakev-watch.timer` above runs
`offpeakev status --check --notify` every 30 minutes, which messages your phone if the last update is more than five
minutes old, or if there is none at all. If the whole computer may die, let another machine do the watching: the watchdog in Home Assistant can
send you a message too, add a notify action to it.

`status --check` exits with 2 when stale and 1 when there is a critical warning, for any other monitor. With `--alive` only stale counts.

## Files
`status.json` in the state directory holds the plan, goals and warnings, for your own dashboards. `history.json` is for the
built-in one. `state.json` is its memory.
Deleting it is safe while the charger is not paused; goals are then counted from zero.
