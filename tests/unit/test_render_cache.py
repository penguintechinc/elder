"""Unit tests for apps.api.services.render_cache."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from apps.api.services.render_cache import (
    build_render_cache_key,
    compute_source_sha256,
    get_or_render,
    rasterize_svg,
    render_diagram_svg,
    render_flow_svg,
)


def test_render_diagram_svg_empty_and_transparent_toggle():
    svg_trans = render_diagram_svg(None, transparent=True)
    assert 'viewBox="0.0 0.0 400.0 240.0"' in svg_trans
    assert "Empty diagram" in svg_trans
    assert "<rect " not in svg_trans

    svg_opaque = render_diagram_svg({}, transparent=False, bg="#abcdef")
    assert 'fill="#abcdef"' in svg_opaque
    assert '<rect x="0.0" y="0.0" width="400.0" height="240.0"' in svg_opaque


def test_render_diagram_svg_primitives_connectors_and_xss():
    content = {
        "nodes": [
            {
                "id": "n1",
                "type": "shape",
                "position": {"x": 0, "y": 0},
                "width": 120,
                "height": 60,
                "data": {
                    "shape": "rectangle",
                    "label": "<script>alert(1)</script>",
                    "color": "#dbeafe",
                },
            },
            {
                "id": "n2",
                "type": "shape",
                "position": {"x": 200, "y": 0},
                "width": 80,
                "height": 80,
                "data": {
                    "shape": "circle",
                    "label": "Circle",
                    "color": "javascript:alert(1)",
                },
            },
            {
                "id": "n3",
                "type": "shape",
                "position": {"x": 400, "y": 100},
                "width": 140,
                "height": 70,
                "data": {"shape": "ellipse", "label": "Ellipse"},
            },
            {
                "id": "n4",
                "type": "shape",
                "position": {"x": 200, "y": 180},
                "width": 110,
                "height": 110,
                "data": {"shape": "diamond", "label": "Check"},
            },
            {
                "id": "n5",
                "type": "text",
                "position": {"x": 0, "y": 180},
                "data": {"label": 'Note "A" & B'},
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n1",
                "target": "n2",
                "markerEnd": {"type": "arrowclosed"},
            },
            {"id": "e2", "source": "n2", "target": "n3"},
        ],
    }

    svg = render_diagram_svg(content, transparent=True)
    assert "<script>" not in svg
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg
    assert "javascript:" not in svg
    assert "Note &quot;A&quot; &amp; B" in svg
    assert "<circle " in svg
    assert "<ellipse " in svg
    assert "<polygon " in svg
    assert 'marker-end="url(#elder-arrow)"' in svg
    # Tight bounding box with 40px padding: x in [-40, 580] -> width 620
    assert 'width="620"' in svg


def test_render_diagram_svg_relational_shapes():
    shape_rows = [
        SimpleNamespace(
            id=1,
            shape_type="rounded",
            x_position=10,
            y_position=20,
            width=150,
            height=60,
            style_json={"label": "API", "fill": "#ecfeff"},
        ),
        SimpleNamespace(
            id=2,
            shape_type="diamond",
            x_position=260,
            y_position=20,
            width=100,
            height=100,
            style_json={"label": "DB"},
        ),
    ]
    conn_rows = [
        SimpleNamespace(
            id=10,
            start_shape_id=1,
            end_shape_id=2,
            connector_type="arrow",
            style_json={"stroke": "#0f172a"},
        )
    ]

    svg = render_diagram_svg(
        None, shapes=shape_rows, connectors=conn_rows, transparent=False, bg="#f8fafc"
    )
    assert "API" in svg
    assert "DB" in svg
    assert 'fill="#ecfeff"' in svg
    assert 'stroke="#0f172a"' in svg
    assert 'fill="#f8fafc"' in svg


def test_render_flow_svg_stages_children_and_row_compat():
    pipeline = SimpleNamespace(
        name="Deploy <Prod>", default_branch="main", status="active"
    )
    stages = [
        {
            "id": 2,
            "stage_order": 2,
            "branch_name": "main",
            "display_name": "Production",
            "is_production": True,
            "auto_promote": False,
        },
        {
            "id": 1,
            "stage_order": 1,
            "branch_name": "release/v1",
            "display_name": "Staging",
            "is_production": False,
            "auto_promote": True,
        },
    ]
    children = {
        1: [
            {"name": "unit-tests", "test_type": "pytest"},
            SimpleNamespace(name="smoke-check", call_type="webhook"),
        ],
        2: [
            {"role": "admin", "kind": "approver"},
        ],
    }

    svg = render_flow_svg(pipeline, stages, children=children, transparent=True)
    assert "Deploy &lt;Prod&gt;" in svg
    assert "<Prod>" not in svg
    # Staging (order 1) appears before Production (order 2)
    assert svg.index("Staging") < svg.index("Production")
    assert "[pytest] unit-tests" in svg
    assert "[webhook] smoke-check" in svg
    assert "[approver] admin" in svg
    assert 'marker-end="url(#elder-arrow)"' in svg


def test_render_flow_svg_empty_stages():
    svg = render_flow_svg({"name": "Empty Flow"}, [], transparent=False, bg="#ffffff")
    assert 'viewBox="0.0 0.0 400.0 240.0"' in svg
    assert "Empty Flow" in svg
    assert "No stages configured" in svg


def test_rasterize_svg_svg_png_and_jpg():
    svg = render_diagram_svg(
        {
            "nodes": [
                {
                    "id": "a",
                    "type": "shape",
                    "position": {"x": 80, "y": 60},
                    "width": 120,
                    "height": 60,
                    "data": {"shape": "rectangle", "label": "Box", "color": "#2563eb"},
                }
            ],
            "edges": [],
        },
        transparent=True,
    )

    svg_bytes = rasterize_svg(svg, "svg")
    assert svg_bytes == svg.encode("utf-8")

    png_trans = rasterize_svg(svg, "png", transparent=True)
    assert png_trans.startswith(b"\x89PNG")
    with Image.open(io.BytesIO(png_trans)) as img:
        assert img.mode == "RGBA"
        # Top-left corner outside the centered box should be transparent
        assert img.getpixel((0, 0))[3] == 0

    png_opaque = rasterize_svg(svg, "png", transparent=False, bg="#112233")
    with Image.open(io.BytesIO(png_opaque)) as img:
        assert img.getpixel((0, 0))[:3] == (17, 34, 51)

    jpg_bytes = rasterize_svg(svg, "jpg", transparent=True, bg="#445566")
    assert jpg_bytes.startswith(b"\xff\xd8")
    with Image.open(io.BytesIO(jpg_bytes)) as img:
        assert img.mode == "RGB"
        pixel = img.getpixel((0, 0))
        # JPEG compression is lossy, allow ±2 tolerance
        assert all(abs(a - b) <= 2 for a, b in zip(pixel, (0x44, 0x55, 0x66)))


def test_rasterize_svg_validation():
    with pytest.raises(ValueError, match="empty"):
        rasterize_svg("   ", "png")
    with pytest.raises(ValueError, match="Unsupported"):
        rasterize_svg("<svg/>", "webp")


def test_s3_cache_key_and_hash_determinism():
    h1 = compute_source_sha256({"b": 2, "a": 1})
    h2 = compute_source_sha256({"a": 1, "b": 2})
    assert h1 == h2

    k_trans = build_render_cache_key(
        tenant_id=7,
        kind="diagram",
        resource_id=42,
        source_sha256=h1,
        fmt="png",
        transparent=True,
    )
    assert k_trans == f"render-cache/7/diagram/42/{h1}/png_transparent.png"

    k_jpg = build_render_cache_key(
        tenant_id=7,
        kind="flow",
        resource_id=9,
        source_sha256=h1,
        fmt="jpg",
        transparent=True,
        bg="#AABBCC",
    )
    assert k_jpg == f"render-cache/7/flow/9/{h1}/jpg_aabbcc.jpg"


def test_get_or_render_hit_miss_and_fallback(monkeypatch):
    monkeypatch.delenv("ELDER_S3_BUCKET", raising=False)
    monkeypatch.delenv("RUNS_S3_BUCKET", raising=False)

    # 1. Unconfigured S3 falls back to direct render
    calls = 0

    def _render():
        nonlocal calls
        calls += 1
        return render_diagram_svg(None, transparent=True)

    data, etag, hit = get_or_render(
        1, "diagram", 10, {"v": 1}, "svg", _render, transparent=True
    )
    assert hit is False
    assert calls == 1
    assert b"Empty diagram" in data
    assert etag.startswith('"') and etag.endswith('"')

    # 2. Cache miss -> put_object called
    class _NotFound(Exception):
        response = {
            "Error": {"Code": "NoSuchKey"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }

    s3 = MagicMock()
    s3.get_object.side_effect = _NotFound("missing")

    data_miss, etag_miss, hit_miss = get_or_render(
        1,
        "diagram",
        10,
        {"v": 1},
        "png",
        _render,
        transparent=True,
        s3_client=s3,
        bucket="elder-test",
    )
    assert hit_miss is False
    assert data_miss.startswith(b"\x89PNG")
    assert etag_miss.startswith('"')
    s3.put_object.assert_called_once()

    # 3. Cache hit -> render_svg_fn not called
    s3_hit = MagicMock()
    s3_hit.get_object.return_value = {"Body": io.BytesIO(data_miss)}
    render_never = MagicMock(side_effect=AssertionError("should not render on hit"))

    data_hit, etag_hit, hit_flag = get_or_render(
        1,
        "diagram",
        10,
        {"v": 1},
        "png",
        render_never,
        transparent=True,
        s3_client=s3_hit,
        bucket="elder-test",
    )
    assert hit_flag is True
    assert data_hit == data_miss
    assert etag_hit == etag_miss
    render_never.assert_not_called()

    # 4. S3 failure on get/put still succeeds gracefully
    s3_broken = MagicMock()
    s3_broken.get_object.side_effect = RuntimeError("s3 down")
    s3_broken.put_object.side_effect = RuntimeError("s3 down")

    data_fb, etag_fb, hit_fb = get_or_render(
        1,
        "diagram",
        10,
        {"v": 1},
        "svg",
        _render,
        transparent=True,
        s3_client=s3_broken,
        bucket="elder-test",
    )
    assert hit_fb is False
    assert b"Empty diagram" in data_fb
    assert etag_fb == etag
