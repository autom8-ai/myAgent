# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub security advisories: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue for a security problem. Include what you found, how to reproduce it, and the version or commit.

## Deployment notes

- The agent is meant for trusted LAN use. By default the API binds to `127.0.0.1`. Set `ADK_API_TOKEN` before binding it to a network, and do not expose it to the internet.
- The webhook token (`ADK_TRIGGER_API_TOKEN`) is owner-level: whoever holds it can make the agent act with all of its configured tools and credentials. Treat it like a password.
- Keep secrets in `.env` (mode 600), never in `config/` files or the repository.

See [docs/architecture.md](docs/architecture.md) for the security model.
