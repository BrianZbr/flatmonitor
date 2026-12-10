"""
FlatMonitor - Storage Backends

Pluggable storage backends for the generated HTML dashboard.
Supports local filesystem (default) and R2/S3-compatible object storage.
"""

import os
import hashlib
import shutil
import logging
import mimetypes
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Dict
from datetime import datetime, timezone

try:
    import boto3
    from botocore.exceptions import ClientError
    BOTO3_AVAILABLE = True
except ImportError:
    BOTO3_AVAILABLE = False


class StorageBackend(ABC):
    """Abstract base class for storage backends."""

    @abstractmethod
    def write_file(self, relative_path: str, content: str, content_type: str = "text/html") -> str:
        """
        Write file and return public URL.

        Args:
            relative_path: Path relative to storage root (e.g., "index.html", "site/mysite.html")
            content: File content as string
            content_type: MIME type of the content

        Returns:
            Public URL to access the file
        """
        pass

    @abstractmethod
    def get_public_url(self, relative_path: str) -> str:
        """Get the public URL for a file without writing."""
        pass

    @abstractmethod
    def upload_logs(self, data_dir: Path) -> dict:
        """Upload log files from data/live/ to storage. Called after dashboard build.
        
        Returns:
            dict with 'uploaded', 'skipped', 'failed', 'total' counts
        """
        pass

    @abstractmethod
    def get_log_public_url(self, site_id: str, domain_name: str) -> str:
        """Get the public URL for a log file."""
        pass

    @abstractmethod
    def get_archive_log_public_url(self, site_id: str, domain_name: str, date: str) -> str:
        """Get the public URL for an archived log file. Date format: YYYY-MM-DD."""
        pass

    @abstractmethod
    def upload_assets(self, assets_dir: Path) -> None:
        """Upload static assets (images, etc.) from assets_dir to storage."""
        pass

    @abstractmethod
    def upload_static(self, static_dir: Path) -> None:
        """Upload static files (CSS, JS) from static_dir to storage."""
        pass


