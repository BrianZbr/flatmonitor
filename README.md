# FlatMonitor

> **Beta**: This software is in beta. Behavior, configuration, and output formats may change without notice. Use at your own risk.

A lightweight HTTP monitoring tool that performs health checks and generates a static HTML dashboard.

## Features

- **HTTP Health Checks**: Monitor websites and APIs with configurable intervals
- **Static HTML Dashboard**: Fast, self-contained dashboard that can be hosted on any static server (Nginx, S3, etc.)
- **Concurrent Execution**: Queue-based worker pool for efficient parallel checks
- **Smart Classification**: Distinguishes between UP, DOWN, TIMEOUT, and PROTECTED states
- **Content Verification**: Primary status check based on expected content in response body
- **Protection Detection**: Auto-detects protection type (DDoS-Guard, Cloudflare, AWS WAF, reCAPTCHA, hCaptcha)
- **CSV Storage**: Append-only logs with automatic daily rotation and retention
- **Real-time Dashboard**: 4-hour rolling display with configurable buckets
- **CSV Archiving**: Unlimited daily archives with configurable retention (default: 7 days)

## Quick Start

```bash
# Clone and setup
git clone <repository-url> && cd flatmonitor
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Configure
cp config/domains.yaml.example config/domains.yaml
# Edit config/domains.yaml with your URLs

# Run
python -m app.main

# Run every configured check once, rebuild the dashboard, and exit
python -m app.main --once

# View dashboard at public/index.html
python -m http.server 8080 --directory public/
```

## Run-Once Mode

`python -m app.main --once` checks every configured domain exactly once,
regardless of each domain's `interval_seconds`, writes the results, forces a
full dashboard render (bypassing the `build_interval_seconds` rebuild
throttle), and exits. The health server and heartbeat pinger are not started.

### Running from cron

`--once` works well under cron or a systemd timer, regenerating the static
dashboard on each run:

```cron
*/5 * * * * cd /path/to/flatmonitor && .venv/bin/python -m app.main --once
```

Keep the `data/` directory persistent between runs. Status classification
needs a few checks of history per domain, so on a cold start the dashboard
shows COLLECTING/UNKNOWN until roughly three runs have accumulated. If each
run starts with an empty `data/` (for example in an ephemeral container), it
will never get past that state.

Exit codes:

- `0` — all checks completed and the dashboard was written, even if some
  domains are DOWN, TIMEOUT, or DEGRADED.
- `1` — configuration or internal error (for example a missing/invalid config
  file, a failed log write, a timeout waiting for results, or a render error).

## Documentation

- **[Quick Start](docs/quickstart.md)** - Installation, first config, and discovery tool
- **[Configuration](docs/configuration.md)** - Full `domains.yaml` reference and dashboard customization
- **[Deployment](docs/deployment.md)** - Docker, systemd, Nginx, and cloud storage (R2/S3)
- **[Architecture](docs/architecture.md)** - Design decisions, data models, and system overview

## Project Structure

```
flatmonitor/
├── app/              # Core application (models, runner, storage, etc.)
├── tests/            # Unit tests
├── config/           # Configuration directory
├── data/             # CSV logs, archives, cert metadata
├── public/           # Generated dashboard
├── templates/        # Jinja2 templates
├── docs/             # Documentation
└── scripts/          # Utility scripts
```

## Testing

```bash
python -m pytest              # Run all tests
python -m pytest -v         # Verbose output
```

## License

MIT License - see [LICENSE](LICENSE) file
