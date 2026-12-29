"""
FlatMonitor - Main Orchestrator

Manages queues and the main loop for the monitoring system.
"""

import argparse
import math
import os
import time
import logging
import signal
import sys
import traceback
import mimetypes
import yaml
from datetime import datetime, timedelta
from dotenv import load_dotenv
from pathlib import Path
from queue import Queue, Empty
from threading import Thread, Lock
from typing import Optional

from app.models import DomainConfig, Result
from app.config import ConfigLoader, parse_site_configs
from app.scheduler import Scheduler
from app.runner import Runner
from app.storage import Storage, StorageResult
from app.aggregator import Aggregator
from app.renderer import Renderer
from app.storage_backends import create_storage_backend
from app.health import HealthServer, HealthChecker, HeartbeatPinger


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class FlatMonitor:
    """Main orchestrator for the monitoring system."""

    def __init__(self, config_path: str = "config/domains.yaml",
                 data_dir: str = "data", output_dir: str = "public",
                 worker_count: int = 10, rotation_interval: Optional[int] = None,
                 health_port: Optional[int] = None, once: bool = False):
        self.config_path = config_path
        self.data_dir = data_dir
        self.output_dir = output_dir
        self.worker_count = worker_count
        self._rotation_interval_param = rotation_interval  # Store constructor override
        self._health_port = health_port  # Store health port override
        self.once = once  # Run every configured domain once, render, and exit

        # Queues
        self.job_queue: Queue = Queue()
        self.results_queue: Queue = Queue()

        # Components
        self.config_loader: Optional[ConfigLoader] = None
        self.scheduler: Optional[Scheduler] = None
        self.storage: Optional[Storage] = None
        self.aggregator: Optional[Aggregator] = None
        self.renderer: Optional[Renderer] = None
        self.health_server: Optional[HealthServer] = None
        self.health_checker: Optional[HealthChecker] = None
        self._heartbeat_pinger: Optional[HeartbeatPinger] = None

        # Threading
        self.workers: list = []
        self.running = False
        self.worker_lock = Lock()

        # Rotation tracking
        self.last_rotation = time.time()
        self.rotation_interval = 86400  # Will be overridden by config or constructor param (default: daily)

        # Shutdown flag
        self.shutdown_requested = False

    def start(self) -> None:
        """Initialize and start the monitoring system."""
        logger.info("Starting FlatMonitor...")

        if not self.once:
            # Setup signal handlers
            signal.signal(signal.SIGINT, self._signal_handler)
            signal.signal(signal.SIGTERM, self._signal_handler)

        # Load configuration
        self._load_config()

        # Initialize health tracking (independent of the health HTTP port)
        self.health_checker = HealthChecker()

        if not self.once:
            # Start heartbeat pinger if configured - runs without the health port
            heartbeat_url = self.config_loader.health.heartbeat_url
            if heartbeat_url:
                self._heartbeat_pinger = HeartbeatPinger(
                    url=heartbeat_url,
                    interval=self.config_loader.health.heartbeat_interval_seconds,
                    health_checker=self.health_checker,
                )
                self._heartbeat_pinger.start()

            # Initialize health server (if port configured)
            health_port = self._health_port or self._get_health_port_from_env()
            if health_port:
                self.health_server = HealthServer(
                    port=health_port,
                    health_checker=self.health_checker,
                )
                self.health_server.start()

        # Initialize components
        self._initialize_components()

        if self.once:
            # Run-once mode: every domain exactly once, render, exit.
            self._run_once()
            return

        # Start worker threads
        self.running = True
        self._start_workers()

        # Run main loop
        self._main_loop()

    def _initialize_components(self) -> None:
        """Initialize storage, aggregation, rendering, and scheduling components."""
        self.storage = Storage(data_dir=self.data_dir, retention_days=self.config_loader.retention_days)
        self.aggregator = Aggregator(
            bucket_minutes=5,
            history_hours=4,
            data_dir=self.data_dir,
            collecting_min_checks=self.config_loader.health.collecting_min_checks,
        )

        # Create storage backend for dashboard output (R2, S3, or filesystem)
        storage_backend = create_storage_backend(self.config_loader.storage.__dict__)
        logger.info(f"Using storage backend: {self.config_loader.storage.type}")

        dashboard_config = {
            'title': self.config_loader.dashboard.title,
            'header_text': self.config_loader.dashboard.header_text,
            'announcement': self.config_loader.dashboard.announcement,
            'footer_links': self.config_loader.dashboard.footer_links,
            'favicon': self.config_loader.dashboard.favicon,
            'logo': self.config_loader.dashboard.logo,
            'header_hint': self.config_loader.dashboard.header_hint,
            'footer_explanation': self.config_loader.dashboard.footer_explanation,
            'build_interval_seconds': self.config_loader.dashboard.build_interval_seconds,
            'auto_refresh_seconds': self.config_loader.dashboard.auto_refresh_seconds,
            'instance_label': self.config_loader.dashboard.instance_label,
            'sort_by': self.config_loader.dashboard.sort_by,
            'static_files': self.config_loader.dashboard.static_files
        }
        self.renderer = Renderer(
            output_dir=self.output_dir,
            noindex=self.config_loader.noindex,
            dashboard_config=dashboard_config,
            storage_backend=storage_backend,
            site_configs={
                site_id: cfg.model_dump()
                for site_id, cfg in self.config_loader.site_configs.items()
            }
        )

        if not self.once:
            # Initialize scheduler with loaded domains
            self.scheduler = Scheduler(
                self.config_loader.domains,
                bucket_seconds=self.aggregator.bucket_minutes * 60,
            )

    def _get_health_port_from_env(self) -> Optional[int]:
        """Get health server port from environment variable."""
        try:
            port = os.environ.get('FLATMONITOR_HEALTH_PORT')
            if port:
                return int(port)
        except (ValueError, TypeError):
            pass
        return None

    def _load_config(self) -> None:
        """Load domain configuration."""
        self.config_loader = ConfigLoader(self.config_path)
        domains = self.config_loader.load()
        logger.info(f"Loaded {len(domains)} domains from configuration")
        
        # Use constructor override, or config value, or default (in that order)
        if self._rotation_interval_param is not None:
            self.rotation_interval = self._rotation_interval_param
            logger.info(f"Using constructor rotation_interval: {self.rotation_interval}s")
        else:
            self.rotation_interval = self.config_loader.rotation_interval
            logger.info(f"Using config rotation_interval: {self.rotation_interval}s")

    def _start_workers(self) -> None:
        """Start worker threads to process jobs."""
        for i in range(self.worker_count):
            worker = Thread(target=self._worker_loop, args=(i,), daemon=True)
            worker.start()
            self.workers.append(worker)

        logger.info(f"Started {self.worker_count} worker threads")

    def _worker_loop(self, worker_id: int) -> None:
        """Worker thread that pulls from job_queue and pushes to results_queue."""
        runner = Runner(data_dir=self.data_dir)
        logger.info(f"Worker {worker_id} started")

        while self.running:
            try:
                # Get job from queue with timeout
                domain = self.job_queue.get(timeout=1.0)

                # Execute check
                result = runner.check(domain)

                # Push to results queue
                self.results_queue.put(result)

                # Mark job as done
                self.job_queue.task_done()

            except Empty:
                # Queue timeout - normal behavior when no jobs pending
                pass
            except Exception as e:
                if self.running:
                    logger.error(f"Worker {worker_id} error: {e}")
                    logger.debug(f"Worker {worker_id} traceback: {traceback.format_exc()}")

        runner.close()
        logger.info(f"Worker {worker_id} stopped")

    def _main_loop(self) -> None:
        """Main loop that orchestrates the monitoring system."""
        logger.info("Main loop started")
        new_data = False

        while not self.shutdown_requested:
            try:
                # 1. Schedule checks
                jobs_added = self.scheduler.tick(self.job_queue)
                if jobs_added > 0:
                    logger.debug(f"Scheduled {jobs_added} jobs")

                # 2. Process results (Single-threaded writing)
                health_checker = self.health_checker
                while not self.results_queue.empty():
                    try:
                        result = self.results_queue.get(timeout=0.1)
                        self.storage.append_csv(result, health_checker=health_checker)
                        new_data = True
                        self.results_queue.task_done()
                    except Exception as e:
                        logger.error(f"Error processing result: {e}")

                # 3. Check if rotation is needed
                self._check_rotation()

                # 4. Aggregation & Rendering (Throttled)
                if new_data and self.renderer.should_rebuild():
                    self._rebuild_dashboard()
                    new_data = False

                # Sleep to prevent busy-waiting
                time.sleep(1)

            except Exception as e:
                logger.error(f"Main loop error: {e}")
                time.sleep(1)

        # Shutdown
        self._shutdown()

    def _run_once(self) -> None:
        """Check every configured domain exactly once, render, and return.

        Domains run concurrently through the existing worker pool (bounded by
        worker_count). Each domain gets exactly one job regardless of its
        configured interval. This method waits for every result, writes logs,
        and forces a full dashboard render past the rebuild throttle.
        """
        domains = self.config_loader.domains
        logger.info(f"Run-once mode: checking {len(domains)} domains once")

        self.running = True
        self._start_workers()
        try:
            for domain in domains:
                self.job_queue.put(domain)

            expected = len(domains)
            received = 0
            write_failures = 0
            deadline = time.monotonic() + self._once_wait_seconds(domains)

            while received < expected:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Run-once timed out waiting for results "
                        f"({received}/{expected} received)"
                    )
                try:
                    result = self.results_queue.get(timeout=min(1.0, remaining))
                except Empty:
                    continue
                status = self.storage.append_csv(result, health_checker=self.health_checker)
                if status == StorageResult.FAILURE:
                    write_failures += 1
                received += 1
                self.results_queue.task_done()
        finally:
            self.running = False
            for worker in self.workers:
                worker.join(timeout=5.0)
            self.workers = []

        if write_failures:
            raise RuntimeError(f"Failed to persist {write_failures} check result(s)")

        self._check_rotation()
        # Force a full render: bypass the main loop's should_rebuild throttle.
        self._rebuild_dashboard()

    def _once_wait_seconds(self, domains: list) -> float:
        """Upper bound on how long run-once waits for all checks to finish."""
        if not domains:
            return 30.0
        max_timeout = max(float(getattr(d, "timeout", 10) or 10) for d in domains)
        batches = math.ceil(len(domains) / max(1, self.worker_count))
        # Each check may take its HTTP timeout plus up to 10s for cert lookup.
        return batches * (max_timeout + 10.0) + 30.0

    def _rebuild_dashboard(self) -> None:
        """Aggregate logs, render the dashboard, and upload logs/assets."""
        logger.info("Rebuilding dashboard...")
        # Reload dashboard config to pick up changes without restart
        self._reload_dashboard_config()
        aggregated = self.aggregator.process_recent_data(
            self.storage,
            self.config_loader.get_sites()
        )
        self.renderer.build_static_site(aggregated)

        # Upload logs if enabled (for R2/S3 backends)
        if self.config_loader.storage.upload_logs:
            storage_backend = self.renderer.storage
            data_path = Path(self.data_dir)
            result = storage_backend.upload_logs(data_path)
            health_checker = self.health_checker
            if result['failed'] > 0:
                logger.warning(f"Log upload had {result['failed']} failures out of {result['total']} files")
                if health_checker:
                    health_checker.report_upload_failure(
                        f"{result['failed']} log upload failures"
                    )
            else:
                if result['uploaded'] == 0 and result['total'] > 0:
                    logger.warning(f"No logs uploaded (all {result['total']} files skipped or empty)")
                else:
                    logger.info(f"Log upload complete: {result['uploaded']} uploaded, {result['skipped']} skipped, {result['failed']} failed")
                if health_checker:
                    health_checker.report_upload_success()

        # Upload assets if using cloud storage (R2/S3 backends)
        if self.config_loader.storage.type in ('r2', 's3'):
            storage_backend = self.renderer.storage
            assets_path = Path(self.output_dir) / "assets"
            logger.info(f"Uploading assets from {assets_path} (exists: {assets_path.exists()})")
            storage_backend.upload_assets(assets_path)

            static_path = Path(self.output_dir) / "static"
            logger.info(f"Uploading static files from {static_path} (exists: {static_path.exists()})")
            storage_backend.upload_static(static_path)

            # Upload user-configured static files from public/ root
            self._upload_static_files(storage_backend)

        logger.info("Dashboard rebuilt")

    def _upload_static_files(self, storage_backend) -> None:
        """Upload user-configured static files (e.g., dmca.html) from public/ root."""
        for fname in self.config_loader.dashboard.static_files:
            fpath = Path(self.output_dir) / fname
            if not fpath.exists():
                logger.warning(f"Static file configured but not found: {fpath}")
                continue
            content = fpath.read_text(encoding='utf-8')
            if not content.strip():
                logger.warning(f"Static file is empty: {fpath}")
                continue
            content_type, _ = mimetypes.guess_type(str(fpath))
            if not content_type:
                content_type = "text/html"
            storage_backend.write_file(fname, content, content_type=content_type)
            logger.info(f"Static file uploaded: {fname}")

    def _reload_dashboard_config(self) -> None:
        """Reload dashboard config from YAML to pick up changes without restart.
        
        Only dashboard settings are reloaded (safe to change anytime).
        Domain and storage changes still require a restart.
        """
        try:
            if not Path(self.config_path).exists():
                logger.warning(f"Config file not found: {self.config_path}")
                return

            with open(self.config_path, "r") as f:
                config_data = yaml.safe_load(f) or {}

            settings = config_data.get('settings', {})
            dashboard_settings = settings.get('dashboard', {})

            # Update renderer's dashboard config with fresh values
            self.renderer.dashboard_config = {
                'title': dashboard_settings.get('title', self.config_loader.dashboard.title),
                'header_text': dashboard_settings.get('header_text', self.config_loader.dashboard.header_text),
                'announcement': dashboard_settings.get('announcement', self.config_loader.dashboard.announcement),
                'footer_links': dashboard_settings.get('footer_links', self.config_loader.dashboard.footer_links),
                'favicon': dashboard_settings.get('favicon', self.config_loader.dashboard.favicon),
                'logo': dashboard_settings.get('logo', self.config_loader.dashboard.logo),
                'sort_by': dashboard_settings.get('sort_by', self.config_loader.dashboard.sort_by),
                'header_hint': dashboard_settings.get('header_hint', self.config_loader.dashboard.header_hint),
                'footer_explanation': dashboard_settings.get('footer_explanation', self.config_loader.dashboard.footer_explanation),
                'build_interval_seconds': dashboard_settings.get('build_interval_seconds', self.config_loader.dashboard.build_interval_seconds),
                'auto_refresh_seconds': dashboard_settings.get('auto_refresh_seconds', self.config_loader.dashboard.auto_refresh_seconds),
                'instance_label': dashboard_settings.get('instance_label', self.config_loader.dashboard.instance_label),
                'static_files': dashboard_settings.get('static_files', self.config_loader.dashboard.static_files)
            }
            # Update rebuild throttle if changed
            self.renderer.min_build_interval = self.renderer.dashboard_config.get('build_interval_seconds', 30)

            # Site display metadata is safe to reload without restarting.
            self.renderer.site_configs = {
                site_id: cfg.model_dump()
                for site_id, cfg in parse_site_configs(config_data).items()
            }

            logger.debug("Dashboard config reloaded")
        except Exception as e:
            logger.warning(f"Failed to reload dashboard config: {e}")

    def _check_rotation(self) -> None:
        """Check if log rotation is needed."""
        now = time.time()
        if now - self.last_rotation >= self.rotation_interval:
            logger.info("Performing log rotation...")
            self.storage.rotate()
            self.storage.cleanup()
            self.last_rotation = now
            logger.info("Log rotation complete")

    def _signal_handler(self, signum, frame) -> None:
        """Handle shutdown signals."""
        logger.info(f"Received signal {signum}, initiating shutdown...")
        self.shutdown_requested = True

    def _shutdown(self) -> None:
        """Gracefully shutdown the system."""
        logger.info("Shutting down...")

        # Stop accepting new jobs
        self.running = False

        # Wait for workers to finish current jobs
        logger.info("Waiting for workers to complete...")
        for worker in self.workers:
            worker.join(timeout=5.0)

        # Process any remaining results
        while not self.results_queue.empty():
            try:
                result = self.results_queue.get(timeout=0.1)
                self.storage.append_csv(result)
            except Exception:
                break

        # Clear Python cache to prevent stale bytecode on restart
        self._clear_python_cache()

        # Final dashboard build
        logger.info("Building final dashboard...")
        aggregated = self.aggregator.process_recent_data(
            self.storage,
            self.config_loader.get_sites()
        )
        self.renderer.build_static_site(aggregated)

        # Stop heartbeat pinger
        if self._heartbeat_pinger:
            self._heartbeat_pinger.stop()

        # Stop health server
        if self.health_server:
            self.health_server.stop()

        # Final log upload if enabled
        if self.config_loader.storage.upload_logs:
            storage_backend = self.renderer.storage
            data_path = Path(self.data_dir)
            storage_backend.upload_logs(data_path)

    def _clear_python_cache(self) -> None:
        """Clear __pycache__ directories to prevent stale bytecode issues."""
        import shutil
        from pathlib import Path

        cache_dirs_removed = 0
        project_root = Path(__file__).parent.parent

        for pycache_dir in project_root.rglob("__pycache__"):
            if pycache_dir.is_dir():
                try:
                    shutil.rmtree(pycache_dir)
                    cache_dirs_removed += 1
                except Exception:
                    pass  # Ignore permission errors

        if cache_dirs_removed > 0:
            logger.info(f"Cleared {cache_dirs_removed} __pycache__ directories")

        logger.info("Shutdown complete")
        sys.exit(0)


def parse_args(argv=None):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description="FlatMonitor - HTTP health monitoring")
    parser.add_argument(
        '--once',
        action='store_true',
        help='Check every configured domain once, build the dashboard, and exit',
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    """Entry point for FlatMonitor.

    Exit codes:
      0  Daemon mode stopped normally, or --once completed (even with DOWN domains).
      1  --once failed due to a configuration or internal error.
    """
    args = parse_args(argv)
    load_dotenv()
    config_path = os.environ.get('FLATMONITOR_CONFIG', 'config/domains.yaml')
    data_dir = os.environ.get('FLATMONITOR_DATA_DIR', 'data')
    output_dir = os.environ.get('FLATMONITOR_OUTPUT_DIR', 'public')
    workers = int(os.environ.get('FLATMONITOR_WORKERS', '10'))
    monitor = FlatMonitor(
        config_path=config_path,
        data_dir=data_dir,
        output_dir=output_dir,
        worker_count=workers,
        once=args.once,
    )
    if args.once:
        try:
            monitor.start()
        except Exception as e:
            logger.error(f"Run-once failed: {e}")
            logger.debug(traceback.format_exc())
            return 1
        return 0
    monitor.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
