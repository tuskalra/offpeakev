# offpeakev

[![tests](https://github.com/tuskalra/offpeakev/actions/workflows/ci.yml/badge.svg)](https://github.com/tuskalra/offpeakev/actions)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![MIT licence](https://img.shields.io/badge/licence-MIT-green)](LICENSE)

**Charge your electric car or plug-in hybrid in the cheapest hours, from a charger you control. No car login.**

offpeakev watches your *charger*, not your car. It looks up the electricity prices, picks the cheapest hours that still
get you ready on time, and pauses and resumes the charger. When the car stops drawing current, it stops buying.

[![The dashboard playing a simulated night: a street of houses, each as tall as the electricity price at that time. A small car drives through the night, and the low houses light up while it charges.](docs/img/dashboard.gif)](https://tuskalra.github.io/offpeakev/)
*The built-in dashboard playing a simulated night with made-up prices. The taller the house, the higher the price.*

> **Version 0.1. Tested on one real charger and car** (a Zaptec Pro, through Home Assistant) **for about an hour.** It started,
> paused, started again, and the car still charged after offpeakev was killed on purpose. Trying the demo is safe.
> Your charger may behave differently, so stay at home the first nights. [What was tested](docs/CHARGERS.md#tested-chargers)

## Try it now, without a charger

One line, runs the demo without installing offpeakev (needs git and [uv](https://docs.astral.sh/uv/getting-started/installation/)):
```bash
uvx --from git+https://github.com/tuskalra/offpeakev offpeakev demo --show
```
Or just **[watch a night in your browser](https://tuskalra.github.io/offpeakev/)**, nothing to install.

### Use Home Assistant? Install it there

If your Home Assistant has an app store (Home Assistant OS has), add this repository and install **offpeakev**:

[![Add the repository to my Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Ftuskalra%2Foffpeakev)

You choose your charger, your price area and a time. It makes its own safety timer and automation.
[Guide](homeassistant-app/DOCS.md). The rest of this page is for installing it on a computer of your own.

### Or install it

You need git and Python 3.11 or newer (`python3 --version` tells you, `py --version` on Windows;
[python.org](https://www.python.org/downloads/) has it). No account, no charger. It is not on PyPI, so install it from
this folder. Installing needs the internet, the demo does not.

macOS and Linux:
```bash
git clone https://github.com/tuskalra/offpeakev
cd offpeakev
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/offpeakev demo
```

Windows (PowerShell):
```powershell
git clone https://github.com/tuskalra/offpeakev
cd offpeakev
py -m venv .venv
.venv\Scripts\pip install .
.venv\Scripts\offpeakev demo
```

The demo plays one night in a second. The planner and controller are the real ones; the charger, the car and the prices
are pretend. It ends like this:

```text
Sat 18:00  STOP  waiting for a cheaper hour, next at Sun 00:45 (0.74)  (battery 30%)
Sun 00:45  START cheap hour: 0.74 SEK/kWh  (battery 30%)
...
Delivered 25.0 kWh, battery now 72%.
Paid 17.47 kr (made-up sample prices); charging right at plug-in would have cost 43.38 (60% less).
```

More to try:
```bash
.venv/bin/offpeakev demo --show                       # watch the night as a picture in your browser
.venv/bin/offpeakev demo --trip 40                    # a calendar event asks for 40 kWh by tomorrow morning
.venv/bin/offpeakev demo --trip 40 --plug-in 03:00   # home late, too little time: see the warning
.venv/bin/offpeakev demo --live-prices SE3            # last night's real market prices in Sweden (SE1 to SE4)
```

What you would save depends entirely on how much your prices differ between hours, and on your fees and taxes. If your
price is the same all day, offpeakev saves you nothing.

## Why try it

- **Calendar trips.** Write `offpeakev: 40 kWh` in a calendar event. The energy is bought in the cheapest hours before
  you leave. Single events only: a repeating event is skipped, with a warning.
  [How it works](docs/CONFIG.md#trip-and-calendar).
- **No car account.** It only needs the charger. A battery % from Home Assistant is optional.
- **It tells you when something is wrong**: too little time before you leave, missing prices, a charger that ignores
  commands, a car that does not wake up. In the log, in `status.json` and on your phone through
  [ntfy](https://ntfy.sh) if you set it up.
- **You can see it.** A [dashboard](docs/RUNNING.md#the-dashboard) for phone, tablet and computer: the prices as a street of
  houses, what is planned, what was charged, and what charging straight away would have cost.
- **It explains itself.** `offpeakev plan` prints the hours it will use, their price, and why it is waiting now.

Cheap-hour charging itself is not new. [evcc](https://evcc.io) plans charging before a departure time too, supports very
many chargers and adds solar. [EV Smart Charging](https://github.com/jonasbkarlsson/ev_smart_charging) does it inside
Home Assistant from a battery % sensor. Both are more mature; if one fits you, use it.
[More about other projects](docs/PRIOR-ART.md).

## What works today

| | Status |
|---|---|
| Simulated charger | Works, for trying and testing |
| A charger that **Home Assistant** can switch on and off (or set the current of) and whose state it shows | **Tested on one real charger**, a Zaptec Pro. [Details](docs/CHARGERS.md#tested-chargers) |
| **OCPP 1.6J** charger that can be pointed at your own server | New. Tested with a simulated charger. **Looking for the first person to [confirm it on a real one](https://github.com/tuskalra/offpeakev/issues/new?template=charger_report.yml)** |
| Prices: Sweden SE1-SE4 ([elprisetjustnu.se](https://www.elprisetjustnu.se)), Germany and Austria ([aWATTar](https://www.awattar.de)) | Checked against the live services on 19 December 2026 |
| Prices: other European zones through [ENTSO-E](https://transparency.entsoe.eu) with your own token | Experimental, not yet checked against the live service |

These are wholesale market prices. Useful if your contract follows them hour by hour; you can add your fees and tax.

The automated tests include random small plans compared with every possible plan, whole simulated nights with faults, and
a test for every bug found so far. They are evidence about the software, not about your charger. If you try it on real
hardware, please tell us how it went with the **Charger report** issue form. A failure is as useful as a success.

## Use it with your charger

```bash
.venv/bin/offpeakev init      # writes ~/.config/offpeakev/config.toml: a simulated setup that is safe to run
.venv/bin/offpeakev check     # tests the config, prices, charger and calendar
.venv/bin/offpeakev plan      # shows what it would do now, sends no commands
.venv/bin/offpeakev run       # does it (with the pretend charger, until you set up yours)
```

1. Set up your charger: [docs/CHARGERS.md](docs/CHARGERS.md). For Home Assistant that includes a small watchdog:
   a timer, without which offpeakev refuses to start, and an automation that you have to test yourself.
2. Set your times, kWh and price zone: [docs/CONFIG.md](docs/CONFIG.md).
3. Keep it running, with Docker or systemd, and know when it stops: [docs/RUNNING.md](docs/RUNNING.md).

**You stay in charge.** `offpeakev boost --hours 2` charges now, `hold --hours 6` pauses, `release` clears both. A charge
you start yourself in the charger's app is left alone until it stops, for at most six hours (`manual_max_hours`).
To go back to normal, stop offpeakev: it asks the charger to resume, and your charger works as before.

## When things go wrong

The rule: rather charge at a bad price than leave you with an empty car, and say so when something is wrong. It is
software that depends on your charger obeying, so look at the first nights and set up [messages](docs/CONFIG.md#notify-optional).

| Situation | What it does |
|---|---|
| offpeakev crashes or loses power while the charger is paused | The pause is made to run out by itself, after 30 minutes unless you change that. With Home Assistant an automation you add does this. [How, and how to test it on yours](docs/RUNNING.md#what-happens-when-it-stops) |
| offpeakev is stopped normally | Asks the charger to resume. If that is ignored, the pause runs out as above |
| offpeakev starts again | Continues where it was. Energy already delivered still counts, unless the car may have been driven meanwhile |
| Charger unreachable, faulty, or in a state it does not know | Sends nothing and warns. A pause already sent runs out |
| Prices unavailable | Charges now and warns, whatever your price cap. Change with `on_no_prices = "wait"` |
| Tomorrow's prices not published yet | Uses the same hours a day earlier, marked as estimates, until the real ones arrive. They can be wrong, most of all around weekends |
| Not enough time before a deadline | Warns at once and charges as much as it can |
| Price above your cap but a trip depends on it | Buys it and warns. Daily top-ups respect the cap |
| Car stops drawing before the goal | Cannot know why: full, its own limit, or its own timer. Stops buying, shows what is missing, and continues if the car draws again |
| Car does not start after a pause | Pauses and resumes once more, then warns |
| Charger accepts a command but nothing happens | Retries and warns |
| Repeating or mistyped calendar event | Skipped, with a warning |

### Known limits
- What the car received is only as certain as the charger's readings. When they are late, missing or ambiguous, offpeakev
  counts less rather than more, so it sometimes buys more than you asked for. If it has to guess, it says so.
- Two cars swapped between two looks (once a minute) are told apart only with OCPP or a session energy meter.
- One physical charger has been tried so far. Everything else has run against simulated chargers and a real Home Assistant.

## Safety and privacy

offpeakev only asks the charger to pause or resume. Electrical safety stays with the charger and the car. It sends no
telemetry and talks only to the services you configure. Tokens are read from environment variables, never from the
config file. Details: [SECURITY.md](SECURITY.md) and [docs/SECURITY-REVIEW.md](docs/SECURITY-REVIEW.md).

## Roadmap, if people want it

Repeating calendar events, more price zones, a version for Home Assistant without an app store. Not planned: vehicle to
grid, or chargers whose makers forbid third-party control.

## How it was made

Most of the code, tests and docs were written with an AI coding assistant, Claude Code, for a problem the owner has at home. That is why
there are so many tests, and why it was tried on a real charger before it was published. Judge it by those.

## Contributing, credits, licence

[CONTRIBUTING.md](CONTRIBUTING.md) explains how to help, [MAINTAINING.md](MAINTAINING.md) what you can expect back. Swedish prices come from
[Elpriset just nu.se](https://www.elprisetjustnu.se). No code was copied from other projects.
MIT licence. Product names belong to their owners; offpeakev is not affiliated with any of them.
