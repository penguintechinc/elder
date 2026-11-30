"""XSS-safe SVG renderer for diagrams and CI/CD flow pipelines.

Reuses geometry normalization and color/float/shape sanitization helpers from
``apps.api.modules.diagrams.preview`` so diagram previews and exported SVGs stay
aligned without duplicating validation logic.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Mapping
from typing import Any

from apps.api.modules.diagrams.preview import (
    _DEFAULT_DIMENSIONS,
    _normalize_label,
    _normalize_shape_type,
    _safe_color,
    _safe_float,
    _safe_positive_float,
    extract_preview_from_content,
    extract_preview_from_shapes,
)

MIN_SVG_WIDTH = 400.0
MIN_SVG_HEIGHT = 240.0
DIAGRAM_PADDING = 40.0
FLOW_PADDING = 36.0

_DEFAULT_NODE_FILL = "#f0f9ff"
_DEFAULT_NODE_STROKE = "#0284c7"
_DEFAULT_EDGE_STROKE = "#64748b"
_DEFAULT_TEXT_FILL = "#0f172a"
_FONT_FAMILY = "Inter, Arial, sans-serif"


def _attr(obj: Any, key: str, default: Any = None) -> Any:
    """Read an attribute or mapping key from a dict, PyDAL Row, or object."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _safe_bg(bg: Any) -> str:
    """Return a validated background color string, defaulting to ``#ffffff``."""
    cleaned = _safe_color(bg)
    if not cleaned or cleaned == "transparent":
        return "#ffffff"
    return cleaned


def _wrap_svg(
    *,
    min_x: float,
    min_y: float,
    width: float,
    height: float,
    body: list[str],
    transparent: bool,
    bg: str,
    include_arrow_marker: bool = True,
) -> str:
    """Wrap SVG elements in a root ``<svg>`` element with optional background."""
    vb_w = max(MIN_SVG_WIDTH, width)
    vb_h = max(MIN_SVG_HEIGHT, height)
    if width < MIN_SVG_WIDTH:
        min_x -= (MIN_SVG_WIDTH - width) / 2.0
    if height < MIN_SVG_HEIGHT:
        min_y -= (MIN_SVG_HEIGHT - height) / 2.0

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{vb_w:.0f}" height="{vb_h:.0f}" '
        f'viewBox="{min_x:.1f} {min_y:.1f} {vb_w:.1f} {vb_h:.1f}">'
    ]

    if include_arrow_marker:
        parts.append(
            "  <defs>"
            '<marker id="elder-arrow" viewBox="0 0 10 10" refX="9" refY="5" '
            'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/>'
            "</marker>"
            "</defs>"
        )

    if not transparent:
        safe_bg = html.escape(_safe_bg(bg), quote=True)
        parts.append(
            f'  <rect x="{min_x:.1f}" y="{min_y:.1f}" '
            f'width="{vb_w:.1f}" height="{vb_h:.1f}" fill="{safe_bg}"/>'
        )

    parts.extend(body)
    parts.append("</svg>")
    return "\n".join(parts)


def _normalize_content_nodes(content_json: dict[str, Any]) -> dict[str, Any]:
    """Ensure legacy top-level ``x``/``y`` nodes also carry ``position``."""
    raw_nodes = content_json.get("nodes")
    if not isinstance(raw_nodes, list):
        return content_json

    normalized_nodes: list[Any] = []
    for node in raw_nodes:
        if (
            isinstance(node, dict)
            and "position" not in node
            and ("x" in node or "y" in node)
        ):
            copy = dict(node)
            copy["position"] = {"x": node.get("x"), "y": node.get("y")}
            normalized_nodes.append(copy)
        else:
            normalized_nodes.append(node)

    updated = dict(content_json)
    updated["nodes"] = normalized_nodes
    return updated


