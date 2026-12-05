"""Cut a new display-aspect derivative from a recorded parent and crop_region."""

from __future__ import annotations

import math
import os
import re
from contextlib import suppress
from pathlib import Path

from fine_art_archive.display.crops import DISPLAY_ASPECTS

_CROP_REGION_RE = re.compile(r"^(\d+),(\d+),(\d+),(\d+)$")


class ParentDerivativeError(ValueError):
    """Bounded, user-facing failure; callers must not mutate archive inputs."""


def parse_crop_region(value: str) -> tuple[int, int, int, int]:
    """Parse `x,y,w,h` from a sidecar crop_region string."""
    match = _CROP_REGION_RE.match(value.strip())
    if not match:
        raise ParentDerivativeError(
            "crop_region must be four comma-separated non-negative integers: x,y,w,h"
        )
    try:
        x, y, w, h = (int(g) for g in match.groups())
    except ValueError as exc:
        raise ParentDerivativeError("crop_region coordinates are too large") from exc
    if w < 1 or h < 1:
        raise ParentDerivativeError("crop_region width and height must be at least 1")
    return x, y, w, h


def parse_aspect(value: str) -> float:
    """Parse a display aspect name (`16:9`) or a positive width/height ratio."""
    text = value.strip()
    denominator = 1.0
    try:
        if text in DISPLAY_ASPECTS:
            numerator = DISPLAY_ASPECTS[text]
        elif ":" in text:
            left, right = text.split(":", 1)
            numerator, denominator = float(left), float(right)
        else:
            numerator = float(text)
    except ValueError as exc:
        raise ParentDerivativeError("unsupported aspect") from exc
    if not math.isfinite(denominator) or denominator <= 0:
        raise ParentDerivativeError("aspect denominator must be positive and finite")
    ratio = numerator / denominator
    if not math.isfinite(ratio) or ratio <= 0:
        raise ParentDerivativeError("aspect ratio must be positive and finite")
    return ratio


def _region_inside_parent(parent_size: tuple[int, int], region: tuple[int, int, int, int]) -> None:
    pw, ph = parent_size
    x, y, w, h = region
    if x < 0 or y < 0 or x + w > pw or y + h > ph:
        raise ParentDerivativeError(f"crop_region {x},{y},{w},{h} is outside parent {pw}x{ph}")


def _largest_box_size(parent_size: tuple[int, int], aspect: float) -> tuple[int, int]:
    pw, ph = parent_size
    if pw / ph >= aspect:
        h = ph
        w = int(round(h * aspect))
    else:
        w = pw
        h = int(round(w / aspect))
    if w < 1 or h < 1:
        raise ParentDerivativeError("computed derivative box is empty")
    return w, h


def center_box_for_aspect(parent_size: tuple[int, int], aspect: float) -> tuple[int, int, int, int]:
    """Largest aspect-matching box inside the parent, centered on the image."""
    pw, ph = parent_size
    w, h = _largest_box_size(parent_size, aspect)
    return (pw - w) // 2, (ph - h) // 2, w, h


def derivative_box_for_aspect(
    parent_size: tuple[int, int],
    region: tuple[int, int, int, int],
    aspect: float,
) -> tuple[int, int, int, int]:
    """Largest aspect-matching box inside the parent that contains `region`."""
    pw, ph = parent_size
    _region_inside_parent(parent_size, region)
    rx, ry, rw, rh = region
    w, h = _largest_box_size(parent_size, aspect)
    if w < rw or h < rh:
        raise ParentDerivativeError("cannot fit aspect on parent while containing crop_region")

    x = max(0, min(rx - (w - rw) // 2, pw - w))
    y = max(0, min(ry - (h - rh) // 2, ph - h))
    return x, y, w, h


def render_parent_derivative(
    *,
    parent_path: Path,
    crop_region: str,
    aspect: float,
    output_path: Path,
    respect_crop_region: bool = True,
) -> tuple[int, int, int, int]:
    """Write a derivative image; return the parent crop box used.

    When ``respect_crop_region`` is False (test hook simulating a bypass), the
    full parent image is treated as the content frame instead of the recorded
    region.
    """
    from PIL import Image

    if not parent_path.is_file():
        raise ParentDerivativeError(f"parent image not found: {parent_path}")

    output_path = Path(output_path)

    with Image.open(parent_path) as source:
        parent = source.convert("RGB")
        pw, ph = parent.size
        if respect_crop_region:
            region = parse_crop_region(crop_region)
            x, y, w, h = derivative_box_for_aspect((pw, ph), region, aspect)
        else:
            x, y, w, h = center_box_for_aspect((pw, ph), aspect)
        cropped = parent.crop((x, y, x + w, y + h))

    image_format = Image.registered_extensions().get(output_path.suffix.lower())
    if image_format not in Image.SAVE:
        raise ParentDerivativeError("unsupported output image extension")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        output = output_path.open("xb")
    except FileExistsError as exc:
        raise ParentDerivativeError(f"output already exists: {output_path}") from exc
    created = None
    try:
        with output:
            created = os.fstat(output.fileno())
            cropped.save(output, format=image_format)
    except BaseException:
        # A replacement at this path belongs to another writer.
        with suppress(OSError):
            if created is not None and os.path.samestat(created, output_path.lstat()):
                output_path.unlink()
        raise
    return x, y, w, h


def resolve_source_parent(
    meta: dict,
    *,
    dropbox_root: Path | None,
    parent_override: Path | None,
) -> Path:
    """Resolve source_image.path to a readable file."""
    source = meta.get("source_image")
    if not isinstance(source, dict):
        raise ParentDerivativeError("sidecar has no source_image block")
    if parent_override is not None:
        path = Path(parent_override)
        if not path.is_file():
            raise ParentDerivativeError(f"parent image not found: {path}")
        return path

    rel = source.get("path")
    if not isinstance(rel, str) or not rel.strip():
        raise ParentDerivativeError("source_image.path is missing")
    if dropbox_root is None:
        raise ParentDerivativeError("dropbox root required to resolve source_image.path")
    if Path(rel).is_absolute() or "\x00" in rel:
        raise ParentDerivativeError("source_image.path must be a valid relative path")
    try:
        root = Path(dropbox_root).expanduser().resolve()
        path = (root / rel).resolve()
    except RuntimeError as exc:
        raise ParentDerivativeError(
            "could not resolve source_image.path under the Dropbox root"
        ) from exc
    if not path.is_relative_to(root):
        raise ParentDerivativeError("source_image.path resolves outside the Dropbox root")
    if not path.is_file():
        raise ParentDerivativeError(f"parent image not found: {path}")
    return path


def cut_from_sidecar(
    meta: dict,
    *,
    aspect: float,
    output_path: Path,
    dropbox_root: Path | None = None,
    parent_override: Path | None = None,
    respect_crop_region: bool = True,
) -> tuple[int, int, int, int]:
    """Load provenance from a validated sidecar dict and write a derivative."""
    source = meta.get("source_image")
    if not isinstance(source, dict):
        raise ParentDerivativeError("sidecar has no source_image block")
    crop_region = source.get("crop_region")
    if not isinstance(crop_region, str) or not crop_region.strip():
        raise ParentDerivativeError("source_image.crop_region is required for reframing")

    parent_path = resolve_source_parent(
        meta, dropbox_root=dropbox_root, parent_override=parent_override
    )
    return render_parent_derivative(
        parent_path=parent_path,
        crop_region=crop_region,
        aspect=aspect,
        output_path=output_path,
        respect_crop_region=respect_crop_region,
    )
