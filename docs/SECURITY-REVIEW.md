# Dependency security review

On macOS and Linux the core installs **no other packages**. Windows has no time zone data of its own, so there the
standard `tzdata` package is added. Everything else below is optional or for developers.
Checked 19 Dec 2026 on PyPI and GitHub (read as text; PyPI lists no known vulnerability for any version named here).

| Package | Version | Licence | Used for | Verdict |
|---|---|---|---|---|
| ocpp (mobilityhouse/ocpp) | 2.2.0, wheel sha256 `af7c0c0c…f1997` | MIT | optional extra `ocpp` | OK. Since 2019. No network code, subprocess, eval or pickle in the wheel; it only encodes and validates messages. |
| websockets | 17.4, wheel sha256 `c6bd2c97…e7f9e9` | BSD-3-Clause | optional extra `ocpp` | OK. Since 2013. `subprocess` appears only in version.py (asks git for a dev version number). No telemetry. |
| jsonschema, attrs, referencing, rpds-py, jsonschema-specifications, typing-extensions | current | MIT / PSF-2.0 | pulled in by ocpp | OK. Standard, widely used. rpds-py is compiled Rust; installed from the official wheel. |
| tzdata (python/tzdata) | 2026.6, wheel sha256 `0a10eec6…0b4aec` | Apache-2.0 | Windows only | OK. Kept by the Python project itself. Only data files: every `.py` file in the wheel is a version number or empty. |
| pytest, pluggy, iniconfig, packaging, Pygments | current | MIT / BSD / Apache | developers only | OK |
| ruff | 0.17.8 | MIT | developers only | OK. Compiled binary from the official wheel, no telemetry setting used. |

Note on order: pytest and ruff were installed in the project's own virtual environment shortly before this review was
written; ocpp and websockets were reviewed first.

## How offpeakev itself behaves
- Contacts only: the price service you choose, your Home Assistant, your calendar URL, your ntfy URL. No telemetry.
- Secrets are read from environment variables named in the config, never from the config file, never logged.
- https only, except hosts you explicitly configure for Home Assistant (local http) or `allow_http`. Over http the token is readable for anyone on that network.
- Redirects to another origin are refused, so a token cannot be forwarded elsewhere. Responses are size-limited.
- The OCPP server listens on 127.0.0.1 unless you change it. It speaks plain WebSocket: keep it on your home network.
