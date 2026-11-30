"""Diagram export endpoints (JSON, SVG, PNG, JPG).

Provides diagram export in multiple formats:
- JSON: Raw diagram content
- SVG: Rendered as SVG markup
- PNG/JPG: Raster exports via render_cache (opt-out kill-switch: elder.disable-diagram-raster-export)
"""

# flake8: noqa: E501

import base64
import hashlib
import html
import io
import json
import logging
import re

from quart import Blueprint, Response, current_app, g, jsonify, request, send_file

from apps.api.auth.decorators import login_required, require_scope
from apps.api.common.flags.posthog_client import flag_enabled
from apps.api.services.render_cache import get_or_render, render_diagram_svg
from apps.api.utils.api_responses import ApiResponse
from apps.api.utils.async_utils import run_in_threadpool

from .diagrams import _can_read_diagram, _get_tenant_id

logger = logging.getLogger(__name__)

export_bp = Blueprint("diagram_export", __name__)

_VALID_EXPORT_FORMATS = ("svg", "png", "jpg", "json")
_RASTER_FORMATS = ("png", "jpg")
_MIME_TYPES = {
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
    "json": "application/json",
}
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def parse_export_options(fmt_lower: str) -> tuple[dict | None, tuple | None]:
    """Parse and validate common export query parameters.

    Args:
        fmt_lower: Normalized lowercase format string.

    Returns:
        Tuple of (options_dict, None) on success, or (None, error_response) on 400.
    """
    transparent_raw = request.args.get("transparent")
    if fmt_lower == "jpg":
        transparent = False
    elif transparent_raw is None:
        transparent = True
    else:
        val = transparent_raw.strip().lower()
        if val in ("true", "1", "yes"):
            transparent = True
        elif val in ("false", "0", "no"):
            transparent = False
        else:
            return None, ApiResponse.error(
                "Invalid 'transparent' parameter; expected boolean", 400
            )

    bg_raw = request.args.get("bg")
    if bg_raw is None or not bg_raw.strip():
        bg = "#ffffff"
    else:
        bg = bg_raw.strip()
        if not _HEX_COLOR_RE.match(bg):
            return None, ApiResponse.error(
                "Invalid 'bg' parameter; expected hex color like #ffffff", 400
            )

    encoding = (request.args.get("encoding") or "raw").strip().lower()
    if encoding not in ("raw", "base64"):
        return None, ApiResponse.error(
            "Invalid 'encoding' parameter; expected 'raw' or 'base64'", 400
        )

    return {"transparent": transparent, "bg": bg, "encoding": encoding}, None


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True if an If-None-Match header matches the given ETag."""
    if not if_none_match:
        return False
    clean_etag = etag.strip().strip('"')
    for part in if_none_match.split(","):
        candidate = part.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        candidate = candidate.strip('"')
        if candidate == clean_etag:
            return True
    return False


async def build_export_response(
    payload_bytes: bytes,
    fmt_lower: str,
    etag: str,
    cached: bool,
    encoding: str,
    filename_prefix: str,
    resource_id: int,
):
    """Build 304, base64 JSON envelope, or raw binary attachment response."""
    clean_etag = etag.strip('"')
    etag_header = f'"{clean_etag}"'
    mime_type = _MIME_TYPES[fmt_lower]

    if _etag_matches(request.headers.get("If-None-Match"), clean_etag):
        return Response(
            status=304,
            headers={
                "ETag": etag_header,
                "Cache-Control": "private, max-age=0, must-revalidate",
            },
        )

    if encoding == "base64":
        resp = jsonify(
            {
                "format": fmt_lower,
                "mime_type": mime_type,
                "encoding": "base64",
                "data": base64.b64encode(payload_bytes).decode("ascii"),
                "etag": clean_etag,
                "cached": bool(cached),
            }
        )
        resp.status_code = 200
        resp.headers["ETag"] = etag_header
        resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
        return resp

    resp = await send_file(
        io.BytesIO(payload_bytes),
        mimetype=mime_type,
        as_attachment=True,
        attachment_filename=f"{filename_prefix}-{resource_id}.{fmt_lower}",
    )
    resp.headers["ETag"] = etag_header
    resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    return resp


def _build_svg_from_content(content_json):
    """Build SVG markup from diagram content (dependency-free).

    Args:
        content_json: Diagram content with nodes and edges

    Returns:
        SVG markup as string
    """
    if not isinstance(content_json, dict):
        return _svg_empty()

    nodes = content_json.get("nodes") or []
    edges = content_json.get("edges") or []

    # SVG parameters
    svg_width = 1200
    svg_height = 800
    margin = 40
    node_width = 120
    node_height = 60

    # Build SVG elements
    svg_elements = []

    # Add nodes
    for node in nodes:
        try:
            if not isinstance(node, dict):
                continue

            node_id = node.get("id", "")
            x = node.get("x", 100)
            y = node.get("y", 100)
            width = node.get("width", node_width)
            height = node.get("height", node_height)
            label = html.escape(str(node.get("label", node_id)))

            # Clamp to reasonable bounds to avoid massive SVGs
            x = max(0, min(x, svg_width - margin))
            y = max(0, min(y, svg_height - margin))
            width = max(40, min(width, 300))
            height = max(30, min(height, 200))

            # Add node rect
            svg_elements.append(
                f'  <rect x="{x}" y="{y}" width="{width}" height="{height}" '
                f'fill="#e8f4f8" stroke="#0088cc" stroke-width="2"/>'
            )

            # Add node text label
            text_x = x + width / 2
            text_y = y + height / 2 + 5
            svg_elements.append(
                f'  <text x="{text_x}" y="{text_y}" text-anchor="middle" '
                f'font-family="Arial,sans-serif" font-size="12" fill="#333">'
                f"{label}</text>"
            )
        except Exception as e:
            # Skip malformed nodes; never crash
            logger.debug(f"Skipped malformed node: {e}")
            continue

    # Add edges (lines between nodes)
    node_centers = {}
    for node in nodes:
        try:
            if not isinstance(node, dict):
                continue
            node_id = node.get("id")
            if node_id:
                x = node.get("x", 100)
                y = node.get("y", 100)
                width = node.get("width", node_width)
                height = node.get("height", node_height)
                node_centers[node_id] = (x + width / 2, y + height / 2)
        except Exception:
            pass

    for edge in edges:
        try:
            if not isinstance(edge, dict):
                continue

            source_id = edge.get("source")
            target_id = edge.get("target")

            if source_id in node_centers and target_id in node_centers:
                x1, y1 = node_centers[source_id]
                x2, y2 = node_centers[target_id]

                # Add edge line
                svg_elements.append(
                    f'  <line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
                    f'stroke="#666" stroke-width="2"/>'
                )
        except Exception as e:
            # Skip malformed edges
            logger.debug(f"Skipped malformed edge: {e}")
            continue

    # Wrap in SVG container
    svg_content = (
        f'<svg width="{svg_width}" height="{svg_height}" '
        f'viewBox="0 0 {svg_width} {svg_height}" '
        f'xmlns="http://www.w3.org/2000/svg">\n'
        f'  <rect width="{svg_width}" height="{svg_height}" fill="#fff"/>\n'
    )
    svg_content += "\n".join(svg_elements)
    svg_content += "\n</svg>"

    return svg_content


def _svg_empty():
    """Return an empty SVG template."""
    return (
        '<svg width="1200" height="800" viewBox="0 0 1200 800" '
        'xmlns="http://www.w3.org/2000/svg">'
        '<rect width="1200" height="800" fill="#fff"/>'
        '<text x="600" y="400" text-anchor="middle" font-family="Arial" '
        'font-size="14" fill="#999">Empty diagram</text></svg>'
    )


async def _handle_diagram_json(diagram_id: int, encoding: str = "raw"):
    """Export diagram as JSON (latest version)."""
    db = current_app.db
    tenant_id = _get_tenant_id()

    if not tenant_id:
        return ApiResponse.error("Tenant not found", 403)

    claims = getattr(g, "claims", {}) or {}
    identity_id = claims.get("identity_id")

    def get_version_json():
        diagram_row = db(db.dg_diagrams.id == diagram_id).select().first()
        if not diagram_row:
            return None, "not_found"

        if not _can_read_diagram(db, diagram_row, tenant_id, identity_id):
            return None, "not_found"

        version_row = (
            db(db.dg_diagram_versions.diagram_id == diagram_id)
            .select(orderby=~db.dg_diagram_versions.version_number)
            .first()
        )
        if not version_row:
            return None, "no_version"

        return version_row.content_json, "ok"

    content, status = await run_in_threadpool(get_version_json)

    if status == "not_found":
        return ApiResponse.error("Diagram not found", 404)
    if status == "no_version":
        return ApiResponse.error("No diagram version found", 404)

    json_bytes = json.dumps(content, indent=2).encode("utf-8")
    etag = hashlib.sha256(json_bytes).hexdigest()
    return await build_export_response(
        json_bytes,
        "json",
        etag,
        False,
        encoding,
        "diagram",
        diagram_id,
    )


async def _handle_diagram_image_export(diagram_id: int, fmt_lower: str):
    """Shared handler for SVG, PNG, and JPG diagram exports."""
    opts, err = parse_export_options(fmt_lower)
    if err is not None:
        return err

    if fmt_lower in _RASTER_FORMATS:
        distinct_id = f"diagram-{diagram_id}"
        raster_disabled = flag_enabled(
            "elder.disable-diagram-raster-export", distinct_id, default=False
        )
        if raster_disabled:
            return ApiResponse.error(f"Raster export ({fmt_lower}) is disabled", 501)

    db = current_app.db
    tenant_id = _get_tenant_id()

    if not tenant_id:
        return ApiResponse.error("Tenant not found", 403)

    claims = getattr(g, "claims", {}) or {}
    identity_id = claims.get("identity_id")

    def fetch_and_render():
        diagram_row = db(db.dg_diagrams.id == diagram_id).select().first()
        if not diagram_row:
            return None, "not_found"

        # Enforce tenant isolation and read permission BEFORE accessing S3 cache.
        if not _can_read_diagram(db, diagram_row, tenant_id, identity_id):
            return None, "not_found"

        version_row = (
            db(db.dg_diagram_versions.diagram_id == diagram_id)
            .select(orderby=~db.dg_diagram_versions.version_number)
            .first()
        )
        content = version_row.content_json or {} if version_row else {}

        shapes = (
            [s.as_dict() for s in db(db.dg_shapes.diagram_id == diagram_id).select()]
            if hasattr(db, "dg_shapes")
            else []
        )
        connectors = (
            [
                c.as_dict()
                for c in db(db.dg_connectors.diagram_id == diagram_id).select()
            ]
            if hasattr(db, "dg_connectors")
            else []
        )

        source_payload = {
            "content_json": content,
            "shapes": shapes,
            "connectors": connectors,
        }
        result = get_or_render(
            tenant_id=tenant_id,
            kind="diagram",
            resource_id=diagram_id,
            source_payload=source_payload,
            fmt=fmt_lower,
            render_svg_fn=lambda: render_diagram_svg(
                content,
                transparent=opts["transparent"],
                bg=opts["bg"],
                shapes=shapes or None,
                connectors=connectors or None,
            ),
            transparent=opts["transparent"],
            bg=opts["bg"],
        )
        return result, "ok"

    result, status = await run_in_threadpool(fetch_and_render)

    if status == "not_found":
        return ApiResponse.error("Diagram not found", 404)

    payload_bytes, etag, cached = result
    return await build_export_response(
        payload_bytes,
        fmt_lower,
        etag,
        cached,
        opts["encoding"],
        "diagram",
        diagram_id,
    )


@export_bp.route("/<int:diagram_id>/export/json", methods=["GET"])
@login_required
@require_scope("diagrams:read")
async def export_json(diagram_id: int):
    """Export diagram as JSON (latest version).

    Returns the latest diagram version's content_json as a downloadable
    application/json file, or base64 JSON envelope when encoding=base64.

    Requires: diagrams:read scope + read access to diagram

    Returns:
        200: JSON file attachment or base64 envelope
        304: Not Modified when If-None-Match matches ETag
        404: Diagram not found or not accessible
    """
    opts, err = parse_export_options("json")
    if err is not None:
        return err
    return await _handle_diagram_json(diagram_id, encoding=opts["encoding"])


@export_bp.route("/<int:diagram_id>/export/svg", methods=["GET"])
@login_required
@require_scope("diagrams:read")
async def export_svg(diagram_id: int):
    """Export diagram as SVG (latest version).

    Requires: diagrams:read scope + read access to diagram

    Returns:
        200: SVG image attachment or base64 envelope
        304: Not Modified when If-None-Match matches ETag
        404: Diagram not found or not accessible
    """
    return await _handle_diagram_image_export(diagram_id, "svg")


@export_bp.route("/<int:diagram_id>/export/<fmt>", methods=["GET"])
@login_required
@require_scope("diagrams:read")
async def export_raster(diagram_id: int, fmt: str):
    """Export diagram in requested format (svg, png, jpg, json).

    PNG and JPG exports are enabled by default and gated by the opt-out
    kill-switch ``elder.disable-diagram-raster-export``.

    Requires: diagrams:read scope + read access to diagram

    Returns:
        200: Image/JSON attachment or base64 envelope
        304: Not Modified when If-None-Match matches ETag
        400: Invalid format or query parameter
        404: Diagram not found or not accessible
        501: Raster export disabled by kill-switch
    """
    fmt_lower = fmt.lower()

    if fmt_lower not in _VALID_EXPORT_FORMATS:
        return ApiResponse.error(
            f"Unknown export format: {fmt_lower}. Valid: {', '.join(_VALID_EXPORT_FORMATS)}",
            400,
        )

    if fmt_lower == "json":
        opts, err = parse_export_options("json")
        if err is not None:
            return err
        return await _handle_diagram_json(diagram_id, encoding=opts["encoding"])

    return await _handle_diagram_image_export(diagram_id, fmt_lower)
