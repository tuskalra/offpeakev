# Security

Please report security problems privately: **Security** tab, **Report a vulnerability**. Do not open a public issue.
You will get an answer as soon as a maintainer sees it; this is a spare-time project. Only the newest version is fixed.

Good to know:
- offpeakev can pause and resume your charger. It cannot change electrical protection.
- Tokens come from environment variables and are never logged. Remove your Home Assistant address, calendar link and
  ntfy topic before you share a config file.
- The dashboard (`offpeakev init` turns it on) is read-only, has no password, and listens on your own computer only
  unless you change that. It shows when you charge and the titles of your trips. It refuses host names it does not know, so another
  website cannot read it through your browser.
- The optional OCPP server is unencrypted and meant for a home network. Do not expose it to the internet.

How we review dependencies: [docs/SECURITY-REVIEW.md](docs/SECURITY-REVIEW.md).
