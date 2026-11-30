"""S3-compatible object upload, signed by hand.

No cloud SDK: the application layer stays portable across MinIO, Ceph, R2, Wasabi
and S3 itself, which is the same reason nothing else here imports boto3. SigV4 is
about eighty lines of hmac and the alternative is a 40MB dependency for one PUT.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

import httpx
from django.conf import settings

ALGORITHM = "AWS4-HMAC-SHA256"
SERVICE = "s3"
TIMEOUT = 60.0


class StorageNotConfigured(RuntimeError):
    """No bucket or credentials. The caller turns this into a 503."""


@dataclass(frozen=True)
class Config:
    endpoint: str
    bucket: str
    region: str
    access_key: str
    secret_key: str
    session_token: str = ""
    prefix: str = "focus"

    @property
    def configured(self) -> bool:
        return bool(self.endpoint and self.bucket and self.access_key and self.secret_key)


def config() -> Config:
    """Settings first, environment second.

    Read this way so object storage can be configured without a settings change;
    a deployment that sets these in Django settings still wins.
    """

    def value(name: str, default: str = "") -> str:
        return str(getattr(settings, name, None) or os.environ.get(name, default))

    return Config(
        endpoint=value("FOCUS_S3_ENDPOINT").rstrip("/"),
        bucket=value("FOCUS_S3_BUCKET"),
        region=value("FOCUS_S3_REGION", "us-east-1"),
        access_key=value("FOCUS_S3_ACCESS_KEY"),
        secret_key=value("FOCUS_S3_SECRET_KEY"),
        session_token=value("FOCUS_S3_SESSION_TOKEN"),
        prefix=value("FOCUS_S3_PREFIX", "focus"),
    )


def put_object(key: str, body: bytes, content_type: str, cfg: Config | None = None) -> str:
    """Upload one object and return its s3:// URI."""
    cfg = cfg or config()
    if not cfg.configured:
        raise StorageNotConfigured(
            "Object storage is not configured (FOCUS_S3_ENDPOINT, FOCUS_S3_BUCKET, "
            "FOCUS_S3_ACCESS_KEY, FOCUS_S3_SECRET_KEY)."
        )

    # Path style, not virtual-hosted: MinIO and Ceph are usually deployed on a
    # single host with no per-bucket DNS.
    path = f"/{cfg.bucket}/{key.lstrip('/')}"
    url = f"{cfg.endpoint}{path}"
    host = httpx.URL(url).netloc.decode()
    now = datetime.now(UTC)
    headers = _signed_headers(cfg, "PUT", path, body, host, now)
    headers["content-type"] = content_type

    with httpx.Client(timeout=TIMEOUT) as client:
        response = client.put(url, content=body, headers=headers)
    response.raise_for_status()
    return f"s3://{cfg.bucket}/{key.lstrip('/')}"


def _signed_headers(
    cfg: Config, method: str, path: str, body: bytes, host: str, now: datetime
) -> dict[str, str]:
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()

    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if cfg.session_token:
        headers["x-amz-security-token"] = cfg.session_token

    signed = ";".join(sorted(headers))
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    canonical_request = "\n".join(
        [
            method,
            # `/` is a path separator here, so it must survive percent-encoding.
            quote(path, safe="/~"),
            "",
            canonical_headers,
            signed,
            payload_hash,
        ]
    )

    scope = f"{datestamp}/{cfg.region}/{SERVICE}/aws4_request"
    to_sign = "\n".join(
        [
            ALGORITHM,
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    signature = hmac.new(
        _signing_key(cfg.secret_key, datestamp, cfg.region), to_sign.encode(), hashlib.sha256
    ).hexdigest()

    headers["authorization"] = (
        f"{ALGORITHM} Credential={cfg.access_key}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )
    return headers


def _signing_key(secret: str, datestamp: str, region: str) -> bytes:
    key = f"AWS4{secret}".encode()
    for part in (datestamp, region, SERVICE, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


__all__ = ["Config", "StorageNotConfigured", "config", "put_object"]