class FilesystemBackend(StorageBackend):
    """Default filesystem storage backend."""

    def __init__(self, output_dir: str = "public"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def write_file(self, relative_path: str, content: str, content_type: str = "text/html") -> str:
        """Write file to local filesystem."""
        output_path = self.output_dir / relative_path
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)

        return str(output_path.resolve())

    def get_public_url(self, relative_path: str) -> str:
        """Get local filesystem path as URL."""
        output_path = self.output_dir / relative_path
        return str(output_path.resolve())

    def upload_logs(self, data_dir: Path) -> dict:
        """Copy logs to public directory for serving.
        
        Returns:
            Status dict with copy results
        """
        # Create logs directory in public
        public_logs_dir = self.output_dir / "logs"
        public_logs_dir.mkdir(parents=True, exist_ok=True)
        
        copied = 0
        
        # Copy live logs
        live_dir = data_dir / "live"
        if live_dir.exists():
            for site_dir in live_dir.iterdir():
                if site_dir.is_dir():
                    public_site_dir = public_logs_dir / site_dir.name
                    public_site_dir.mkdir(parents=True, exist_ok=True)
                    
                    for log_file in site_dir.glob("*.log"):
                        if self._sync_file(log_file, public_site_dir / log_file.name):
                            copied += 1
        
        # Copy archive logs
        archive_dir = data_dir / "archive"
        public_archive_dir = self.output_dir / "logs" / "archive"
        # Drop public copies of months that Storage.cleanup() removed from
        # data/archive, so retention_days also bounds the served output.
        # Guard: if the source archive is missing or has no month dirs, skip
        # pruning entirely -- a bad mount or a data/ pointed at the wrong
        # place must not wipe the public archive on one rebuild.
        source_months = (
            {month_dir.name for month_dir in archive_dir.iterdir() if month_dir.is_dir()}
            if archive_dir.is_dir() else set()
        )
        if public_archive_dir.exists():
            public_month_dirs = [d for d in public_archive_dir.iterdir() if d.is_dir()]
            if not source_months:
                if public_month_dirs:
                    logging.getLogger(__name__).warning(
                        f"Skipping public archive prune: {archive_dir} is missing or empty, "
                        f"keeping {len(public_month_dirs)} public month(s)"
                    )
            else:
                for public_month_dir in public_month_dirs:
                    if public_month_dir.name not in source_months:
                        shutil.rmtree(public_month_dir)
                        logging.getLogger(__name__).info(f"Pruned public archive: {public_month_dir.name}")
        if archive_dir.exists():
            public_archive_dir.mkdir(parents=True, exist_ok=True)
            
            for month_dir in archive_dir.iterdir():
                if month_dir.is_dir():
                    public_month_dir = public_archive_dir / month_dir.name
                    public_month_dir.mkdir(parents=True, exist_ok=True)
                    
                    for site_dir in month_dir.iterdir():
                        if site_dir.is_dir():
                            public_site_dir = public_month_dir / site_dir.name
                            public_site_dir.mkdir(parents=True, exist_ok=True)
                            
                            for log_file in site_dir.glob("*.log"):
                                if self._sync_file(log_file, public_site_dir / log_file.name):
                                    copied += 1
        
        return {'uploaded': copied, 'skipped': 0, 'failed': 0, 'total': copied}

    @staticmethod
    def _sync_file(src: Path, dest: Path) -> bool:
        """Copy src to dest unless dest already matches (size and mtime).

        upload_logs() runs on every dashboard rebuild, and archived months never
        change, so re-copying them each time only costs I/O. copy2 preserves mtime,
        which makes size + mtime a reliable check for these append-only files.

        Returns:
            True if the file was copied, False if it was already up to date.
        """
        src_stat = src.stat()
        try:
            dest_stat = dest.stat()
            if (dest_stat.st_size == src_stat.st_size
                    and int(dest_stat.st_mtime) == int(src_stat.st_mtime)):
                return False
        except FileNotFoundError:
            pass
        shutil.copy2(src, dest)
        return True

    def get_log_public_url(self, site_id: str, domain_name: str) -> str:
        """Return relative URL path to log file from site page."""
        # Site pages are in public/, logs are now copied to public/logs/
        return f"logs/{site_id}/{domain_name}.log"

    def get_archive_log_public_url(self, site_id: str, domain_name: str, date: str) -> str:
        """Return relative URL path to archived log file from site page."""
        return f"logs/archive/{date}/{site_id}/{domain_name}.log"

    def upload_assets(self, assets_dir: Path) -> None:
        """No-op for filesystem backend - assets are already local."""
        pass

    def upload_static(self, static_dir: Path) -> None:
        """No-op for filesystem backend - static files are already local."""
        pass


