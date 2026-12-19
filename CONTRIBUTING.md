# Contributing

Thank you. The most useful contribution right now is a **charger report**: did it work with yours? Use the issue form.

## Code
```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,ocpp]"
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```
- Open an issue before anything large, so nobody works in vain.
- Every fix comes with a test that fails without it. `tests/test_awkward_nights.py` has many
  examples that replay a whole night in a second.
- Changed the dashboard? Remake the online demo: `offpeakev demo --trip 40 --html docs/index.html`.
- The core stays free of dependencies. Optional adapters may need one; say in the pull request why, and its licence.
- When something is unknown, do nothing harmful and warn. Never guess.

## A new price feed
One file in `src/offpeakev/prices/` with a `fetch(now)` that returns slots for today and, if published, tomorrow. Say in
the file where the data comes from and what its terms allow.

## A new charger
One file in `src/offpeakev/chargers/` with `state()`, `start()`, `stop()` and `close()`. Only official or openly
documented interfaces, please: no reverse-engineered or forbidden ones. The one rule that matters most: **a pause must
run out by itself** if offpeakev stops renewing it. See `pause_lapse` and `keep_paused` in `chargers/base.py`.

Contributions are accepted under the MIT licence.
