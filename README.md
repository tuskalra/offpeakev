# offpeakev

**Charge any plug-in car in the cheapest electricity hours. No car login needed.**

offpeakev watches your *charger*, not your car. It looks up tomorrow's hourly prices, picks the cheapest ones that
still get you ready on time, and pauses and resumes the charger. When the car stops drawing current, it knows the car
is full. Works for electric cars and plug-in hybrids alike.

![A night of charging: the evening peak is skipped, the cheap night hours are used](docs/img/night.svg)

## Try it in two minutes, without a charger

You need Python 3.11 or newer and git. Nothing to sign up for, and the core installs no other packages.

```bash
git clone https://github.com/tuskalra/offpeakev
cd offpeakev
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/offpeakev demo
```

The demo plays one night with a pretend car and a pretend charger. It runs the same code that drives a real charger.
The sample prices are made up and have a big day/night gap. To see what last night would really have been in Sweden:

```bash
.venv/bin/offpeakev demo --live-prices SE3
```

Expect honest numbers: on a flat-price night the saving can be a few percent, on a spiky one it can be half the bill.

## What it does that others may not

- **Calendar trips.** Put `offpeakev: 40 kWh` in a calendar event. The energy is bought in the cheapest hours before
  you leave.
- **No car account.** "Full" comes from the charger. A battery % from Home Assistant is optional.
- **It tells you when something is wrong.** A deadline at risk, a missing price, a charger that ignores commands: each
  is a clear warning in the log, in `status.json` and, if you like, on your phone through [ntfy](https://ntfy.sh).
- **It explains itself.** `offpeakev plan` prints the hours it will use, the price of each, and why it is waiting now.

If you want solar surplus, many chargers supported out of the box, or a full energy dashboard, use
[evcc](https://evcc.io). If you live in Home Assistant and have a battery % sensor, look at
[EV Smart Charging](https://github.com/jonasbkarlsson/ev_smart_charging). Both are good and more mature than this.

## What works today

| | Status |
|---|---|
| Simulated charger | Works, for trying and testing |
| Any charger in **Home Assistant** (a switch or a current limit, plus a state sensor) | Tested against a local test server that follows the documented REST API. **Not yet confirmed on a physical charger** |
| **OCPP 1.6J** charger that can be pointed at your own server | Tested with a simulated charge point over a real connection. **Not yet confirmed on a physical charger** |
| Prices: Sweden SE1-SE4 ([elprisetjustnu.se](https://www.elprisetjustnu.se)), Germany and Austria ([aWATTar](https://www.awattar.de)) | Checked against the live services |
| Prices: most of Europe through [ENTSO-E](https://transparency.entsoe.eu) with your own token | Experimental, not yet checked against the live service |

This is version 0.1. If you try it on real hardware, please tell us how it went with the
**Charger report** issue form. A report that something failed is as useful as one that it worked.

## Use it with your charger

```bash
.venv/bin/offpeakev init      # writes ~/.config/offpeakev/config.toml, a simulated setup that is safe to run
.venv/bin/offpeakev check     # tests the config, prices, charger and calendar
.venv/bin/offpeakev plan      # shows what it would do now, sends no commands
.venv/bin/offpeakev run       # takes control
```

1. Set up your charger: [docs/CHARGERS.md](docs/CHARGERS.md).
2. Set your times, kWh and price zone: [docs/CONFIG.md](docs/CONFIG.md).
3. Keep it running and know when it stops: [docs/RUNNING.md](docs/RUNNING.md).

Want to override it? `offpeakev boost --hours 2` charges now, `offpeakev hold --hours 6` pauses, `offpeakev release`
clears both. A charge you start yourself in the charger's app is left alone for up to six hours.

## When things go wrong

| Situation | What it does |
|---|---|
| Prices unavailable | Charges now and warns. Change with `on_no_prices = "wait"` |
| Tomorrow's prices not published yet | Plans with the same hours a day earlier, marks them as estimates, replans when the real ones arrive |
| Charger unreachable or in a state it does not know | Sends nothing, warns, keeps trying |
| Not enough time before a deadline | Warns at once and charges as much as it can |
| Price above your cap but a trip depends on it | Buys it and warns. Optional top-ups respect the cap |
| Charger accepts a command but nothing happens | Retries and warns |
| offpeakev is stopped normally | Lets the charger charge normally again |
| offpeakev crashes while the charger is paused | OCPP: the pause expires after 30 minutes. Home Assistant: **the charger stays paused**, so add the watchdog in [docs/RUNNING.md](docs/RUNNING.md) |

## Safety and privacy

offpeakev only asks the charger to pause or resume. Electrical safety stays with the charger and the car. It sends no
telemetry and talks only to the services you configure. Tokens are read from environment variables, never from the
config file. Details: [SECURITY.md](SECURITY.md) and [docs/SECURITY-REVIEW.md](docs/SECURITY-REVIEW.md).

## Roadmap, if people want it

A Home Assistant integration installable from HACS, recurring calendar events, more price zones. Not planned: vehicle
to grid, or chargers whose makers forbid third-party control.

## Contributing, credits, licence

[CONTRIBUTING.md](CONTRIBUTING.md) explains how to help. [docs/PRIOR-ART.md](docs/PRIOR-ART.md) credits the projects
we learned from; no code was copied. Swedish prices come from [Elpriset just nu.se](https://www.elprisetjustnu.se).
MIT licence. Product names belong to their owners; offpeakev is not affiliated with any of them.