class R2Backend(StorageBackend):
    """
    Cloudflare R2 storage backend.

    Uses S3-compatible API via boto3.
    Supports environment variables for credentials with config YAML overrides.
    """

    def __init__(
        self,
        account_id: str,
        access_key_id: str,
        secret_access_key: str,
        bucket_name: str,
        public_domain: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        region: str = "auto",
        cache_max_age: int = 60
    ):
        if not BOTO3_AVAILABLE:
            raise ImportError("boto3 is required for R2 backend. Install with: pip install boto3")

        self.account_id = account_id
        self.bucket_name = bucket_name
        self.public_domain = public_domain
        self.cache_max_age = cache_max_age

        # Use provided endpoint or construct from account_id
        if endpoint_url:
            self.endpoint_url = endpoint_url
        else:
            self.endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"

        # Initialize S3 client for R2
        self.s3_client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region
        )

        # Content deduplication cache: path -> hash
        self._content_cache: Dict[str, str] = {}

    def write_file(self, relative_path: str, content: str, content_type: str = "text/html") -> str:
        """
        Upload file to R2 with content deduplication.

        Skips upload if content hasn't changed (based on hash).
        """
        # Calculate content hash for deduplication
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        # Check if content changed
        if relative_path in self._content_cache:
            if self._content_cache[relative_path] == content_hash:
                # Content unchanged, skip upload
                return self.get_public_url(relative_path)

        # Prepare metadata (boto3 uses camelCase, custom metadata goes in Metadata dict)
        metadata = {
            "flatmonitor-generated": datetime.now(timezone.utc).isoformat(),
            "content-hash": content_hash
        }

        try:
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=relative_path,
                Body=content.encode("utf-8"),
                ContentType=content_type,
                CacheControl=f"max-age=10, public",
                Metadata=metadata
            )

            # Update cache
            self._content_cache[relative_path] = content_hash

        except ClientError as e:
            raise RuntimeError(f"Failed to upload {relative_path} to R2: {e}") from e

        return self.get_public_url(relative_path)

    def get_public_url(self, relative_path: str) -> str:
        """Get public URL for file."""
        if self.public_domain:
            # Custom domain (e.g., https://status.yourdomain.com/index.html)
            base = self.public_domain.rstrip("/")
            return f"{base}/{relative_path}"
        else:
            # R2.dev subdomain
            return f"https://{self.bucket_name}.{self.account_id}.r2.dev/{relative_path}"

    def file_exists(self, relative_path: str) -> bool:
        """Check if file exists in bucket."""
        try:
            self.s3_client.head_object(Bucket=self.bucket_name, Key=relative_path)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            raise

    def upload_logs(self, data_dir: Path) -> dict:
        """Upload log files from data/live/ to R2 storage.
        
        Returns:
            dict with 'uploaded', 'skipped', 'failed', 'total' counts
        """
        live_dir = data_dir / "live"
        if not live_dir.exists():
            return {'uploaded': 0, 'skipped': 0, 'failed': 0, 'total': 0}

        logger = logging.getLogger(__name__)
        uploaded_count = 0
        skipped_count = 0
        failed_count = 0
        total_count = 0

        for site_dir in live_dir.iterdir():
            if not site_dir.is_dir():
                continue

            site_id = site_dir.name
            for log_file in site_dir.glob("*.log"):
                total_count += 1
                try:
                    with open(log_file, "rb") as f:
                        content = f.read()

                    if not content:
                        continue

                    from app.models import get_log_filename
                    domain_name = get_log_filename(site_id, log_file.stem)
                    key = f"logs/{site_id}/{domain_name}.log"

                    content_hash = hashlib.sha256(content).hexdigest()

                    cache_key = f"log:{key}"
                    if cache_key in self._content_cache:
                        if self._content_cache[cache_key] == content_hash:
                            skipped_count += 1
                            continue

                    self.s3_client.put_object(
                        Bucket=self.bucket_name,
                        Key=key,
                        Body=content,
                        ContentType="text/plain",
                        CacheControl="max-age=60, public",
                        Metadata={
                            "flatmonitor-generated": datetime.now(timezone.utc).isoformat(),
                            "content-hash": content_hash
                        }
                    )

                    self._content_cache[cache_key] = content_hash
                    uploaded_count += 1
                    logger.info(f"Uploaded log: {key}")

                except Exception as e:
                    failed_count += 1
                    logger.warning(f"Failed to upload log {log_file}: {e}")

        archive_dir = data_dir / "archive"
        if archive_dir.exists():
            for date_dir in archive_dir.iterdir():
                if not date_dir.is_dir():
                    continue
                date = date_dir.name
                for site_dir in date_dir.iterdir():
                    if not site_dir.is_dir():
                        continue
                    site_id = site_dir.name
                    for log_file in site_dir.glob("*.log"):
                        total_count += 1
                        try:
                            with open(log_file, "rb") as f:
                                content = f.read()
                            if not content:
                                continue
                            from app.models import get_log_filename
                            domain_name = get_log_filename(site_id, log_file.stem)
                            key = f"logs/archive/{date}/{site_id}/{domain_name}.log"
                            content_hash = hashlib.sha256(content).hexdigest()
                            cache_key = f"log:{key}"
                            if cache_key in self._content_cache:
                                if self._content_cache[cache_key] == content_hash:
                                    skipped_count += 1
                                    continue
                            self.s3_client.put_object(
                                Bucket=self.bucket_name,
                                Key=key,
                                Body=content,
                                ContentType="text/plain",
                                CacheControl="max-age=3600, public",
                                Metadata={
                                    "flatmonitor-generated": datetime.now(timezone.utc).isoformat(),
                                    "content-hash": content_hash,
                                    "archive-date": date
                                }
                            )
                            self._content_cache[cache_key] = content_hash
                            uploaded_count += 1
                            logger.info(f"Uploaded archive log: {key}")
                        except Exception as e:
                            failed_count += 1
                            logger.warning(f"Failed to upload archive {log_file}: {e}")

        logger.info(f"Log upload complete: {uploaded_count} uploaded, {skipped_count} skipped, {failed_count} failed (total: {total_count})")
        return {'uploaded': uploaded_count, 'skipped': skipped_count, 'failed': failed_count, 'total': total_count}

    def get_log_public_url(self, site_id: str, domain_name: str) -> str:
        """Get the public URL for a log file in R2."""
        from app.models import get_log_filename
        key = f"logs/{site_id}/{get_log_filename(site_id, domain_name)}.log"
        return self.get_public_url(key)

    def get_archive_log_public_url(self, site_id: str, domain_name: str, date: str) -> str:
        """Get the public URL for an archived log file in R2."""
        from app.models import get_log_filename
        key = f"logs/archive/{date}/{site_id}/{get_log_filename(site_id, domain_name)}.log"
        return self.get_public_url(key)

    def upload_assets(self, assets_dir: Path) -> None:
        """Upload static assets (images, etc.) from assets_dir to R2 storage."""
        logger = logging.getLogger(__name__)

        if not assets_dir.exists():
            logger.warning(f"Assets directory does not exist: {assets_dir}")
            return

        logger.info(f"Scanning assets directory: {assets_dir}")
        uploaded_count = 0
        skipped_count = 0
        file_count = 0

        for asset_file in assets_dir.iterdir():
            if not asset_file.is_file():
                logger.debug(f"Skipping non-file: {asset_file}")
                continue

            file_count += 1
            try:
                # Read file content
                with open(asset_file, "rb") as f:
                    content = f.read()

                if not content:
                    logger.warning(f"Empty file, skipping: {asset_file.name}")
                    continue

                # Upload to R2 with path: assets/{filename}
                key = f"assets/{asset_file.name}"
                public_url = self.get_public_url(key)

                # Calculate hash for deduplication
                content_hash = hashlib.sha256(content).hexdigest()

                # Check if content changed (using cache)
                cache_key = f"asset:{key}"
                if cache_key in self._content_cache:
                    if self._content_cache[cache_key] == content_hash:
                        logger.debug(f"Asset unchanged, skipping: {key}")
                        skipped_count += 1
                        continue  # Skip unchanged files

                # Guess content type
                content_type, _ = mimetypes.guess_type(str(asset_file))
                if not content_type:
                    content_type = "application/octet-stream"

                logger.info(f"Uploading asset: {key} ({len(content)} bytes, type: {content_type})")

                # Upload to R2
                self.s3_client.put_object(
                    Bucket=self.bucket_name,
                    Key=key,
                    Body=content,
                    ContentType=content_type,
                    CacheControl="max-age=3600, public",
                    Metadata={
                        "flatmonitor-generated": datetime.now(timezone.utc).isoformat(),
                        "content-hash": content_hash
                    }
                )

                # Update cache
                self._content_cache[cache_key] = content_hash
                uploaded_count += 1
                logger.info(f"Asset uploaded: {public_url}")

            except Exception as e:
                logger.error(f"Failed to upload asset {asset_file}: {e}")

        logger.info(f"Asset upload complete: {uploaded_count} uploaded, {skipped_count} skipped, {file_count} files scanned")

    def upload_static(self, static_dir: Path) -> None:
        """Upload static files (CSS, JS) from static_dir to R2 storage."""
        logger = logging.getLogger(__name__)

        if not static_dir.exists():
            logger.warning(f"Static directory does not exist: {static_dir}")
            return

        uploaded_count = 0
        skipped_count = 0

        for static_file in static_dir.rglob("*"):
            if not static_file.is_file():
                continue

            try:
                with open(static_file, "rb") as f:
                    content = f.read()

                if not content:
                    continue

                # Calculate relative path from static_dir root
                rel_path = static_file.relative_to(static_dir)
                key = f"static/{rel_path}"

                content_hash = hashlib.sha256(content).hexdigest()
                cache_key = f"static:{key}"
                if cache_key in self._content_cache:
                    if self._content_cache[cache_key] == content_hash:
                        skipped_count += 1
                        continue

                content_type, _ = mimetypes.guess_type(str(static_file))
                if not content_type:
                    content_type = "application/octet-stream"

                self.s3_client.put_object(
                    Bucket=self.bucket_name,
                    Key=key,
                    Body=content,
                    ContentType=content_type,
                    CacheControl="max-age=3600, public",
                    Metadata={
                        "flatmonitor-generated": datetime.now(timezone.utc).isoformat(),
                        "content-hash": content_hash
                    }
                )

                self._content_cache[cache_key] = content_hash
                uploaded_count += 1
                logger.info(f"Static file uploaded: {key}")

            except Exception as e:
                logger.error(f"Failed to upload static file {static_file}: {e}")

        logger.info(f"Static upload complete: {uploaded_count} uploaded, {skipped_count} skipped")


