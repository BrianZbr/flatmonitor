"""
Unit tests for runner.py
Tests HTTP check logic, status classification, timeout handling with mocked responses
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
import requests

from app.runner import Runner
from app.models import DomainConfig, DomainStatus, ExpectConfig, ExpectedBotProtection, FailureType
from app.models import CONNECTION_BLOCKED_PROTECTION


class TestRunner:
    """Tests for Runner class."""

    @pytest.mark.parametrize("headers, body, expected", [
        ({"Server": "ddos-guard"}, b"The end of Anna's Archive.", DomainStatus.DOWN),
        ({"Server": "ddos-guard"}, b"Library home", DomainStatus.UP),
        ({"Server": "ddos-guard"}, b"Checking your browser", DomainStatus.PROTECTED),
        ({"Server": "cloudflare", "CF-Ray": "123"}, b"Site closed", DomainStatus.DOWN),
        ({"CF-Mitigated": "challenge"}, b"Interstitial", DomainStatus.PROTECTED),
    ])
    def test_proxied_200_content(self, runner, headers, body, expected):
        domain = DomainConfig(
            id="test.site", url="https://example.com",
            expect=ExpectConfig(http_status=200, body_contains="Library home"),
        )
        response = Mock(status_code=200, headers=headers, content=body)
        with patch.object(runner.session, "get", return_value=response), \
                patch.object(runner, "_get_cert_expiry"):
            result = runner.check(domain)
        assert result.domain_status == expected
        if expected == DomainStatus.DOWN:
            assert result.failure_type == FailureType.CONTENT_MISMATCH


    @pytest.fixture
    def runner(self):
        return Runner()

    @pytest.fixture
    def basic_domain(self):
        return DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

    def test_successful_check(self, runner, basic_domain):
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"OK"

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.UP
        assert result.http_status == 200
        assert result.latency_ms is not None
        assert result.failure_type is None

    def test_wrong_status_code(self, runner, basic_domain):
        mock_response = Mock()
        mock_response.status_code = 500
        mock_response.content = b"Server Error"

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.http_status == 500
        assert result.failure_type == FailureType.HTTP_ERROR

    def test_body_contains_success(self, runner):
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200, body_contains="Expected Content")
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"Some Expected Content here"

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.UP

    def test_body_contains_failure(self, runner):
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200, body_contains="Expected Content")
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"Different content"

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.CONTENT_MISMATCH

    def test_bot_protection_detected(self, runner):
        """Bot protection always returns PROTECTED (green), never BOT_DETECTED."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"Cloudflare Ray ID: 12345"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.http_status == 200
        assert result.failure_type is None

    def test_rate_limited_429_is_protected(self, runner):
        """HTTP 429 (rate limiting) counts as PROTECTED, never DOWN.

        A 429 requires a live origin response, so it can't mask a real outage
        (those yield timeout/connection errors). Body need not match any indicator.
        """
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 429
        mock_response.content = b"Access is temporary limited. Please try again later."
        mock_response.headers = {"Server": "nginx"}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.http_status == 429
        assert result.failure_type is None
        assert result.protection_type == "rate-limit"

    def test_timeout(self, runner, basic_domain):
        with patch.object(runner.session, 'get', side_effect=requests.exceptions.Timeout):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.TIMEOUT
        assert result.http_status is None
        assert result.latency_ms is None
        assert result.failure_type == FailureType.TIMEOUT

    def test_connection_error(self, runner, basic_domain):
        with patch.object(runner.session, 'get', side_effect=requests.exceptions.ConnectionError("Connection refused")):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.CONNECTION_REFUSED

    def test_connection_refused_declared_protected_is_protected(self, runner):
        """Sites declared as behind bot protection treat connection refusal as a
        Cloudflare IP block (PROTECTED), not an outage."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200),
            expected_bot_protection=ExpectedBotProtection(status_code=200, indicator="cloudflare")
        )

        with patch.object(runner.session, 'get', side_effect=requests.exceptions.ConnectionError("Connection refused")):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.failure_type is None
        assert result.protection_type == CONNECTION_BLOCKED_PROTECTION

    def test_general_request_exception(self, runner, basic_domain):
        with patch.object(runner.session, 'get', side_effect=requests.exceptions.RequestException("Some error")):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.UNKNOWN

    def test_unexpected_exception(self, runner, basic_domain):
        with patch.object(runner.session, 'get', side_effect=Exception("Unexpected")):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.UNKNOWN

    def test_protection_skips_content_check(self, runner):
        """Bot protection detected: content check is skipped, returns PROTECTED."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200, body_contains="Expected Content")
        )

        mock_response = Mock()
        mock_response.status_code = 200
        # Bot protection detected - content check skipped regardless of content
        mock_response.content = b"Expected Content here Cloudflare Ray ID: 12345"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        # Protection takes precedence - PROTECTED even if content would match
        assert result.domain_status == DomainStatus.PROTECTED
        assert result.http_status == 200

    def test_protection_status_any_bot_detection(self, runner):
        """All bot protection returns PROTECTED - no signature matching needed."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=503)
        )

        mock_response = Mock()
        mock_response.status_code = 503
        mock_response.content = b"Cloudflare Ray ID: 12345 checking your browser"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.http_status == 503
        assert result.failure_type is None

    def test_timeout_priority(self, runner, basic_domain):
        """Timeout should be detected before any other checks."""
        with patch.object(runner.session, 'get', side_effect=requests.exceptions.Timeout):
            result = runner.check(basic_domain)

        assert result.domain_status == DomainStatus.TIMEOUT

    def test_protection_overrides_content_mismatch(self, runner):
        """Bot protection detected: returns PROTECTED, content mismatch ignored."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200, body_contains="Missing Content")
        )

        mock_response = Mock()
        mock_response.status_code = 200
        # Bot protection detected - content check skipped
        mock_response.content = b"Cloudflare Ray ID: 12345 blocked"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        # Protection detected - PROTECTED, not DOWN for content mismatch
        assert result.domain_status == DomainStatus.PROTECTED
        assert result.failure_type is None

    def test_close_session(self, runner):
        with patch.object(runner.session, 'close') as mock_close:
            runner.close()
            mock_close.assert_called_once()

    def test_cloudflare_protection_type_detected(self, runner):
        """Test that Cloudflare protection type is detected via cf-ray header."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"cloudflare captcha required"
        mock_response.headers = {'cf-ray': '7d1234567bfc1234-BOS'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "Cloudflare"

    def test_cloudflare_server_header_protection_type(self, runner):
        """Test Cloudflare detection via Server header."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"Cloudflare Ray ID: 12345 cloudflare detected"
        mock_response.headers = {'Server': 'cloudflare'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "Cloudflare"

    def test_ddos_guard_protection_type_detected(self, runner):
        """Test that DDoS-Guard protection type is detected via Server header."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"ddos protection active - ddosguard.net"
        mock_response.headers = {'Server': 'ddos-guard'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "DDoS-Guard"

    def test_diamwall_517_protection_type_detected(self, runner):
        """DiamWall serves HTTP 517 'Access Denied' to non-browser checks."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 517
        mock_response.content = b"<title>Access Denied | DiamWall</title>"
        mock_response.headers = {'Server': 'openresty'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.http_status == 517
        assert result.protection_type == "DiamWall"

    def test_517_with_generic_access_denied_is_protected(self, runner):
        """A 517 with a generic bot indicator is PROTECTED even without a signature."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 517
        mock_response.content = b"Access Denied"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED

    def test_517_without_bot_indicators_is_down(self, runner):
        """517 pages with no protection indicators must still be DOWN."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 517
        mock_response.content = b"Something went wrong"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.HTTP_ERROR

    def test_protection_type_in_protected_result(self, runner):
        """Test that protection type is included in PROTECTED status results."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=503)
        )

        mock_response = Mock()
        mock_response.status_code = 503
        mock_response.content = b"Some error page"
        mock_response.headers = {'cf-ray': '7d1234567bfc1234-BOS', 'Server': 'cloudflare'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "Cloudflare"

    def test_no_protection_type_when_no_bot_detected(self, runner):
        """Test that protection_type is None when no bot protection detected."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"Normal response without any protection"
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.UP
        assert result.protection_type is None

    def test_recaptcha_protection_type_detected(self, runner):
        """Test that reCAPTCHA protection type is detected via content."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b'<html>captcha <div class="g-recaptcha"></div></html>'
        mock_response.headers = {}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "reCAPTCHA"

    def test_aws_waf_protection_type_detected(self, runner):
        """Test that AWS WAF protection type is detected via headers."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"captcha Access denied"
        mock_response.headers = {'Server': 'awselb/2.0'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "AWS WAF"

    def test_header_based_cf_ray_detection(self, runner):
        """Test that cf-ray header is detected as bot protection indicator."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"Access denied"
        mock_response.headers = {'cf-ray': '7d1234567bfc1234-BOS'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "Cloudflare"

    def test_header_based_cloudflare_server_detection(self, runner):
        """Test that cloudflare server header is detected as bot protection indicator."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"<html> blocked </html>"
        mock_response.headers = {'Server': 'cloudflare'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "Cloudflare"

    def test_header_based_ddos_guard_detection(self, runner):
        """Test that ddos-guard server header is detected as bot protection indicator."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"<html> checking your browser </html>"
        mock_response.headers = {'Server': 'ddos-guard'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED
        assert result.protection_type == "DDoS-Guard"

    def test_header_based_datadome_detection(self, runner):
        """Test that x-datadome header is detected as bot protection indicator."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=403)
        )

        mock_response = Mock()
        mock_response.status_code = 403
        mock_response.content = b"Access denied"
        mock_response.headers = {'x-datadome': 'protected'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        assert result.domain_status == DomainStatus.PROTECTED

    def test_header_based_no_protection_when_headers_missing(self, runner):
        """Test that no bot protection is detected when no relevant headers present."""
        domain = DomainConfig(
            id="test.site",
            url="https://example.com",
            expect=ExpectConfig(http_status=200)  # Expect 200, get 403
        )

        mock_response = Mock()
        mock_response.status_code = 403
        # No bot indicators in body or headers
        mock_response.content = b"Normal error page"
        mock_response.headers = {'Server': 'nginx'}

        with patch.object(runner.session, 'get', return_value=mock_response):
            result = runner.check(domain)

        # Should be DOWN due to status mismatch (403 != 200)
        # and NOT BOT_DETECTED since no bot protection indicators present
        assert result.domain_status == DomainStatus.DOWN

    def test_match_protection_pattern_method(self, runner):
        """Test the _match_protection_pattern method directly."""
        # Test cf-ray detection (Cloudflare)
        mock_response = Mock()
        mock_response.headers = {'cf-ray': '12345-BOS', 'Server': 'cloudflare'}
        mock_response.status_code = 403
        result = runner._match_protection_pattern(mock_response, "")
        assert result == 'Cloudflare'

        # Test server header detection (DDoS-Guard)
        mock_response.headers = {'Server': 'ddos-guard'}
        mock_response.status_code = 403
        result = runner._match_protection_pattern(mock_response, "")
        assert result == 'DDoS-Guard'

        # Test no headers
        mock_response.headers = {}
        result = runner._match_protection_pattern(mock_response, "")
        assert result is None

        # Test None headers
        mock_response.headers = None
        result = runner._match_protection_pattern(mock_response, "")
        assert result is None


class TestDomainNameExtraction:
    """Tests for domain name extraction from domain_id."""

    def test_domain_name_extraction_with_dots(self):
        """Test that domain IDs like 'example.com' extract full domain name, not just 'com'.
        
        Regression test: Previously 'example.com' extracted 'com' instead of 'example.com'
        for cert storage lookup, causing cache misses.
        """
        from app.models import DomainConfig, ExpectConfig
        
        domain = DomainConfig(
            id="example.example.com",  # site_id=example, domain_name=example.com
            url="https://example.com",
            expect=ExpectConfig(http_status=200)
        )
        
        # The site_id property extracts first part
        assert domain.site_id == "example"
        
        # The domain_name should be the full domain_id minus site_id prefix
        # Previously: "example.com".split(".", 1)[1] == "com" (WRONG)
        # Now: "example.com"[len("example")+1:] == "example.com" (CORRECT)
        if domain.id.startswith(domain.site_id + "."):
            domain_name = domain.id[len(domain.site_id) + 1:]
        else:
            domain_name = domain.id
        assert domain_name == "example.com"
        assert domain_name != "com"  # Old buggy behavior


class TestEmptyResponseClassification:
    """HTTP 200 with a BOM/whitespace-only body is DOWN/empty_response."""

    @pytest.fixture
    def runner(self):
        return Runner()

    def _run(self, runner, domain, status=200, content=b"", headers=None):
        response = Mock()
        response.status_code = status
        response.content = content
        response.headers = headers or {}
        with patch.object(runner.session, 'get', return_value=response), \
             patch.object(runner, '_get_cert_expiry', return_value=None):
            return runner.check(domain)

    def test_cloudflare_bom_only_is_empty_response(self, runner):
        """Cloudflare headers must not mask a BOM-only origin body."""
        domain = DomainConfig(
            id="libgen.gl",
            url="https://libgen.gl",
            expected_bot_protection=ExpectedBotProtection(status_code=200, indicator="cloudflare"),
            expect=ExpectConfig(http_status=200),
        )
        result = self._run(
            runner, domain, content=b"\xef\xbb\xbf", headers={"server": "cloudflare"}
        )
        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.EMPTY_RESPONSE
        assert result.http_status == 200

    def test_nginx_bom_only_is_empty_response(self, runner):
        domain = DomainConfig(
            id="libgen.bz",
            url="https://libgen.bz",
            expect=ExpectConfig(http_status=200, body_contains="Library Genesis"),
        )
        result = self._run(
            runner, domain, content=b"\xef\xbb\xbf", headers={"server": "nginx"}
        )
        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.EMPTY_RESPONSE

    def test_whitespace_only_is_empty_response(self, runner):
        domain = DomainConfig(
            id="libgen.li",
            url="https://libgen.li",
            expect=ExpectConfig(http_status=200, body_contains="Library Genesis"),
        )
        result = self._run(
            runner, domain, content=b"  \n\t\r\n", headers={"server": "nginx"}
        )
        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.EMPTY_RESPONSE

    def test_cloudflare_non_empty_challenge_stays_protected(self, runner):
        """A non-empty Cloudflare challenge is still PROTECTED."""
        domain = DomainConfig(
            id="libgen.gl",
            url="https://libgen.gl",
            expected_bot_protection=ExpectedBotProtection(status_code=200, indicator="cloudflare"),
            expect=ExpectConfig(http_status=200),
        )
        body = b"<html><title>Just a moment...</title> checking your browser</html>"
        result = self._run(
            runner, domain, content=body, headers={"server": "cloudflare"}
        )
        assert result.domain_status == DomainStatus.PROTECTED

    def test_body_contains_found_is_up(self, runner):
        domain = DomainConfig(
            id="libgen.bz",
            url="https://libgen.bz",
            expect=ExpectConfig(http_status=200, body_contains="Library Genesis"),
        )
        result = self._run(
            runner, domain, content=b"<title>Library Genesis</title>", headers={"server": "nginx"}
        )
        assert result.domain_status == DomainStatus.UP

    def test_non_empty_mismatch_is_content_mismatch(self, runner):
        domain = DomainConfig(
            id="libgen.vg",
            url="https://libgen.vg",
            expect=ExpectConfig(http_status=200, body_contains="Library Genesis"),
        )
        result = self._run(
            runner,
            domain,
            content=b"<html>Some other site</html>",
            headers={"server": "nginx"},
        )
        assert result.domain_status == DomainStatus.DOWN
        assert result.failure_type == FailureType.CONTENT_MISMATCH
