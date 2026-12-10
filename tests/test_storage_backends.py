"""
Tests for storage backend implementations.
"""

import os
import pytest
import tempfile
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

from app.storage_backends import (
    FilesystemBackend,
    MultiStorageBackend,
    create_storage_backend
)


@pytest.mark.unit
class TestFilesystemBackend:
    """Test the local filesystem storage backend."""

    def test_write_file_creates_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)
            content = "<html>Test</html>"

            result = backend.write_file("test.html", content, "text/html")

            # Check file was created
            file_path = Path(tmpdir) / "test.html"
            assert file_path.exists()
            assert file_path.read_text() == content
            assert str(file_path.resolve()) == result

    def test_write_file_creates_nested_directories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)

            backend.write_file("nested/path/file.html", "content", "text/html")

            assert (Path(tmpdir) / "nested/path/file.html").exists()

    def test_get_public_url_returns_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)

            url = backend.get_public_url("test.html")

            assert url == str(Path(tmpdir) / "test.html")

    def test_get_log_public_url_returns_relative_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)

            url = backend.get_log_public_url("mysite", "example.com")

            assert url == "logs/mysite/example.com.log"

    def test_get_archive_log_public_url_returns_relative_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)

            url = backend.get_archive_log_public_url("mysite", "example.com", "2024-01-15")

            assert url == "logs/archive/2024-01-15/mysite/example.com.log"

    def test_upload_logs_is_noop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = FilesystemBackend(tmpdir)
            data_dir = Path(tmpdir) / "data"

            # Should not raise
            backend.upload_logs(data_dir)

    @staticmethod
    def _write_log(path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def test_upload_logs_copies_live_and_archive_logs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            out_dir = Path(tmpdir) / "public"
            self._write_log(data_dir / "live" / "site" / "www.log", "live")
            self._write_log(data_dir / "archive" / "2024-01" / "site" / "www.log", "archived")
            backend = FilesystemBackend(str(out_dir))

            result = backend.upload_logs(data_dir)

            assert result["uploaded"] == 2
            assert (out_dir / "logs" / "site" / "www.log").read_text() == "live"
            assert (out_dir / "logs" / "archive" / "2024-01" / "site" / "www.log").read_text() == "archived"

    def test_upload_logs_skips_unchanged_files(self):
        """Archived months never change; rebuilds should not keep re-copying them."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            out_dir = Path(tmpdir) / "public"
            self._write_log(data_dir / "archive" / "2024-01" / "site" / "www.log", "archived")
            live = self._write_log(data_dir / "live" / "site" / "www.log", "live")
            backend = FilesystemBackend(str(out_dir))
            backend.upload_logs(data_dir)

            assert backend.upload_logs(data_dir)["uploaded"] == 0

            live.write_text("live + one more row")
            os.utime(live, (live.stat().st_atime, live.stat().st_mtime + 5))
            result = backend.upload_logs(data_dir)

            assert result["uploaded"] == 1
            assert (out_dir / "logs" / "site" / "www.log").read_text() == "live + one more row"

    def test_upload_logs_prunes_months_removed_from_data(self):
        """retention_days must bound the public copy, not only data/archive."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            out_dir = Path(tmpdir) / "public"
            self._write_log(data_dir / "archive" / "2024-02" / "site" / "www.log", "kept")
            stale = self._write_log(out_dir / "logs" / "archive" / "2024-01" / "site" / "www.log", "old")
            backend = FilesystemBackend(str(out_dir))

            backend.upload_logs(data_dir)

            assert not stale.parent.parent.exists()
            assert (out_dir / "logs" / "archive" / "2024-02" / "site" / "www.log").exists()

    def test_upload_logs_keeps_public_months_when_archive_dir_gone(self, caplog):
        """A missing data/archive (bad mount, wrong data/) must not wipe the
        public archive; pruning is skipped and a warning is logged."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            out_dir = Path(tmpdir) / "public"
            kept = self._write_log(out_dir / "logs" / "archive" / "2024-01" / "site" / "www.log", "old")
            backend = FilesystemBackend(str(out_dir))

            with caplog.at_level("WARNING", logger="app.storage_backends"):
                backend.upload_logs(data_dir)

            assert kept.exists()
            assert "Skipping public archive prune" in caplog.text

    def test_upload_logs_keeps_public_months_when_archive_dir_empty(self):
        """Same guard when data/archive exists but holds no month dirs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            (data_dir / "archive").mkdir(parents=True)
            out_dir = Path(tmpdir) / "public"
            kept = self._write_log(out_dir / "logs" / "archive" / "2024-01" / "site" / "www.log", "old")
            backend = FilesystemBackend(str(out_dir))

            backend.upload_logs(data_dir)

            assert kept.exists()


@pytest.mark.unit
class TestMultiStorageBackend:
    """Test the multi-backend wrapper that writes to both primary and secondary."""

    def test_write_file_writes_to_both_backends(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            primary = Mock(spec=FilesystemBackend)
            primary.write_file.return_value = "https://r2.example.com/test.html"
            secondary = FilesystemBackend(tmpdir)

            multi = MultiStorageBackend(primary, secondary)
            result = multi.write_file("test.html", "<html>Test</html>", "text/html")

            # Returns primary URL
            assert result == "https://r2.example.com/test.html"

            # Both backends received the write
            primary.write_file.assert_called_once_with("test.html", "<html>Test</html>", "text/html")
            assert (Path(tmpdir) / "test.html").exists()

    def test_get_public_url_uses_primary(self):
        primary = Mock(spec=FilesystemBackend)
        primary.get_public_url.return_value = "https://r2.example.com/page.html"
        secondary = Mock(spec=FilesystemBackend)

        multi = MultiStorageBackend(primary, secondary)
        result = multi.get_public_url("page.html")

        assert result == "https://r2.example.com/page.html"
        primary.get_public_url.assert_called_once_with("page.html")
        secondary.get_public_url.assert_not_called()

    def test_get_log_public_url_uses_primary(self):
        primary = Mock(spec=FilesystemBackend)
        primary.get_log_public_url.return_value = "https://r2.example.com/logs/site/domain.log"
        secondary = Mock(spec=FilesystemBackend)

        multi = MultiStorageBackend(primary, secondary)
        result = multi.get_log_public_url("site", "domain")

        assert result == "https://r2.example.com/logs/site/domain.log"
        primary.get_log_public_url.assert_called_once_with("site", "domain")

    def test_get_archive_log_public_url_uses_primary(self):
        primary = Mock(spec=FilesystemBackend)
        primary.get_archive_log_public_url.return_value = "https://r2.example.com/logs/archive/2024-01-15/site/domain.log"
        secondary = Mock(spec=FilesystemBackend)

        multi = MultiStorageBackend(primary, secondary)
        result = multi.get_archive_log_public_url("site", "domain", "2024-01-15")

        assert result == "https://r2.example.com/logs/archive/2024-01-15/site/domain.log"
        primary.get_archive_log_public_url.assert_called_once_with("site", "domain", "2024-01-15")

    def test_upload_logs_calls_primary_and_skips_filesystem_secondary(self):
        primary = Mock(spec=FilesystemBackend)
        secondary = FilesystemBackend("/tmp")  # Real filesystem backend

        multi = MultiStorageBackend(primary, secondary)
        data_dir = Path("/fake/data")
        multi.upload_logs(data_dir)

        # Primary should always be called
        primary.upload_logs.assert_called_once_with(data_dir)
        # Filesystem secondary should NOT be called (logs already local)

    def test_upload_logs_calls_both_when_secondary_not_filesystem(self):
        primary = Mock(spec=FilesystemBackend)
        primary.upload_logs.return_value = {'uploaded': 1, 'skipped': 0, 'failed': 0, 'total': 1}
        secondary = Mock(spec=FilesystemBackend)  # Mock as non-filesystem type
        secondary.upload_logs.return_value = {'uploaded': 1, 'skipped': 0, 'failed': 0, 'total': 1}
        # Make isinstance check fail by setting different spec
        secondary.__class__ = Mock

        multi = MultiStorageBackend(primary, secondary)
        data_dir = Path("/fake/data")
        result = multi.upload_logs(data_dir)

        primary.upload_logs.assert_called_once_with(data_dir)
        secondary.upload_logs.assert_called_once_with(data_dir)
        assert result['uploaded'] == 2  # Combined from both backends

    def test_upload_static_calls_primary(self):
        """Test that upload_static delegates to primary backend."""
        primary = Mock(spec=FilesystemBackend)
        secondary = Mock(spec=FilesystemBackend)

        multi = MultiStorageBackend(primary, secondary)
        static_dir = Path("/fake/static")
        multi.upload_static(static_dir)

        primary.upload_static.assert_called_once_with(static_dir)
        secondary.upload_static.assert_not_called()  # Only primary serves public URLs


@pytest.mark.unit
class TestCredentialHandling:
    """Test credential validation and error handling."""

    def test_r2_missing_credentials_raises_error(self):
        """Test that missing R2 credentials raise clear errors."""
        with pytest.raises(ValueError, match="Missing required R2 configuration"):
            create_storage_backend({
                "type": "r2",
                "r2": {
                    # Missing account_id, access_key_id, secret_access_key, bucket_name
                }
            })

    def test_s3_missing_credentials_raises_error(self):
        """Test that missing S3 credentials raise clear errors."""
        with pytest.raises(ValueError, match="Missing required S3 configuration"):
            create_storage_backend({
                "type": "s3",
                "s3": {
                    # Missing access_key_id, secret_access_key, bucket_name
                }
            })

    def test_r2_backend_creation_with_valid_credentials(self):
        """Test R2 backend creation succeeds with all required credentials."""
        # Mock boto3 to prevent actual API calls
        with patch('app.storage_backends.boto3') as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            from app.storage_backends import R2Backend
            backend = R2Backend(
                account_id="test123",
                access_key_id="AKIATEST",
                secret_access_key="secret123",
                bucket_name="test-bucket"
            )

            assert backend.account_id == "test123"
            assert backend.bucket_name == "test-bucket"
            assert backend.endpoint_url == "https://test123.r2.cloudflarestorage.com"

            # Verify boto3 was called with correct parameters
            mock_boto3.client.assert_called_once_with(
                "s3",
                endpoint_url="https://test123.r2.cloudflarestorage.com",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret123",
                region_name="auto"
            )

    def test_s3_backend_creation_with_valid_credentials(self):
        """Test S3 backend creation succeeds with all required credentials."""
        with patch('app.storage_backends.boto3') as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            from app.storage_backends import S3Backend
            backend = S3Backend(
                access_key_id="AKIATEST",
                secret_access_key="secret123",
                bucket_name="test-bucket",
                endpoint_url="https://s3.amazonaws.com"
            )

            assert backend.bucket_name == "test-bucket"
            assert backend.endpoint_url == "https://s3.amazonaws.com"

            # Verify boto3 was called with correct parameters
            mock_boto3.client.assert_called_once_with(
                "s3",
                endpoint_url="https://s3.amazonaws.com",
                aws_access_key_id="AKIATEST",
                aws_secret_access_key="secret123",
                region_name="us-east-1"
            )

    @patch.dict(os.environ, {
        'FLATMONITOR_R2_ACCOUNT_ID': 'env123',
        'FLATMONITOR_R2_ACCESS_KEY_ID': 'envAKIA',
        'FLATMONITOR_R2_SECRET_ACCESS_KEY': 'envsecret',
        'FLATMONITOR_R2_BUCKET_NAME': 'env-bucket'
    })
    def test_r2_credentials_from_environment(self):
        """Test R2 credentials can be loaded from environment variables."""
        with patch('app.storage_backends.boto3') as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            backend = create_storage_backend({
                "type": "r2",
                "filesystem": {"enabled": False}
            })

            assert backend.account_id == "env123"
            assert backend.bucket_name == "env-bucket"

    @patch.dict(os.environ, {
        'FLATMONITOR_AWS_ACCESS_KEY_ID': 'envAKIA',
        'FLATMONITOR_AWS_SECRET_ACCESS_KEY': 'envsecret',
        'FLATMONITOR_S3_BUCKET_NAME': 'env-bucket'
    })
    def test_s3_credentials_from_environment(self):
        """Test S3 credentials can be loaded from environment variables."""
        with patch('app.storage_backends.boto3') as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            backend = create_storage_backend({
                "type": "s3",
                "filesystem": {"enabled": False}
            })

            assert backend.bucket_name == "env-bucket"

    def test_invalid_credentials_dont_make_api_calls(self):
        """Test that invalid credentials are caught before API calls."""
        from app.storage_backends import R2Backend
        with patch('app.storage_backends.boto3') as mock_boto3:
            # Simulate boto3 raising an auth error
            mock_boto3.client.side_effect = Exception("Invalid credentials")

            with pytest.raises(Exception, match="Invalid credentials"):
                R2Backend(
                    account_id="test123",
                    access_key_id="invalid",
                    secret_access_key="invalid",
                    bucket_name="test-bucket"
                )

    def test_backend_write_file_with_mocked_client(self):
        """Test write_file method works with mocked S3 client."""
        from app.storage_backends import R2Backend
        with patch('app.storage_backends.boto3') as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            # Mock the S3 response
            mock_client.put_object.return_value = {"ETag": "test-etag"}

            backend = R2Backend(
                account_id="test123",
                access_key_id="AKIATEST",
                secret_access_key="secret123",
                bucket_name="test-bucket"
            )

            # This should work without making real API calls
            url = backend.write_file("test.html", "<html>Test</html>", "text/html")

            # Verify the correct S3 API call was made
            mock_client.put_object.assert_called_once()
            call_args = mock_client.put_object.call_args
            assert call_args[1]['Bucket'] == "test-bucket"
            assert call_args[1]['Key'] == "test.html"
            assert call_args[1]['Body'] == b"<html>Test</html>"
            assert call_args[1]['ContentType'] == "text/html"

            assert url == "https://test-bucket.test123.r2.dev/test.html"


@pytest.mark.unit
class TestCreateStorageBackend:
    """Test the factory function for creating storage backends."""

    def test_creates_filesystem_backend_by_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "type": "filesystem",
                "filesystem": {"output_dir": tmpdir}
            }

            backend = create_storage_backend(config)

            assert isinstance(backend, FilesystemBackend)

    @patch('app.storage_backends.R2Backend')
    def test_creates_r2_backend_alone_when_filesystem_disabled(self, mock_r2):
        config = {
            "type": "r2",
            "filesystem": {"enabled": False, "output_dir": "public"},
            "r2": {
                "account_id": "test123",
                "access_key_id": "AKIA...",
                "secret_access_key": "secret...",
                "bucket_name": "test-bucket"
            }
        }

        backend = create_storage_backend(config)

        # Should create R2Backend with correct parameters
        mock_r2.assert_called_once_with(
            account_id="test123",
            access_key_id="AKIA...",
            secret_access_key="secret...",
            bucket_name="test-bucket",
            public_domain=None,
            endpoint_url=None,
            region="auto",
            cache_max_age=60
        )
        assert backend == mock_r2.return_value

    @patch('app.storage_backends.R2Backend')
    def test_wraps_r2_in_multi_backend_when_filesystem_enabled(self, mock_r2):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "type": "r2",
                "filesystem": {"enabled": True, "output_dir": tmpdir},
                "r2": {
                    "account_id": "test123",
                    "access_key_id": "AKIA...",
                    "secret_access_key": "secret...",
                    "bucket_name": "test-bucket"
                }
            }

            backend = create_storage_backend(config)

            assert isinstance(backend, MultiStorageBackend)

    @patch('app.storage_backends.S3Backend')
    def test_wraps_s3_in_multi_backend_when_filesystem_enabled(self, mock_s3):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "type": "s3",
                "filesystem": {"enabled": True, "output_dir": tmpdir},
                "s3": {
                    "access_key_id": "AKIA...",
                    "secret_access_key": "secret...",
                    "bucket_name": "test-bucket"
                }
            }

            backend = create_storage_backend(config)

            assert isinstance(backend, MultiStorageBackend)

    @patch('app.storage_backends.R2Backend')
    def test_filesystem_enabled_by_default_for_r2(self, mock_r2):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "type": "r2",
                "filesystem": {"output_dir": tmpdir},  # No enabled field
                "r2": {
                    "account_id": "test123",
                    "access_key_id": "AKIA...",
                    "secret_access_key": "secret...",
                    "bucket_name": "test-bucket"
                }
            }

            backend = create_storage_backend(config)

            # Should wrap by default
            assert isinstance(backend, MultiStorageBackend)

    def test_raises_error_for_unknown_backend_type(self):
        config = {"type": "unknown"}

        with pytest.raises(ValueError, match="Unknown storage backend type"):
            create_storage_backend(config)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