class S3Backend(R2Backend):
    """
    AWS S3 storage backend (or any S3-compatible service).

    Inherits from R2Backend since the API is identical.
    Just requires explicit endpoint_url for non-AWS S3 services.
    """

    def __init__(
        self,
        access_key_id: str,
        secret_access_key: str,
        bucket_name: str,
        region: str = "us-east-1",
        endpoint_url: Optional[str] = None,
        public_domain: Optional[str] = None,
        cache_max_age: int = 60
    ):
        if not BOTO3_AVAILABLE:
            raise ImportError("boto3 is required for S3 backend. Install with: pip install boto3")

        # For AWS S3, don't provide endpoint_url (uses standard AWS endpoints)
        # For S3-compatible services (MinIO, etc.), provide custom endpoint_url

        self.bucket_name = bucket_name
        self.public_domain = public_domain
        self.cache_max_age = cache_max_age

        # Initialize S3 client
        client_kwargs = {
            "aws_access_key_id": access_key_id,
            "aws_secret_access_key": secret_access_key,
            "region_name": region
        }
        if endpoint_url:
            client_kwargs["endpoint_url"] = endpoint_url

        self.s3_client = boto3.client("s3", **client_kwargs)
        self.endpoint_url = endpoint_url
        self._content_cache: Dict[str, str] = {}

        # For get_public_url, we need account_id placeholder (not used for AWS S3)
        self.account_id = "s3"

    def get_public_url(self, relative_path: str) -> str:
        """Get public URL for file."""
        if self.public_domain:
            base = self.public_domain.rstrip("/")
            return f"{base}/{relative_path}"
        elif self.endpoint_url:
            # S3-compatible service without custom domain
            return f"{self.endpoint_url}/{self.bucket_name}/{relative_path}"
        else:
            # AWS S3 website endpoint
            return f"https://{self.bucket_name}.s3.amazonaws.com/{relative_path}"


