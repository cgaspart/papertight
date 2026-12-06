# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in papertight, please do not open a public GitHub issue.

Instead, report it privately using [GitHub Security Advisories](https://github.com/cgaspart/papertight/security/advisories/new) on this repository.

Please include:

- A clear description of the issue and potential impact.
- Steps to reproduce or a minimal proof of concept.
- Affected files, endpoints, or configuration flags.

We will acknowledge your report promptly and coordinate a fix before public disclosure.

## Hardening Notes for Self-Hosters

- Set unique random values for `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, and `AGENT_DB_PASSWORD` before setting `PUBLIC_HOSTS`. The app refuses to boot on default database credentials once `PUBLIC_HOSTS` is configured.
- Keep `ALLOW_SIGNUPS=off` (default) for private installations so only admins can invite new users.
- Keep `DEMO_TELEMETRY=off` (default) unless debugging, and keep `TELEMETRY_FULL_TEAMS` empty on multi-team instances.
- Always run papertight behind HTTPS when exposed outside localhost and set `FORWARDED_ALLOW_IPS` to your reverse proxy IP/CIDR.
