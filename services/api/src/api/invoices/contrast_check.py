"""src/lib/invoices/contrast-check.ts: WCAG 2.x contrast ratio helpers (pure, no I/O).

Used by the branding settings to warn when the chosen primary color fails AA contrast (4.5:1, normal text) against
the white invoice background. Luminance is not money: float math is the TS's own.
"""

import re

_HEX = re.compile(r"#([0-9A-Fa-f]{6})")


def _parse_hex_color(hex_color: str) -> tuple[float, float, float]:
  m = _HEX.fullmatch(hex_color.strip())
  if not m:
    raise ValueError(f"Invalid hex color: {hex_color}")
  value = m.group(1)
  return int(value[0:2], 16) / 255, int(value[2:4], 16) / 255, int(value[4:6], 16) / 255


def _linearize(channel: float) -> float:
  return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
  r, g, b = _parse_hex_color(hex_color)
  return 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)


def get_contrast_ratio(hex_fg: str, hex_bg: str) -> float:
  l1 = _relative_luminance(hex_fg)
  l2 = _relative_luminance(hex_bg)
  return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def is_wcag_aa_compliant(fg: str, bg: str) -> bool:
  return get_contrast_ratio(fg, bg) >= 4.5
