# How this project is looked after

A spare-time project with one owner, who uses an AI assistant to read reports, write fixes and draft answers. The owner decides.

**What comes first**
1. A car that was not charged, or a charger left paused. Everything else waits.
2. Security reports, sent [privately](SECURITY.md).
3. Charger reports, good or bad. Each one updates the [list of tested chargers](docs/CHARGERS.md#tested-chargers).
4. Wrong prices or plans, then everything else.

**Promises**
- Every fix comes with a test that fails without it.
- A release only when every check is green. What changed is in [CHANGELOG.md](CHANGELOG.md), and what could break your setup comes first.
- Until version 1.0 a setting may change name. The old name then gives a clear error, never a silent surprise.
- "Works" means someone ran it. What was only simulated is called simulated.
- If nobody can look after it any more, the README will say so.

**What will be turned down, kindly**
- Anything that can leave a car empty without a warning
- Chargers whose makers forbid third-party control, and interfaces that were reverse engineered
- Telemetry, accounts, or a cloud service of our own
