"""Fingerprints must keep matching the ones stored in ``archive_phash_cache.json``.

Pillow 13 changed how images are resized. That moves some dHash values by up to 13 of 256 bits,
the same size as the duplicate threshold, so comparing new values with stored ones is unsafe.
To move to Pillow 13: rebuild the stored fingerprints with it, then update the values below and
the Pillow limit in ``pyproject.toml`` in the same change.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

from fine_art_archive.collect.dedup_cascade import perceptual_hashes

WIDTH, HEIGHT = 199, 601
Pixel = tuple[int, int, int]


def _soft(x: int, y: int) -> Pixel:
    base = 120 + ((x // 29 * 7 + y // 31 * 11 + 14 * 13) % 9)
    return base, base + 4, base - 2


def _disc(x: int, y: int) -> Pixel:
    inside = (x - WIDTH // 2) ** 2 + (y - HEIGHT // 2) ** 2 < (WIDTH * 14 // 20) ** 2
    return (255, 255, 255) if inside else (30, 60, 90)


@pytest.mark.parametrize(
    ("pixel", "dhash", "ahash"),
    [
        (
            _soft,
            0x1A06034000D8601A2804030060D8681A0B0200C0401A6C061B00014060180A02,
            0x07C3E1F0F81F3F830FE0E1FCFE7F0F8FC1F0F07CFE0F3FC3C7F0F87F3E0F07C3,
        ),
        (
            _disc,
            0x00000000E0800E0FFE00C0000006C000C0000006C000FE000E0FE08000000000,
            0x00000000000000000FF0FFFFFFFFFFFFFFFFFFFFFFFF0FF00000000000000000,
        ),
    ],
)
def test_fingerprints_match_the_stored_ones(
    tmp_path: Path, pixel: Callable[[int, int], Pixel], dhash: int, ahash: int
) -> None:
    data = bytes(value for y in range(HEIGHT) for x in range(WIDTH) for value in pixel(x, y))
    path = tmp_path / "picture.png"
    Image.frombytes("RGB", (WIDTH, HEIGHT), data).save(path)
    assert perceptual_hashes(path) == (dhash, ahash)
