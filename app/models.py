"""
FlatMonitor - Core Data Models

Shared Pydantic/Dataclass schemas for the monitoring system.
"""

from enum import Enum
from typing import Optional
from datetime import datetime, timezone
from pydantic import BaseModel, Field

# protection_type marker for PROTECTED results caused by a connection refusal
# (anti-bot IP block) rather than an actual served challenge page. Distinct from
# detected types like "Cloudflare" / "DDoS-Guard" so the aggregator can escalate
# persistent refusal-only blocks.
CONNECTION_BLOCKED_PROTECTION = "connection-blocked"


def get_log_filename(site_id: str, domain_id: str) -> str:
    """Get the log filename (without path or extension) for a domain.

    Strips the site_id prefix if present (e.g., 'example.com' -> 'com').
    This ensures consistent naming between disk storage, R2 uploads, and HTML links.
    """
    if domain_id.startswith(site_id + "."):
        return domain_id[len(site_id) + 1:]
    return domain_id


class DomainStatus(str, Enum):
    """Status classification for check results."""
    UP = "UP"
    DOWN = "DOWN"
    DEGRADED = "DEGRADED"  # Display-only: single failure in bucket (yellow)
    BOT_DETECTED = "BOT_DETECTED"  # Deprecated: no longer used, kept for backward compatibility
    PROTECTED = "PROTECTED"  # Bot protection detected (counts as UP)
    TIMEOUT = "TIMEOUT"
    UNKNOWN = "UNKNOWN"


class SiteHealth(str, Enum):
    """Overall site health classification."""
    UP = "UP"
    DEGRADED = "DEGRADED"
    DOWN = "DOWN"
    UNKNOWN = "UNKNOWN"


class FailureType(str, Enum):
    """Structured error classification for check failures."""
    TIMEOUT = "timeout"
    CONNECTION_REFUSED = "connection_refused"
    DNS_FAILURE = "dns_failure"
    SSL_ERROR = "ssl_error"
    HTTP_ERROR = "http_error"
    CONTENT_MISMATCH = "content_mismatch"
    EMPTY_RESPONSE = "empty_response"
    UNEXPECTED_REDIRECT = "unexpected_redirect"
    LATENCY_HIGH = "latency_high"
    UNKNOWN = "unknown"


class ExpectConfig(BaseModel):
    """Expected response configuration."""
    http_status: int = Field(default=200, description="Expected HTTP status code")
    body_contains: Optional[str] = Field(default=None, description="Optional string to validate in response body")


class ExpectedBotProtection(BaseModel):
    """Expected bot protection signature for comparison."""
    status_code: Optional[int] = Field(default=None, description="Expected HTTP status code when bot protection active (e.g., 503, 429, 403)")
    indicator: Optional[str] = Field(default=None, description="Expected detection indicator string (e.g., 'cloudflare', 'checking your browser')")


class DomainConfig(BaseModel):
    """Configuration for a monitored domain."""
    id: str = Field(..., description="Unique identifier for the domain")
    url: str = Field(..., description="URL to monitor")
    role: Optional[str] = Field(default=None, description="Documentation/health hint: 'core' or 'supplementary'")
    name: Optional[str] = Field(default=None, description="Optional display label for the domain")
    description: Optional[str] = Field(default=None, description="Optional note shown on the site page")
    section: Optional[str] = Field(default=None, description="Optional subsection id within the site")
    interval_seconds: int = Field(default=60, ge=10, description="Polling interval in seconds (default 60; per-domain override supported)")
    expect: ExpectConfig = Field(default_factory=ExpectConfig, description="Expected response criteria")
    bot_protection_string: Optional[str] = Field(default=None, description="String indicating bot protection page")
    expected_bot_protection: Optional[ExpectedBotProtection] = Field(default=None, description="Declares the site sits behind bot protection. When set, a connection refusal (e.g., Cloudflare blocking the checker IP) is classified as PROTECTED instead of DOWN.")
    timeout: int = Field(default=20, ge=1, le=300, description="Request timeout in seconds (default: 20)")
    link_disabled: bool = Field(default=False, description="Disable clickable links for this domain in the UI (default: false)")

    @property
    def site_id(self) -> str:
        """Extract site_id from domain_id (assumes format: site_id.domain_name)."""
        return self.id.split(".")[0] if "." in self.id else "default"