class MultiStorageBackend(StorageBackend):
    """
    Multi-backend storage that writes to both primary and secondary backends.

    Primary backend (e.g., R2/S3) is used for public URLs.
    Secondary backend (filesystem) is for local backup/debugging.
    """

    def __init__(self, primary: StorageBackend, secondary: StorageBackend):
        self.primary = primary
        self.secondary = secondary

    def write_file(self, relative_path: str, content: str, content_type: str = "text/html") -> str:
        """Write file to both backends, return primary URL."""
        # Write to primary (cloud) backend
        primary_url = self.primary.write_file(relative_path, content, content_type)
        # Write to secondary (local) backend
        self.secondary.write_file(relative_path, content, content_type)
        return primary_url

    def get_public_url(self, relative_path: str) -> str:
        """Get public URL from primary backend."""
        return self.primary.get_public_url(relative_path)

    def upload_logs(self, data_dir: Path) -> dict:
        """Upload logs to primary, optionally to secondary if it's not filesystem.
        
        Returns:
            Combined status dict from primary (and secondary if applicable)
        """
        primary_result = self.primary.upload_logs(data_dir)
        # Only upload to secondary if it's a cloud backend (filesystem already has logs locally)
        if not isinstance(self.secondary, FilesystemBackend):
            secondary_result = self.secondary.upload_logs(data_dir)
            # Combine results
            return {
                'uploaded': primary_result.get('uploaded', 0) + secondary_result.get('uploaded', 0),
                'skipped': primary_result.get('skipped', 0) + secondary_result.get('skipped', 0),
                'failed': primary_result.get('failed', 0) + secondary_result.get('failed', 0),
                'total': primary_result.get('total', 0) + secondary_result.get('total', 0)
            }
        return primary_result

    def get_log_public_url(self, site_id: str, domain_name: str) -> str:
        """Get log URL from primary backend."""
        return self.primary.get_log_public_url(site_id, domain_name)

    def get_archive_log_public_url(self, site_id: str, domain_name: str, date: str) -> str:
        """Get archive log URL from primary backend."""
        return self.primary.get_archive_log_public_url(site_id, domain_name, date)

    def upload_assets(self, assets_dir: Path) -> None:
        """Upload assets to primary backend."""
        self.primary.upload_assets(assets_dir)

    def upload_static(self, static_dir: Path) -> None:
        """Upload static files to primary backend."""
        self.primary.upload_static(static_dir)


