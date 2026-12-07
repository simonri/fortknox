"""The brand style block (port of src/lib/branding/brand-style.ts, tenancy.api.02).

Pure functions that turn a brand's colors into the `<style id="brand-vars">` block a branded host renders: brand
primary, ring and deep chrome frame in the light and the dark theme, plus light-text tokens scoped to the sidebar
(`nav[data-shell-rail]`, the icon rail) and the mobile bottom nav (`nav[data-mobile-nav]`). The selectors are `html[data-brand]...`
(specificity 0,2,1), so they beat `:root`, `.dark` and the palette selectors without relying on stylesheet order.

No brand, or a brand whose color fails the accessibility gate, renders no block: build_brand_vars_css answers None
(fail open to the default theme).
"""

import math
import re
from dataclasses import dataclass

from api.common.zod import js_trim
from api.companies.branding import get_effective_chrome, hsl_to_hex, is_brand_color_accessible
from api.money import js_math_round

_HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")


@dataclass(frozen=True, slots=True)
class _Hsl:
  h: float
  s: float
  l: float


def _hex_to_hsl(hex_color: str) -> _Hsl | None:
  """None (not an error) for anything that is not a 6-digit hex color."""
  if not isinstance(hex_color, str):
    return None
  trimmed = js_trim(hex_color)
  if not _HEX_COLOR_RE.fullmatch(trimmed):
    return None
  value = trimmed[1:]
  r = int(value[0:2], 16) / 255
  g = int(value[2:4], 16) / 255
  b = int(value[4:6], 16) / 255
  high, low = max(r, g, b), min(r, g, b)
  lightness = (high + low) / 2
  d = high - low
  h = 0.0
  s = 0.0
  if d != 0:
    s = d / (1 - abs(2 * lightness - 1))
    if high == r:
      h = math.fmod((g - b) / d, 6)
    elif high == g:
      h = (b - r) / d + 2
    else:
      h = (r - g) / d + 4
    h *= 60
    if h < 0:
      h += 360
  return _Hsl(h, s, lightness)


def _format_triplet(hsl: _Hsl) -> str:
  """The space-separated `H S% L%` triplet the theme variables use."""
  h = int(js_math_round(hsl.h)) % 360
  s = int(js_math_round(hsl.s * 100))
  lightness = int(js_math_round(hsl.l * 100))
  return f"{h} {s}% {lightness}%"


def hex_to_hsl_triplet(hex_color: str) -> str | None:
  """`#rrggbb` to the `H S% L%` triplet (e.g. #2563eb -> 221 83% 53%); None for anything else."""
  hsl = _hex_to_hsl(hex_color)
  return _format_triplet(hsl) if hsl is not None else None


# Sidebar tokens on deep chrome: fixed lightness values (any tone inside the derivation bounds gets the same lift);
# hue and saturation follow the chrome.
SIDEBAR_FOREGROUND = "0 0% 98%"
SIDEBAR_MUTED_FOREGROUND = "0 0% 75%"
SIDEBAR_SECONDARY_LIGHTNESS = 0.28
SIDEBAR_MUTED_LIGHTNESS = 0.26
SIDEBAR_BORDER_LIGHTNESS = 0.3
SIDEBAR_SATURATION_MAX = 0.35

# Dark-mode lift: a brand color below ~45% lightness disappears on dark surfaces, so the dark theme renders the same
# hue at 62%.
DARK_LIFT_LIGHTNESS_THRESHOLD = 0.45
DARK_LIFT_TARGET_LIGHTNESS = 0.62


def _dark_mode_brand_hsl(brand_hsl: _Hsl) -> _Hsl:
  if brand_hsl.l >= DARK_LIFT_LIGHTNESS_THRESHOLD:
    return brand_hsl
  return _Hsl(brand_hsl.h, brand_hsl.s, DARK_LIFT_TARGET_LIGHTNESS)


def build_brand_vars_css(brand_color: str, chrome_color: str | None) -> str | None:
  """The CSS text of the brand-vars block, or None (fail open) when the brand color fails the WCAG gate or any
  color is not valid hex."""
  from api.invoices import service as invoices

  brand_hsl = _hex_to_hsl(brand_color)
  if brand_hsl is None:
    return None
  if not is_brand_color_accessible(brand_color):
    return None
  chrome_hsl = _hex_to_hsl(get_effective_chrome(brand_color, chrome_color))
  if chrome_hsl is None:
    return None

  brand_triplet = _format_triplet(brand_hsl)
  chrome_triplet = _format_triplet(chrome_hsl)
  sidebar_saturation = min(chrome_hsl.s, SIDEBAR_SATURATION_MAX)

  def sidebar_tone(lightness: float) -> str:
    return _format_triplet(_Hsl(chrome_hsl.h, sidebar_saturation, lightness))

  # The gate guarantees 4.5:1 for white on the stored color, so the light theme's foreground is white.
  brand_vars = "\n".join(
    [
      f"  --primary: {brand_triplet};",
      "  --primary-foreground: 0 0% 100%;",
      f"  --ring: {brand_triplet};",
      f"  --frame: {chrome_triplet};",
    ]
  )

  # Dark theme: the lifted tone may need dark button text; same contrast math as the onboarding gate.
  dark_hsl = _dark_mode_brand_hsl(brand_hsl)
  dark_triplet = _format_triplet(dark_hsl)
  dark_primary_foreground = "0 0% 100%" if invoices.get_contrast_ratio("#ffffff", hsl_to_hex(dark_hsl.h, dark_hsl.s, dark_hsl.l)) >= 4.5 else "0 0% 10%"
  dark_brand_vars = "\n".join(
    [
      f"  --primary: {dark_triplet};",
      f"  --primary-foreground: {dark_primary_foreground};",
      f"  --ring: {dark_triplet};",
      f"  --frame: {chrome_triplet};",
    ]
  )

  sidebar_vars = "\n".join(
    [
      f"  --foreground: {SIDEBAR_FOREGROUND};",
      # The rail draws the active area and the plus in the strong ink, near black in the light theme.
      f"  --strong: {SIDEBAR_FOREGROUND};",
      f"  --muted-foreground: {SIDEBAR_MUTED_FOREGROUND};",
      f"  --primary: {SIDEBAR_FOREGROUND};",
      f"  --primary-foreground: {chrome_triplet};",
      f"  --secondary: {sidebar_tone(SIDEBAR_SECONDARY_LIGHTNESS)};",
      f"  --secondary-foreground: {SIDEBAR_FOREGROUND};",
      f"  --muted: {sidebar_tone(SIDEBAR_MUTED_LIGHTNESS)};",
      f"  --border: {sidebar_tone(SIDEBAR_BORDER_LIGHTNESS)};",
    ]
  )

  # Mobile bottom nav: renders on --card with --border hairlines and --primary accents.
  mobile_nav_vars = "\n".join(
    [
      f"  --card: {chrome_triplet};",
      f"  --border: {sidebar_tone(SIDEBAR_BORDER_LIGHTNESS)};",
      f"  --muted-foreground: {SIDEBAR_MUTED_FOREGROUND};",
      f"  --primary: {SIDEBAR_FOREGROUND};",
      f"  --primary-foreground: {chrome_triplet};",
    ]
  )

  return "\n".join(
    [
      "html[data-brand]:not(.dark) {",
      brand_vars,
      "}",
      "html[data-brand].dark {",
      dark_brand_vars,
      "}",
      "html[data-brand] nav[data-shell-rail] {",
      sidebar_vars,
      "}",
      "html[data-brand] nav[data-mobile-nav] {",
      mobile_nav_vars,
      "}",
    ]
  )
