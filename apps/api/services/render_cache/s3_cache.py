"""Content-addressed S3 cache for rendered diagram and flow exports."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from typing import Any

import structlog

from apps.api.services.render_cache.rasterizer import rasterize_svg

logger = structlog.get_logger(__name__)

_CONTENT_TYPES: dict[str, str] = {
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
}


def _sanitize_segment(value: Any, fallback: str) -> str:
    """Sanitize an S3 key segment to alphanumeric, dash, and underscore."""
    cleaned = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in str(value)
    ).strip("-")
    return cleaned or fallback


def _normalize_fmt(fmt: str) -> str:
    fmt_lower = (fmt or "").strip().lower()
    return "jpg" if fmt_lower == "jpeg" else fmt_lower


def compute_source_sha256(source_payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest from a canonicalized payload."""
    canonical = json.dumps(
        source_payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_render_cache_key(
    *,
    tenant_id: int | str,
    kind: str,
    resource_id: int | str,
    source_sha256: str,
    fmt: str,
    transparent: bool = True,
    bg: str = "#ffffff",
) -> str:
    """Build a tenant-isolated, content-addressed S3 key for a rendered export."""
    norm_fmt = _normalize_fmt(fmt)
    ext = norm_fmt or "bin"
    if transparent and norm_fmt != "jpg":
        bg_key = "transparent"
    else:
        raw_bg = (bg or "#ffffff").strip().lstrip("#").lower()
        bg_key = _sanitize_segment(raw_bg, "ffffff")

    safe_tenant = _sanitize_segment(tenant_id, "unknown")
    safe_kind = _sanitize_segment(kind, "resource")
    safe_resource = _sanitize_segment(resource_id, "0")
    safe_hash = _sanitize_segment(source_sha256, "0")
    return (
        f"render-cache/{safe_tenant}/{safe_kind}/{safe_resource}/"
        f"{safe_hash}/{norm_fmt}_{bg_key}.{ext}"
    )


def _compute_etag(payload_bytes: bytes) -> str:
    """Compute a deterministic HTTP ETag from rendered payload bytes."""
    return f'"{hashlib.sha256(payload_bytes).hexdigest()}"'


def _get_s3_config() -> tuple[str, Any | None]:
    """Return ``(bucket, boto3_client)`` from env, or ``("", None)`` if unconfigured."""
    bucket = (os.getenv("ELDER_S3_BUCKET") or os.getenv("RUNS_S3_BUCKET") or "").strip()
    if not bucket:
        return "", None

    import boto3
    from botocore.config import Config

    endpoint = (
        os.getenv("ELDER_S3_ENDPOINT") or os.getenv("RUNS_S3_ENDPOINT") or ""
    ).strip() or None
    region = (
        os.getenv("ELDER_S3_REGION")
        or os.getenv("RUNS_S3_REGION")
        or os.getenv("AWS_REGION")
        or "us-east-1"
    ).strip()
    access_key = (
        os.getenv("ELDER_S3_ACCESS_KEY_ID")
        or os.getenv("RUNS_S3_ACCESS_KEY_ID")
        or os.getenv("AWS_ACCESS_KEY_ID")
    )
    secret_key = (
        os.getenv("ELDER_S3_SECRET_ACCESS_KEY")
        or os.getenv("RUNS_S3_SECRET_ACCESS_KEY")
        or os.getenv("AWS_SECRET_ACCESS_KEY")
    )
    path_style_raw = os.getenv("ELDER_S3_PATH_STYLE")
    path_style = (
        bool(endpoint)
        if path_style_raw is None or path_style_raw.strip() == ""
        else path_style_raw.strip().lower() in ("1", "true", "yes")
    )

    cfg_kwargs: dict[str, Any] = {"signature_version": "s3v4"}
    if path_style:
        cfg_kwargs["s3"] = {"addressing_style": "path"}
    client_kwargs: dict[str, Any] = {
        "region_name": region,
        "config": Config(**cfg_kwargs),
    }
    if endpoint:
        client_kwargs["endpoint_url"] = endpoint
    if access_key and secret_key:
        client_kwargs["aws_access_key_id"] = access_key
        client_kwargs["aws_secret_access_key"] = secret_key

    return bucket, boto3.client("s3", **client_kwargs)


def _is_not_found_error(exc: Exception) -> bool:
    """Return True if an S3 exception represents a cache miss (NoSuchKey / 404)."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("NoSuchKey", "404", "NotFound") or status == 404:
            return True
    return False


def get_or_render(
    tenant_id: int | str,
    kind: str,
    resource_id: int | str,
    source_payload: Any,
    fmt: str,
    render_svg_fn: Callable[[], str],
    transparent: bool = True,
    bg: str = "#ffffff",
    *,
    s3_client: Any | None = None,
    bucket: str | None = None,
) -> tuple[bytes, str, bool]:
    """Fetch a rendered export from S3 cache or render, store, and return it.

    Args:
        tenant_id: Tenant identifier for strict S3 key isolation.
        kind: Resource kind (e.g. ``"diagram"`` or ``"flow"``).
        resource_id: Resource identifier.
        source_payload: Canonicalizable payload used to compute ``source_sha256``.
        fmt: Output format (``"svg"``, ``"png"``, or ``"jpg"``).
        render_svg_fn: Zero-arg callable returning the SVG string on cache miss.
        transparent: Preserve alpha transparency for SVG/PNG when ``True``.
        bg: Solid background color when ``transparent=False`` or ``fmt="jpg"``.
        s3_client: Optional injected boto3 S3 client (primarily for testing).
        bucket: Optional bucket override (primarily for testing).

    Returns:
        Tuple of ``(payload_bytes, etag, cache_hit)``.
    """
    norm_fmt = _normalize_fmt(fmt)
    source_sha256 = compute_source_sha256(source_payload)
    key = build_render_cache_key(
        tenant_id=tenant_id,
        kind=kind,
        resource_id=resource_id,
        source_sha256=source_sha256,
        fmt=norm_fmt,
        transparent=transparent,
        bg=bg,
    )

    resolved_bucket = (bucket or "").strip() if bucket is not None else ""
    client = s3_client
    if client is None or not resolved_bucket:
        try:
            env_bucket, env_client = _get_s3_config()
            if not resolved_bucket:
                resolved_bucket = env_bucket
            if client is None:
                client = env_client
        except Exception as exc:
            logger.warning(
                "render_cache_s3_init_failed",
                key=key,
                error=str(exc),
            )
            client = None

    if resolved_bucket and client is not None:
        try:
            resp = client.get_object(Bucket=resolved_bucket, Key=key)
            cached_bytes: bytes = resp["Body"].read()
            etag = _compute_etag(cached_bytes)
            return cached_bytes, etag, True
        except Exception as exc:
            if not _is_not_found_error(exc):
                logger.warning(
                    "render_cache_s3_get_failed",
                    bucket=resolved_bucket,
                    key=key,
                    error=str(exc),
                )

    svg_str = render_svg_fn()
    payload_bytes = rasterize_svg(svg_str, fmt=norm_fmt, transparent=transparent, bg=bg)
    etag = _compute_etag(payload_bytes)

    if resolved_bucket and client is not None:
        try:
            client.put_object(
                Bucket=resolved_bucket,
                Key=key,
                Body=payload_bytes,
                ContentType=_CONTENT_TYPES.get(norm_fmt, "application/octet-stream"),
                Metadata={
                    "source_sha256": source_sha256,
                    "kind": str(kind),
                    "resource_id": str(resource_id),
                },
            )
        except Exception as exc:
            logger.warning(
                "render_cache_s3_put_failed",
                bucket=resolved_bucket,
                key=key,
                error=str(exc),
            )
    else:
        logger.warning(
            "render_cache_s3_unconfigured",
            key=key,
        )

    return payload_bytes, etag, False