def create_storage_backend(config: dict) -> StorageBackend:
    """
    Factory function to create appropriate storage backend from config.

    Config format:
    {
        "type": "filesystem" | "r2" | "s3",
        "filesystem": {"output_dir": "public", "enabled": true},
        "r2": {
            "account_id": "..." or "${R2_ACCOUNT_ID}",
            "access_key_id": "..." or "${R2_ACCESS_KEY_ID}",
            "secret_access_key": "..." or "${R2_SECRET_ACCESS_KEY}",
            "bucket_name": "flatmonitor-dashboard",
            "public_domain": "https://status.example.com"  # optional
        },
        "s3": {
            "access_key_id": "...",
            "secret_access_key": "...",
            "bucket_name": "flatmonitor-dashboard",
            "region": "us-east-1",
            "endpoint_url": "...",  # optional, for S3-compatible services
            "public_domain": "..."  # optional
        }
    }

    Environment variables are resolved from ${VAR_NAME} syntax.

    When using r2 or s3 with filesystem.enabled=true, creates a MultiStorageBackend
    that writes to both backends (primary=cloud, secondary=local).
    """
    backend_type = config.get("type", "filesystem")
    fs_config = config.get("filesystem", {})
    filesystem_enabled = fs_config.get("enabled", True)

    if backend_type == "filesystem":
        fs_config = config.get("filesystem", {})
        output_dir = fs_config.get("output_dir", "public")
        return FilesystemBackend(output_dir)

    elif backend_type == "r2":
        r2_config = config.get("r2", {})

        # Resolve environment variables
        account_id = _resolve_env_var(r2_config.get("account_id", "${FLATMONITOR_R2_ACCOUNT_ID}"))
        access_key_id = _resolve_env_var(r2_config.get("access_key_id", "${FLATMONITOR_R2_ACCESS_KEY_ID}"))
        secret_access_key = _resolve_env_var(r2_config.get("secret_access_key", "${FLATMONITOR_R2_SECRET_ACCESS_KEY}"))
        bucket_name = _resolve_env_var(r2_config.get("bucket_name", "${FLATMONITOR_R2_BUCKET_NAME}"))

        if not all([account_id, access_key_id, secret_access_key, bucket_name]):
            missing = []
            details = []
            if not account_id:
                missing.append("account_id")
                val = r2_config.get('account_id', 'N/A')
                details.append(f"  - account_id: '{val}' (set FLATMONITOR_R2_ACCOUNT_ID)")
            if not access_key_id:
                missing.append("access_key_id")
                val = r2_config.get('access_key_id', 'N/A')
                display_val = f"'{val[:8]}...'" if val else 'N/A'
                details.append(f"  - access_key_id: {display_val} (set FLATMONITOR_R2_ACCESS_KEY_ID)")
            if not secret_access_key:
                missing.append("secret_access_key")
                val = r2_config.get('secret_access_key', 'N/A')
                display_val = f"'{val[:8]}...'" if val else 'N/A'
                details.append(f"  - secret_access_key: {display_val} (set FLATMONITOR_R2_SECRET_ACCESS_KEY)")
            if not bucket_name:
                missing.append("bucket_name")
                val = r2_config.get('bucket_name', 'N/A')
                details.append(f"  - bucket_name: '{val}' (set FLATMONITOR_R2_BUCKET_NAME)")

            error_msg = f"Missing required R2 configuration: {', '.join(missing)}\n\n"
            error_msg += "Current values from config:\n"
            error_msg += '\n'.join(details)
            error_msg += "\n\nEnsure these environment variables are set:\n"
            error_msg += "  export FLATMONITOR_R2_ACCOUNT_ID='your_account_id'\n"
            error_msg += "  export FLATMONITOR_R2_ACCESS_KEY_ID='your_access_key'\n"
            error_msg += "  export FLATMONITOR_R2_SECRET_ACCESS_KEY='your_secret_key'\n"
            error_msg += "  export FLATMONITOR_R2_BUCKET_NAME='your_bucket'\n"
            error_msg += "\nOr create a .env file and run: set -a && source .env && set +a"
            raise ValueError(error_msg)

        r2_backend = R2Backend(
            account_id=account_id,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            bucket_name=bucket_name,
            public_domain=r2_config.get("public_domain"),
            endpoint_url=r2_config.get("endpoint_url"),
            region=r2_config.get("region", "auto"),
            cache_max_age=r2_config.get("cache_max_age", 60)
        )

        # Wrap in MultiStorageBackend if filesystem output is also enabled
        if filesystem_enabled:
            output_dir = fs_config.get("output_dir", "public")
            fs_backend = FilesystemBackend(output_dir)
            return MultiStorageBackend(primary=r2_backend, secondary=fs_backend)

        return r2_backend

    elif backend_type == "s3":
        s3_config = config.get("s3", {})

        # Resolve environment variables
        access_key_id = _resolve_env_var(s3_config.get("access_key_id", "${FLATMONITOR_AWS_ACCESS_KEY_ID}"))
        secret_access_key = _resolve_env_var(s3_config.get("secret_access_key", "${FLATMONITOR_AWS_SECRET_ACCESS_KEY}"))
        bucket_name = _resolve_env_var(s3_config.get("bucket_name", "${FLATMONITOR_S3_BUCKET_NAME}"))

        if not all([access_key_id, secret_access_key, bucket_name]):
            missing = []
            details = []
            if not access_key_id:
                missing.append("access_key_id")
                val = s3_config.get('access_key_id', 'N/A')
                display_val = f"'{val[:8]}...'" if val else 'N/A'
                details.append(f"  - access_key_id: {display_val} (set FLATMONITOR_AWS_ACCESS_KEY_ID)")
            if not secret_access_key:
                missing.append("secret_access_key")
                val = s3_config.get('secret_access_key', 'N/A')
                display_val = f"'{val[:8]}...'" if val else 'N/A'
                details.append(f"  - secret_access_key: {display_val} (set FLATMONITOR_AWS_SECRET_ACCESS_KEY)")
            if not bucket_name:
                missing.append("bucket_name")
                val = s3_config.get('bucket_name', 'N/A')
                details.append(f"  - bucket_name: '{val}' (set FLATMONITOR_S3_BUCKET_NAME)")

            error_msg = f"Missing required S3 configuration: {', '.join(missing)}\n\n"
            error_msg += "Current values from config:\n"
            error_msg += '\n'.join(details)
            error_msg += "\n\nEnsure these environment variables are set:\n"
            error_msg += "  export FLATMONITOR_AWS_ACCESS_KEY_ID='your_access_key'\n"
            error_msg += "  export FLATMONITOR_AWS_SECRET_ACCESS_KEY='your_secret_key'\n"
            error_msg += "  export FLATMONITOR_S3_BUCKET_NAME='your_bucket'\n"
            error_msg += "\nOr create a .env file and run: set -a && source .env && set +a"
            raise ValueError(error_msg)

        s3_backend = S3Backend(
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            bucket_name=bucket_name,
            region=s3_config.get("region", "us-east-1"),
            endpoint_url=s3_config.get("endpoint_url"),
            public_domain=s3_config.get("public_domain"),
            cache_max_age=s3_config.get("cache_max_age", 60)
        )

        # Wrap in MultiStorageBackend if filesystem output is also enabled
        if filesystem_enabled:
            output_dir = fs_config.get("output_dir", "public")
            fs_backend = FilesystemBackend(output_dir)
            return MultiStorageBackend(primary=s3_backend, secondary=fs_backend)

        return s3_backend

    else:
        raise ValueError(f"Unknown storage backend type: {backend_type}")


def _resolve_env_var(value: str) -> str:
    """
    Resolve environment variable references in config values.

    Supports ${VAR_NAME} syntax. If the env var is not set and no default
    is provided, returns the original string (which may be empty if it was
    just ${VAR_NAME}).

    Examples:
        "${R2_ACCOUNT_ID}" -> value of R2_ACCOUNT_ID env var
        "${R2_ACCOUNT_ID:-default}" -> env var value or "default"
        "plaintext" -> "plaintext" (unchanged)
    """
    if not isinstance(value, str) or not value.startswith("${") or not value.endswith("}"):
        return value

    # Strip ${ and }
    inner = value[2:-1]

    # Check for default value syntax: ${VAR:-default}
    if ":-" in inner:
        var_name, default = inner.split(":-", 1)
        return os.environ.get(var_name, default)
    else:
        return os.environ.get(inner, "")