def _normalize_dict_shapes(
    shapes: Iterable[Any],
    connectors: Iterable[Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize pre-extracted shape/connector dicts using preview helpers."""
    norm_shapes: list[dict[str, Any]] = []
    shape_ids: set[str] = set()

    for idx, item in enumerate(shapes):
        if not isinstance(item, Mapping):
            continue
        shape_id = str(item.get("id") if item.get("id") is not None else idx)
        if not shape_id or shape_id in shape_ids:
            continue
        shape_type = _normalize_shape_type(item.get("shape_type") or "rectangle")
        default_w, default_h = _DEFAULT_DIMENSIONS.get(shape_type, (140.0, 60.0))
        norm_shapes.append(
            {
                "id": shape_id,
                "x": _safe_float(item.get("x"), float(idx * 180)),
                "y": _safe_float(item.get("y"), 0.0),
                "width": _safe_positive_float(item.get("width"), default_w),
                "height": _safe_positive_float(item.get("height"), default_h),
                "shape_type": shape_type,
                "label": _normalize_label(item.get("label") or ""),
                "color": _safe_color(item.get("color")),
            }
        )
        shape_ids.add(shape_id)

    norm_connectors: list[dict[str, Any]] = []
    for idx, conn in enumerate(connectors or []):
        if not isinstance(conn, Mapping):
            continue
        source = str(conn.get("source") or "")
        target = str(conn.get("target") or "")
        if source not in shape_ids or target not in shape_ids:
            continue
        raw_type = str(conn.get("connector_type") or "arrow").strip().lower()
        norm_connectors.append(
            {
                "id": str(conn.get("id") or f"c-{idx}"),
                "source": source,
                "target": target,
                "connector_type": "line" if raw_type == "line" else "arrow",
                "color": _safe_color(conn.get("color")),
            }
        )

    return {"shapes": norm_shapes, "connectors": norm_connectors}


def _extract_diagram_geometry(
    content_json: Any,
    shapes: list[Any] | None,
    connectors: list[Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize diagram geometry from either React Flow JSON or relational rows."""
    if shapes is not None:
        shape_list = list(shapes)
        if not shape_list:
            return {"shapes": [], "connectors": []}
        if isinstance(shape_list[0], Mapping) and "x_position" not in shape_list[0]:
            return _normalize_dict_shapes(shape_list, connectors)
        return extract_preview_from_shapes(shape_list, connectors)

    if isinstance(content_json, dict):
        if "nodes" in content_json:
            return extract_preview_from_content(_normalize_content_nodes(content_json))
        if "shapes" in content_json:
            raw_shapes = content_json.get("shapes") or []
            raw_connectors = content_json.get("connectors") or []
            return _normalize_dict_shapes(raw_shapes, raw_connectors)

    return {"shapes": [], "connectors": []}


def _render_shape_svg(shape: dict[str, Any]) -> list[str]:
    """Render a single normalized diagram shape and its label as SVG elements."""
    x = float(shape["x"])
    y = float(shape["y"])
    w = float(shape["width"])
    h = float(shape["height"])
    cx = x + w / 2.0
    cy = y + h / 2.0
    shape_type = shape.get("shape_type", "rounded")
    fill = html.escape(shape.get("color") or _DEFAULT_NODE_FILL, quote=True)
    stroke = _DEFAULT_NODE_STROKE
    label = html.escape(shape.get("label") or "", quote=True)

    elements: list[str] = []
    if shape_type == "rectangle":
        elements.append(
            f'  <rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
            f'rx="2" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
    elif shape_type == "circle":
        r = min(w, h) / 2.0
        elements.append(
            f'  <circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
    elif shape_type == "ellipse":
        elements.append(
            f'  <ellipse cx="{cx:.1f}" cy="{cy:.1f}" '
            f'rx="{w / 2.0:.1f}" ry="{h / 2.0:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
    elif shape_type == "diamond":
        points = (
            f"{cx:.1f},{y:.1f} {x + w:.1f},{cy:.1f} "
            f"{cx:.1f},{y + h:.1f} {x:.1f},{cy:.1f}"
        )
        elements.append(
            f'  <polygon points="{points}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
    elif shape_type != "text":
        elements.append(
            f'  <rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
            f'rx="10" ry="10" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )

    if label:
        elements.append(
            f'  <text x="{cx:.1f}" y="{cy:.1f}" dy="0.35em" text-anchor="middle" '
            f'font-family="{_FONT_FAMILY}" font-size="13" font-weight="500" '
            f'fill="{_DEFAULT_TEXT_FILL}">{label}</text>'
        )
    return elements


def render_diagram_svg(
    content_json: Any,
    transparent: bool = True,
    bg: str = "#ffffff",
    shapes: list[Any] | None = None,
    connectors: list[Any] | None = None,
) -> str:
    """Render a diagram (React Flow ``content_json`` or relational shapes) to SVG.

    Args:
        content_json: React Flow ``{nodes, edges}`` dict (or ``None`` if using
            relational ``shapes``/``connectors``).
        transparent: When ``True``, omit the opaque background ``<rect>``.
        bg: Background hex/rgb color used when ``transparent=False``.
        shapes: Optional pre-fetched shape rows or normalized shape dicts.
        connectors: Optional pre-fetched connector rows or dicts.

    Returns:
        XSS-safe SVG markup string with tight bounding-box ``viewBox``.
    """
    geometry = _extract_diagram_geometry(content_json, shapes, connectors)
    norm_shapes = geometry["shapes"]
    norm_connectors = geometry["connectors"]

    if not norm_shapes:
        empty_label = (
            f'  <text x="{MIN_SVG_WIDTH / 2:.1f}" y="{MIN_SVG_HEIGHT / 2:.1f}" '
            f'dy="0.35em" text-anchor="middle" font-family="{_FONT_FAMILY}" '
            f'font-size="14" fill="#94a3b8">Empty diagram</text>'
        )
        return _wrap_svg(
            min_x=0.0,
            min_y=0.0,
            width=MIN_SVG_WIDTH,
            height=MIN_SVG_HEIGHT,
            body=[empty_label],
            transparent=transparent,
            bg=bg,
            include_arrow_marker=False,
        )

    centers: dict[str, tuple[float, float]] = {}
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")

    for shape in norm_shapes:
        x = float(shape["x"])
        y = float(shape["y"])
        w = float(shape["width"])
        h = float(shape["height"])
        centers[shape["id"]] = (x + w / 2.0, y + h / 2.0)
        min_x = min(min_x, x)
        min_y = min(min_y, y)
        max_x = max(max_x, x + w)
        max_y = max(max_y, y + h)

    body: list[str] = []

    # Draw connectors behind shapes so labels stay legible.
    for conn in norm_connectors:
        src = centers.get(conn["source"])
        dst = centers.get(conn["target"])
        if not src or not dst:
            continue
        stroke = html.escape(conn.get("color") or _DEFAULT_EDGE_STROKE, quote=True)
        marker = (
            ' marker-end="url(#elder-arrow)"'
            if conn.get("connector_type", "arrow") == "arrow"
            else ""
        )
        body.append(
            f'  <line x1="{src[0]:.1f}" y1="{src[1]:.1f}" '
            f'x2="{dst[0]:.1f}" y2="{dst[1]:.1f}" '
            f'stroke="{stroke}" stroke-width="2"{marker}/>'
        )

    for shape in norm_shapes:
        body.extend(_render_shape_svg(shape))

    padded_min_x = min_x - DIAGRAM_PADDING
    padded_min_y = min_y - DIAGRAM_PADDING
    padded_w = (max_x - min_x) + 2.0 * DIAGRAM_PADDING
    padded_h = (max_y - min_y) + 2.0 * DIAGRAM_PADDING

    return _wrap_svg(
        min_x=padded_min_x,
        min_y=padded_min_y,
        width=padded_w,
        height=padded_h,
        body=body,
        transparent=transparent,
        bg=bg,
        include_arrow_marker=bool(norm_connectors),
    )


def _collect_stage_children(
    stage: Any,
    children: Any,
) -> list[dict[str, str]]:
    """Normalize child items (tests, calls, approvers, reviews) for one stage."""
    if not children:
        return []

    raw_items: list[Any] = []
    stage_pk = _attr(stage, "id")
    stage_uid = _attr(stage, "stage_id")

    if isinstance(children, Mapping):
        for key in (
            stage_pk,
            stage_uid,
            str(stage_pk) if stage_pk is not None else None,
        ):
            if key is not None and key in children:
                bucket = children[key]
                if isinstance(bucket, Mapping):
                    for kind, entries in bucket.items():
                        for entry in entries or []:
                            raw_items.append((kind, entry))
                elif isinstance(bucket, Iterable) and not isinstance(
                    bucket, (str, bytes)
                ):
                    raw_items.extend(bucket)
                break
    elif isinstance(children, Iterable) and not isinstance(children, (str, bytes)):
        for item in children:
            item_stage_id = _attr(item, "stage_id")
            if item_stage_id in (stage_pk, stage_uid):
                raw_items.append(item)

    normalized: list[dict[str, str]] = []
    for item in raw_items:
        kind_hint = ""
        entry = item
        if isinstance(item, tuple) and len(item) == 2:
            kind_hint, entry = item

        name = (
            _attr(entry, "name")
            or _attr(entry, "review_type")
            or _attr(entry, "role")
            or _attr(entry, "call_type")
            or _attr(entry, "test_type")
            or "step"
        )
        kind = (
            kind_hint
            or _attr(entry, "kind")
            or _attr(entry, "test_type")
            or _attr(entry, "call_type")
            or _attr(entry, "review_type")
            or ("approver" if _attr(entry, "role") is not None else "step")
        )
        normalized.append(
            {
                "kind": _normalize_label(kind)[:14],
                "label": _normalize_label(name),
            }
        )
    return normalized


def render_flow_svg(
    pipeline: Any,
    stages: Iterable[Any],
    children: Any = None,
    transparent: bool = True,
    bg: str = "#ffffff",
) -> str:
    """Render a CI/CD flow pipeline DAG (stages left-to-right + stacked children).

    Args:
        pipeline: Pipeline dict or PyDAL ``Row`` with ``name``, ``default_branch``,
            ``status``, etc.
        stages: Iterable of stage dicts or PyDAL ``Row`` objects.
        children: Optional mapping of ``stage_id -> list|dict`` or flat list of
            stage child rows/dicts.
        transparent: When ``True``, omit the opaque background ``<rect>``.
        bg: Background hex/rgb color used when ``transparent=False``.

    Returns:
        XSS-safe SVG markup string with tight bounding-box ``viewBox``.
    """
    stage_list = sorted(
        list(stages or []),
        key=lambda s: _safe_float(_attr(s, "stage_order"), 0.0),
    )

    pipeline_name = _normalize_label(_attr(pipeline, "name") or "Pipeline")
    default_branch = _normalize_label(_attr(pipeline, "default_branch") or "")
    pipeline_status = _normalize_label(_attr(pipeline, "status") or "")

    if not stage_list:
        body = [
            f'  <text x="{MIN_SVG_WIDTH / 2:.1f}" y="{MIN_SVG_HEIGHT / 2 - 12:.1f}" '
            f'dy="0.35em" text-anchor="middle" font-family="{_FONT_FAMILY}" '
            f'font-size="15" font-weight="600" fill="{_DEFAULT_TEXT_FILL}">'
            f"{html.escape(pipeline_name, quote=True)}</text>",
            f'  <text x="{MIN_SVG_WIDTH / 2:.1f}" y="{MIN_SVG_HEIGHT / 2 + 16:.1f}" '
            f'dy="0.35em" text-anchor="middle" font-family="{_FONT_FAMILY}" '
            f'font-size="12" fill="#94a3b8">No stages configured</text>',
        ]
        return _wrap_svg(
            min_x=0.0,
            min_y=0.0,
            width=MIN_SVG_WIDTH,
            height=MIN_SVG_HEIGHT,
            body=body,
            transparent=transparent,
            bg=bg,
            include_arrow_marker=False,
        )

    card_w = 220.0
    card_gap = 56.0
    header_h = 52.0
    stage_base_h = 74.0
    child_row_h = 28.0
    child_gap = 6.0

    start_x = FLOW_PADDING
    stage_y = FLOW_PADDING + header_h

    body: list[str] = []

    # Pipeline header
    subtitle_parts = [p for p in (default_branch, pipeline_status) if p]
    subtitle = " · ".join(subtitle_parts)
    body.append(
        f'  <text x="{start_x:.1f}" y="{FLOW_PADDING + 16:.1f}" '
        f'font-family="{_FONT_FAMILY}" font-size="16" font-weight="700" '
        f'fill="{_DEFAULT_TEXT_FILL}">{html.escape(pipeline_name, quote=True)}</text>'
    )
    if subtitle:
        body.append(
            f'  <text x="{start_x:.1f}" y="{FLOW_PADDING + 34:.1f}" '
            f'font-family="{_FONT_FAMILY}" font-size="12" fill="#64748b">'
            f"{html.escape(subtitle, quote=True)}</text>"
        )

    stage_boxes: list[tuple[float, float, float, float]] = []
    max_bottom = stage_y + stage_base_h

    for idx, stage in enumerate(stage_list):
        sx = start_x + idx * (card_w + card_gap)
        stage_children = _collect_stage_children(stage, children)
        children_block_h = (
            len(stage_children) * (child_row_h + child_gap) + 8.0
            if stage_children
            else 0.0
        )
        card_h = stage_base_h + children_block_h
        stage_boxes.append((sx, stage_y, card_w, card_h))
        max_bottom = max(max_bottom, stage_y + card_h)

    # Edges connecting adjacent stages left-to-right
    for idx in range(len(stage_boxes) - 1):
        x1, y1, w1, _ = stage_boxes[idx]
        x2, y2, _, _ = stage_boxes[idx + 1]
        cy = y1 + stage_base_h / 2.0
        body.append(
            f'  <line x1="{x1 + w1:.1f}" y1="{cy:.1f}" '
            f'x2="{x2 - 2:.1f}" y2="{cy:.1f}" '
            f'stroke="{_DEFAULT_EDGE_STROKE}" stroke-width="2" '
            f'marker-end="url(#elder-arrow)"/>'
        )

    # Stage cards + stacked child items
    for idx, stage in enumerate(stage_list):
        sx, sy, sw, sh = stage_boxes[idx]
        is_prod = bool(_attr(stage, "is_production", False))
        auto_promote = bool(_attr(stage, "auto_promote", False))
        display_name = _normalize_label(
            _attr(stage, "display_name")
            or _attr(stage, "branch_name")
            or f"Stage {idx + 1}"
        )
        branch_name = _normalize_label(_attr(stage, "branch_name") or "")

        card_fill = "#fff7ed" if is_prod else "#f8fafc"
        card_stroke = "#ea580c" if is_prod else "#0284c7"

        body.append(
            f'  <rect x="{sx:.1f}" y="{sy:.1f}" width="{sw:.1f}" height="{sh:.1f}" '
            f'rx="10" ry="10" fill="{card_fill}" stroke="{card_stroke}" stroke-width="2"/>'
        )
        body.append(
            f'  <text x="{sx + 14:.1f}" y="{sy + 26:.1f}" '
            f'font-family="{_FONT_FAMILY}" font-size="14" font-weight="600" '
            f'fill="{_DEFAULT_TEXT_FILL}">{html.escape(display_name, quote=True)}</text>'
        )

        meta_parts: list[str] = []
        if branch_name and branch_name != display_name:
            meta_parts.append(branch_name)
        meta_parts.append("auto" if auto_promote else "manual")
        if is_prod:
            meta_parts.append("prod")
        meta_text = " · ".join(meta_parts)
        body.append(
            f'  <text x="{sx + 14:.1f}" y="{sy + 46:.1f}" '
            f'font-family="{_FONT_FAMILY}" font-size="11" fill="#64748b">'
            f"{html.escape(meta_text, quote=True)}</text>"
        )

        stage_children = _collect_stage_children(stage, children)
        for c_idx, child in enumerate(stage_children):
            cy = sy + stage_base_h + c_idx * (child_row_h + child_gap)
            cw = sw - 24.0
            cx = sx + 12.0
            body.append(
                f'  <rect x="{cx:.1f}" y="{cy:.1f}" width="{cw:.1f}" '
                f'height="{child_row_h:.1f}" rx="6" ry="6" '
                f'fill="#ffffff" stroke="#cbd5e1" stroke-width="1"/>'
            )
            badge = f"[{child['kind']}] " if child["kind"] else ""
            child_text = f"{badge}{child['label']}"
            body.append(
                f'  <text x="{cx + 10:.1f}" y="{cy + child_row_h / 2.0:.1f}" '
                f'dy="0.35em" font-family="{_FONT_FAMILY}" font-size="11" '
                f'fill="#334155">{html.escape(child_text, quote=True)}</text>'
            )

    total_w = (
        len(stage_boxes) * card_w
        + max(0, len(stage_boxes) - 1) * card_gap
        + 2.0 * FLOW_PADDING
    )
    total_h = (max_bottom - FLOW_PADDING) + 2.0 * FLOW_PADDING

    return _wrap_svg(
        min_x=0.0,
        min_y=0.0,
        width=total_w,
        height=total_h,
        body=body,
        transparent=transparent,
        bg=bg,
        include_arrow_marker=len(stage_boxes) > 1,
    )
