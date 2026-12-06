"""
FlatMonitor - Scheduler

Job producer that tracks timing and pushes DomainConfig objects to the job queue.
"""

import time
from queue import Queue
from datetime import datetime, timedelta
from typing import Dict, List

from app.models import DomainConfig


class Scheduler:
    """Schedules checks for domains based on their intervals."""

    def __init__(self, domains: List[DomainConfig], bucket_seconds: int = 0):
        self.domains = domains
        self.bucket_seconds = bucket_seconds
        # Track next run time for each domain
        self.next_run: Dict[str, float] = {}
        self._phase_offsets: Dict[str, int] = {}
        self._pending_phase_alignment: set[str] = set()
        self._initialize_schedule()

    def _uses_bucket_alignment(self, domain: DomainConfig) -> bool:
        """Only domains polled at the dashboard bucket size need alignment."""
        return self.bucket_seconds > 0 and domain.interval_seconds == self.bucket_seconds

    def _phase_offset(self, index: int) -> int:
        """Stable offset inside the bucket, away from the boundary."""
        max_offset = max(10, min(60, self.bucket_seconds // 5))
        return 10 + (index * 10) % max_offset

    def _next_bucket_slot(self, now: float, domain: DomainConfig) -> float:
        boundary = (int(now) // self.bucket_seconds + 1) * self.bucket_seconds
        return float(boundary + self._phase_offsets.get(domain.id, 0))

    def _initialize_schedule(self) -> None:
        """Initialize the schedule with all domains ready to run immediately.

        Domains polled at the dashboard bucket size get a stable phase after
        their first check: the next check lands at the following bucket
        boundary plus a small stagger. Fixed-rate advancement keeps that phase,
        so a late check still lands inside its bucket.
        """
        now = time.time()
        self._phase_offsets = {}
        self._pending_phase_alignment = set()
        for index, domain in enumerate(self.domains):
            self.next_run[domain.id] = now
            if self._uses_bucket_alignment(domain):
                self._phase_offsets[domain.id] = self._phase_offset(index)
                self._pending_phase_alignment.add(domain.id)

    def tick(self, job_queue: Queue) -> int:
        """
        Check for domains that are due and add them to the job queue.
        Returns the number of jobs added.

        Next runs advance from the scheduled time rather than from the late
        tick. This keeps a slow main loop (dashboard rebuilds, uploads) from
        accumulating permanent drift.
        """
        now = time.time()
        jobs_added = 0

        for domain in self.domains:
            due = self.next_run[domain.id]
            if now < due:
                continue

            job_queue.put(domain)
            jobs_added += 1

            if domain.id in self._pending_phase_alignment:
                self._pending_phase_alignment.discard(domain.id)
                self.next_run[domain.id] = self._next_bucket_slot(now, domain)
                continue

            interval = domain.interval_seconds
            due += interval
            if due <= now:
                # The tick was delayed past one or more intervals. Skip the
                # missed slots instead of enqueueing a burst of catch-up jobs.
                missed = int((now - due) // interval) + 1
                due += missed * interval
            self.next_run[domain.id] = due

        return jobs_added

    def get_next_wait_time(self) -> float:
        """Get the time until the next domain is due (for optimized sleeping)."""
        if not self.next_run:
            return 1.0

        now = time.time()
        min_wait = min(next_time - now for next_time in self.next_run.values())

        # Return max of min_wait and 0.1s (don't wait negative time)
        return max(min_wait, 0.1)

    def add_domain(self, domain: DomainConfig) -> None:
        """Add a new domain to the scheduler."""
        self.domains.append(domain)
        self.next_run[domain.id] = time.time()
        if self._uses_bucket_alignment(domain):
            self._phase_offsets[domain.id] = self._phase_offset(len(self.domains) - 1)
            self._pending_phase_alignment.add(domain.id)

    def remove_domain(self, domain_id: str) -> None:
        """Remove a domain from the scheduler."""
        self.domains = [d for d in self.domains if d.id != domain_id]
        if domain_id in self.next_run:
            del self.next_run[domain_id]
        self._phase_offsets.pop(domain_id, None)
        self._pending_phase_alignment.discard(domain_id)
