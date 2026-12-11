"""
Unit tests for scheduler.py
Tests job scheduling, queue management
"""

import pytest
import time
from queue import Queue
from unittest.mock import Mock, patch

from app.scheduler import Scheduler
from app.models import DomainConfig


class TestScheduler:
    """Tests for Scheduler class."""

    @pytest.fixture
    def sample_domains(self):
        return [
            DomainConfig(id="test.site1", url="https://example1.com"),
            DomainConfig(id="test.site2", url="https://example2.com"),
        ]

    @pytest.fixture
    def scheduler(self, sample_domains):
        return Scheduler(sample_domains)

    @pytest.fixture
    def job_queue(self):
        return Queue()

    def test_initialization(self, scheduler, sample_domains):
        assert len(scheduler.domains) == 2
        assert len(scheduler.next_run) == 2

    def test_tick_adds_jobs_immediately(self, scheduler, job_queue, sample_domains):
        # First tick should add all domains (initialized to run immediately)
        jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 2
        assert job_queue.qsize() == 2

        # Verify correct domains were added
        added_domains = set()
        while not job_queue.empty():
            domain = job_queue.get()
            added_domains.add(domain.id)

        assert added_domains == {"test.site1", "test.site2"}

    def test_tick_respects_interval(self, scheduler, job_queue):
        # First tick adds all jobs
        scheduler.tick(job_queue)

        # Clear the queue
        while not job_queue.empty():
            job_queue.get()

        # Immediate second tick should not add jobs (interval not elapsed)
        jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 0
        assert job_queue.qsize() == 0

    def test_tick_after_interval(self, scheduler, job_queue):
        # First tick - update next_run times to past
        scheduler.tick(job_queue)
        while not job_queue.empty():
            job_queue.get()
        
        # Manually set next_run to past to simulate interval elapsed
        past_time = time.time() - 15
        for domain_id in scheduler.next_run:
            scheduler.next_run[domain_id] = past_time

        # Now tick should add jobs again
        jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 2

    def test_get_next_wait_time(self, scheduler, job_queue):
        # After initial tick, next wait should be around interval time
        scheduler.tick(job_queue)

        wait_time = scheduler.get_next_wait_time()

        # Should be positive and less than or equal to max interval (60s fixed)
        assert wait_time > 0
        assert wait_time <= 60

    def test_get_next_wait_time_no_domains(self):
        empty_scheduler = Scheduler([])
        wait_time = empty_scheduler.get_next_wait_time()

        assert wait_time == 1.0  # Default when no domains

    def test_add_domain(self, scheduler):
        new_domain = DomainConfig(
            id="new.site",
            url="https://new.com"
        )

        scheduler.add_domain(new_domain)

        assert len(scheduler.domains) == 3
        assert new_domain.id in scheduler.next_run

    def test_remove_domain(self, scheduler, sample_domains):
        scheduler.remove_domain("test.site1")

        assert len(scheduler.domains) == 1
        assert scheduler.domains[0].id == "test.site2"
        assert "test.site1" not in scheduler.next_run

    def test_remove_nonexistent_domain(self, scheduler, sample_domains):
        # Should not raise error
        scheduler.remove_domain("nonexistent")

        assert len(scheduler.domains) == 2

    def test_tick_updates_next_run(self, scheduler, job_queue):
        original_next_run = dict(scheduler.next_run)

        scheduler.tick(job_queue)

        # Next run times should have been updated
        for domain_id in scheduler.next_run:
            assert scheduler.next_run[domain_id] > original_next_run[domain_id]

    def test_late_tick_anchors_to_scheduled_time(self, scheduler, job_queue):
        """A late tick advances from the due time, not from the current time."""
        for domain_id in scheduler.next_run:
            scheduler.next_run[domain_id] = 1000.0

        with patch("app.scheduler.time.time", return_value=1020.0):
            jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 2
        for domain_id in scheduler.next_run:
            assert scheduler.next_run[domain_id] == 1060.0

    def test_late_ticks_do_not_accumulate_drift(self, scheduler, job_queue):
        for domain_id in scheduler.next_run:
            scheduler.next_run[domain_id] = 1000.0

        with patch("app.scheduler.time.time", return_value=1020.0):
            scheduler.tick(job_queue)
        while not job_queue.empty():
            job_queue.get()

        with patch("app.scheduler.time.time", return_value=1065.0):
            jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 2
        for domain_id in scheduler.next_run:
            assert scheduler.next_run[domain_id] == 1120.0

    def test_long_stall_skips_missed_slots(self, scheduler, job_queue):
        for domain_id in scheduler.next_run:
            scheduler.next_run[domain_id] = 1000.0

        # 130s after a 60s slot: 1060 and 1120 are missed, next is 1180.
        with patch("app.scheduler.time.time", return_value=1130.0):
            jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 2
        for domain_id in scheduler.next_run:
            assert scheduler.next_run[domain_id] == 1180.0

    def test_first_check_immediate_then_bucket_aligned(self, job_queue):
        domains = [
            DomainConfig(
                id="bucket.site",
                url="https://example.com",
                interval_seconds=300,
            )
        ]

        with patch("app.scheduler.time.time", return_value=1000.0):
            scheduler = Scheduler(domains, bucket_seconds=300)
            jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 1
        assert scheduler.next_run["bucket.site"] == 1210.0

        while not job_queue.empty():
            job_queue.get()

        with patch("app.scheduler.time.time", return_value=1210.0):
            jobs_added = scheduler.tick(job_queue)

        assert jobs_added == 1
        assert scheduler.next_run["bucket.site"] == 1510.0

    def test_bucket_alignment_staggers_domains(self, job_queue):
        domains = [
            DomainConfig(id="a.site", url="https://a.example.com", interval_seconds=300),
            DomainConfig(id="b.site", url="https://b.example.com", interval_seconds=300),
        ]

        with patch("app.scheduler.time.time", return_value=1000.0):
            scheduler = Scheduler(domains, bucket_seconds=300)
            scheduler.tick(job_queue)

        assert scheduler.next_run["a.site"] == 1210.0
        assert scheduler.next_run["b.site"] == 1220.0

    def test_shorter_interval_not_bucket_aligned(self, job_queue):
        domains = [
            DomainConfig(id="fast.site", url="https://example.com", interval_seconds=60)
        ]

        with patch("app.scheduler.time.time", return_value=1000.0):
            scheduler = Scheduler(domains, bucket_seconds=300)
            scheduler.tick(job_queue)

        assert scheduler.next_run["fast.site"] == 1060.0

    def test_bucket_alignment_disabled_without_bucket_size(self, job_queue):
        domains = [
            DomainConfig(id="bucket.site", url="https://example.com", interval_seconds=300)
        ]

        with patch("app.scheduler.time.time", return_value=1000.0):
            scheduler = Scheduler(domains)
            scheduler.tick(job_queue)

        assert scheduler.next_run["bucket.site"] == 1300.0
