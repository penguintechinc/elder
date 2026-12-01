"""SVG rendering, rasterization, and content-addressed S3 cache for diagrams and flows."""

from apps.api.services.render_cache.rasterizer import rasterize_svg
from apps.api.services.render_cache.s3_cache import (
    build_render_cache_key,
    compute_source_sha256,
    get_or_render,
)
from apps.api.services.render_cache.svg_renderer import (
    render_diagram_svg,
    render_flow_svg,
)

__all__ = [
    "build_render_cache_key",
    "compute_source_sha256",
    "get_or_render",
    "rasterize_svg",
    "render_diagram_svg",
    "render_flow_svg",
]
