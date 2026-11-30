"""SVG-to-raster image conversion using pure-wheel ``resvg-py`` and ``Pillow``."""

from __future__ import annotations

import io

from apps.api.modules.diagrams.preview import _safe_color

SUPPORTED_FORMATS = frozenset({"svg", "png", "jpg", "jpeg"})


def _resolve_solid_bg(bg: str) -> str:
    """Validate a background color string and fall back to ``#ffffff``."""
    cleaned = _safe_color(bg)
    if not cleaned or cleaned == "transparent":
        return "#ffffff"
    return cleaned


def rasterize_svg(
    svg_str: str,
    fmt: str,
    transparent: bool = True,
    bg: str = "#ffffff",
) -> bytes:
    """Convert an SVG string into ``svg``, ``png``, or ``jpg`` bytes.

    Args:
        svg_str: Valid SVG markup string.
        fmt: Target format (``"svg"``, ``"png"``, ``"jpg"``, or ``"jpeg"``).
        transparent: For PNG, preserve alpha transparency when ``True``; ignored
            for JPEG (always composited onto solid ``bg``).
        bg: Background CSS hex/rgb color for opaque PNG and JPEG exports.

    Returns:
        Encoded image bytes.

    Raises:
        ValueError: If ``fmt`` is unsupported or ``svg_str`` is empty.
    """
    if not svg_str or not svg_str.strip():
        raise ValueError("Cannot rasterize empty SVG string")

    fmt_lower = (fmt or "").strip().lower()
    if fmt_lower not in SUPPORTED_FORMATS:
        raise ValueError(
            f"Unsupported raster format: {fmt!r}. Expected one of: svg, png, jpg"
        )

    if fmt_lower == "svg":
        return svg_str.encode("utf-8")

    import resvg_py

    solid_bg = _resolve_solid_bg(bg)

    if fmt_lower == "png":
        return resvg_py.svg_to_bytes(
            svg_string=svg_str,
            background=None if transparent else solid_bg,
        )

    # JPEG has no alpha channel — render transparent PNG and composite onto solid bg.
    from PIL import Image, ImageColor

    png_bytes = resvg_py.svg_to_bytes(svg_string=svg_str, background=None)
    rgb_bg = ImageColor.getrgb(solid_bg)[:3]

    with Image.open(io.BytesIO(png_bytes)) as img:
        rgba = img.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, rgb_bg)
        canvas.paste(rgba, mask=rgba.split()[3])
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=92, optimize=True)
        return out.getvalue()