class Result(BaseModel):
    """Result of an HTTP check."""
    timestamp: str = Field(..., description="ISO UTC timestamp string")
    site_id: str = Field(..., description="Site identifier")
    domain_id: str = Field(..., description="Domain identifier")
    domain_status: DomainStatus = Field(..., description="Status classification")
    http_status: Optional[int] = Field(default=None, description="HTTP status code (null on timeout)")
    latency_ms: Optional[int] = Field(default=None, description="Response latency in ms (null on failure)")
    failure_type: Optional[FailureType] = Field(default=None, description="Structured error classification")
    protection_type: Optional[str] = Field(default=None, description="Detected protection type (e.g., DDoS-Guard, Cloudflare)")

    @classmethod
    def create(cls, domain: DomainConfig, status: DomainStatus, http_status: Optional[int] = None,
               latency_ms: Optional[int] = None, failure_type: Optional[FailureType] = None,
               protection_type: Optional[str] = None) -> "Result":
        """Factory method to create a Result from a DomainConfig."""
        return cls(
            timestamp=datetime.now(timezone.utc).isoformat(),
            site_id=domain.site_id,
            domain_id=domain.id,
            domain_status=status,
            http_status=http_status,
            latency_ms=latency_ms,
            failure_type=failure_type,
            protection_type=protection_type
        )

    @classmethod
    def get_csv_headers(cls) -> list:
        """Return ordered list of CSV column headers matching to_csv_row() output."""
        return ["timestamp", "site_id", "domain_id", "domain_status",
                "http_status", "latency_ms", "failure_type", "protection_type"]

    @classmethod
    def get_csv_field_count(cls) -> int:
        """Return expected number of CSV columns."""
        return len(cls.get_csv_headers())

    def to_csv_row(self) -> list:
        """Convert to CSV row format."""
        return [
            self.timestamp,
            self.site_id,
            self.domain_id,
            self.domain_status.value,
            str(self.http_status) if self.http_status is not None else "",
            str(self.latency_ms) if self.latency_ms is not None else "",
            self.failure_type.value if self.failure_type else "",
            self.protection_type or ""
        ]

    @classmethod
    def from_csv_row(cls, row: list, headers: list = None) -> "Result":
        """Create from CSV row format.

        Args:
            row: List of CSV field values
            headers: Optional list of column headers. If provided, uses dict-based
                    mapping for resilience to column order changes. If None, falls
                    back to positional parsing for legacy compatibility.
        """
        if headers:
            return cls._parse_with_headers(row, headers)
        return cls._parse_positional(row)

    @classmethod
    def _parse_with_headers(cls, row: list, headers: list) -> "Result":
        """Parse using header names for resilience to column order changes."""
        # Create dict from row, handling rows shorter than headers
        data = {}
        for i, header in enumerate(headers):
            data[header] = row[i] if i < len(row) else ""

        # Parse failure_type with error handling
        failure_type = None
        failure_raw = data.get("failure_type", "")
        if failure_raw:
            try:
                failure_type = FailureType(failure_raw)
            except ValueError:
                failure_type = FailureType.UNKNOWN

        # Parse domain_status with fallback to UNKNOWN for empty/missing values
        domain_status_str = data.get("domain_status", "")
        try:
            domain_status = DomainStatus(domain_status_str) if domain_status_str else DomainStatus.UNKNOWN
        except ValueError:
            domain_status = DomainStatus.UNKNOWN

        return cls(
            timestamp=data.get("timestamp", ""),
            site_id=data.get("site_id", ""),
            domain_id=data.get("domain_id", ""),
            domain_status=domain_status,
            http_status=int(data["http_status"]) if data.get("http_status") else None,
            latency_ms=int(data["latency_ms"]) if data.get("latency_ms") else None,
            failure_type=failure_type,
            protection_type=data.get("protection_type") or None
        )

    @classmethod
    def _parse_positional(cls, row: list) -> "Result":
        """Parse using positional indices for legacy compatibility."""
        # Parse failure_type with backward compatibility for legacy string values
        failure_type = None
        if len(row) > 6 and row[6]:
            try:
                failure_type = FailureType(row[6])
            except ValueError:
                # Legacy string value not in enum - default to UNKNOWN
                failure_type = FailureType.UNKNOWN

        # Parse protection_type (backward compatible - may not exist in older rows)
        protection_type = row[7] if len(row) > 7 and row[7] else None

        return cls(
            timestamp=row[0] if len(row) > 0 else "",
            site_id=row[1] if len(row) > 1 else "",
            domain_id=row[2] if len(row) > 2 else "",
            domain_status=DomainStatus(row[3]) if len(row) > 3 else DomainStatus.UNKNOWN,
            http_status=int(row[4]) if len(row) > 4 and row[4] else None,
            latency_ms=int(row[5]) if len(row) > 5 and row[5] else None,
            failure_type=failure_type,
            protection_type=protection_type
        )
