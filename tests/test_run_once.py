"""Unit tests for the --once run-once mode."""

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from app.main import FlatMonitor, parse_args, main
from app.models import DomainStatus, Result


def _write_config(tmp_path: Path) -> Path:
    config = tmp_path / "domains.yaml"
    public_dir = tmp_path / "public"
    config.write_text(
        f"""settings:
  storage:
    type: filesystem
    filesystem:
      output_dir: "{public_dir}"
  dashboard:
    build_interval_seconds: 3600
  health:
    heartbeat_url: "https://heartbeat.example.invalid/ping"
    heartbeat_interval_seconds: 60

domains:
  - id: alpha.one
    url: https://alpha.example.invalid/one
    interval_seconds: 3600
    timeout: 5
  - id: beta.two
    url: https://beta.example.invalid/two
    interval_seconds: 10
    timeout: 5
"""
    )
    return config


class TestArgumentParsing:
    def test_default_is_daemon_mode(self):
        args = parse_args([])
        assert args.once is False

    def test_once_flag_enabled(self):
        args = parse_args(["--once"])
        assert args.once is True

    def test_unknown_flag_exits(self):
        with pytest.raises(SystemExit) as exc:
            parse_args(["--bogus"])
        assert exc.value.code != 0


class _FakeRunner:
    checked = []
    statuses = {}

    def __init__(self, data_dir="data"):
        self.data_dir = data_dir

    def check(self, domain):
        _FakeRunner.checked.append(domain.id)
        status = _FakeRunner.statuses.get(domain.id, DomainStatus.UP)
        return Result.create(
            domain=domain,
            status=status,
            http_status=200 if status == DomainStatus.UP else 503,
            latency_ms=12,
        )

    def close(self):
        pass


class TestRunOnce:
    def setup_method(self):
        _FakeRunner.checked = []
        _FakeRunner.statuses = {}

    def test_checks_each_domain_once_and_renders_past_throttle(self, tmp_path):
        config = _write_config(tmp_path)
        monitor = FlatMonitor(
            config_path=str(config),
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "public"),
            worker_count=2,
            once=True,
        )

        with patch("app.main.Runner", _FakeRunner), \
             patch("app.main.HealthServer") as mock_health_server, \
             patch("app.main.HeartbeatPinger") as mock_pinger:
            monitor.start()

        # Every domain checked exactly once, regardless of interval.
        assert sorted(_FakeRunner.checked) == ["alpha.one", "beta.two"]
        assert len(_FakeRunner.checked) == 2

        # Dashboard rendered despite build_interval_seconds=3600 throttle.
        assert (tmp_path / "public" / "index.html").exists()

        # Long-running services were not started.
        mock_health_server.assert_not_called()
        mock_pinger.assert_not_called()
        assert monitor.health_server is None
        assert monitor._heartbeat_pinger is None

    def test_exit_zero_even_when_domains_down(self, tmp_path, monkeypatch):
        config = _write_config(tmp_path)
        _FakeRunner.statuses = {
            "alpha.one": DomainStatus.DOWN,
            "beta.two": DomainStatus.UP,
        }
        monkeypatch.setenv("FLATMONITOR_CONFIG", str(config))
        monkeypatch.setenv("FLATMONITOR_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("FLATMONITOR_OUTPUT_DIR", str(tmp_path / "public"))
        monkeypatch.setenv("FLATMONITOR_WORKERS", "2")

        with patch("app.main.Runner", _FakeRunner):
            code = main(["--once"])

        assert code == 0
        assert sorted(_FakeRunner.checked) == ["alpha.one", "beta.two"]
        assert (tmp_path / "public" / "index.html").exists()

    def test_config_error_returns_nonzero(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FLATMONITOR_CONFIG", str(tmp_path / "missing.yaml"))
        monkeypatch.setenv("FLATMONITOR_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("FLATMONITOR_OUTPUT_DIR", str(tmp_path / "public"))

        assert main(["--once"]) == 1
        assert not (tmp_path / "public" / "index.html").exists()

    def test_cli_once_against_local_mock_server(self, tmp_path):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"<html><body>mock ok</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = tmp_path / "domains.yaml"
            public_dir = tmp_path / "public"
            config.write_text(
                f"""settings:
  storage:
    type: filesystem
    filesystem:
      output_dir: "{public_dir}"
  dashboard:
    build_interval_seconds: 3600

domains:
  - id: mock.site
    url: http://127.0.0.1:{port}/
    expect:
      body_contains: "mock ok"
    timeout: 5
"""
            )
            env = os.environ.copy()
            env["FLATMONITOR_CONFIG"] = str(config)
            env["FLATMONITOR_DATA_DIR"] = str(tmp_path / "data")
            env["FLATMONITOR_OUTPUT_DIR"] = str(tmp_path / "public")
            env["FLATMONITOR_WORKERS"] = "2"

            result = subprocess.run(
                [sys.executable, "-m", "app.main", "--once"],
                cwd=Path(__file__).resolve().parents[1],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert result.returncode == 0, result.stderr
        assert (tmp_path / "public" / "index.html").exists()
        logs = list((tmp_path / "data" / "live").rglob("*.log"))
        assert logs, "expected a live check log to be written"
        assert "UP" in logs[0].read_text()
