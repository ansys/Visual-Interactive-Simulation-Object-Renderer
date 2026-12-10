"""
PickRequest
===========
One click to pick at, and the miss disc around it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

PICK_RADIUS_CSS: float = 6.0
"""Radius of the miss disc in CSS pixels, for part and geometry picks."""


@dataclass(frozen=True)
class PickRequest:
    """One click: a device pixel of the picked window (origin bottom-left), the miss radius in CSS px, device px per CSS px."""

    x: int
    y: int
    radius_css: float
    pixel_scale: float

    @property
    def radius_px(self) -> float:
        """The miss radius in device pixels: radius_css × pixel_scale."""
        return self.radius_css * self.pixel_scale

    @property
    def centre(self) -> tuple[float, float]:
        """The pixel's centre in display coordinates: (x + 0.5, y + 0.5)."""
        return (self.x + 0.5, self.y + 0.5)

    def disc_rings(self, width: int, height: int) -> list[list[tuple[int, int]]]:
        """Pixels other than (x, y), inside the window, whose centres lie within radius_px; grouped by equal distance, nearest first, each ring in (dy, dx) order."""
        reach = int(math.floor(self.radius_px))
        limit = self.radius_px * self.radius_px
        rings: dict[int, list[tuple[int, int]]] = {}
        for dy in range(-reach, reach + 1):
            for dx in range(-reach, reach + 1):
                squared = dx * dx + dy * dy
                if squared == 0 or squared > limit:
                    continue
                px, py = self.x + dx, self.y + dy
                if 0 <= px < width and 0 <= py < height:
                    rings.setdefault(squared, []).append((px, py))
        return [rings[squared] for squared in sorted(rings)]

    def disc_square(self, margin_px: float) -> tuple[float, float, float, float]:
        """Display square (x0, x1, y0, y1) holding every disc centre, grown by margin_px."""
        cx, cy = self.centre
        reach = self.radius_px + margin_px
        return (cx - reach, cx + reach, cy - reach, cy + reach)
