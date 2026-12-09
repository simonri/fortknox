"""The web shell's server side (web_shell): the web app is a static SPA, so the one shell route that answers per
request, Accounted's host-aware PWA manifest (src/app/manifest.ts), is built here."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.branding import resolve_brand_by_host
from api.companies.branding_config import get_branding

# Every size the PWA icon set ships (public/icons/icon-<size>.png).
PWA_ICON_SIZES = (72, 96, 128, 144, 152, 192, 384, 512)

# src/lib/navigation/favorites.ts NAV_FAVORITES_CAP: the most menu rows a person may pin (ui_state.nav_favorites,
# validated by POST /user/ui-state). A value stub (RULINGS 1) until web_shell ports favorites.ts.
NAV_FAVORITES_CAP = 12


async def build_manifest(host: str | None, *, session: AsyncSession | None = None) -> dict[str, Any]:
  """The web app manifest for a request to `host`.

  Host-aware branding (WL-12 slice A3): a branded host installs a PWA with the brand's name and color; unknown hosts
  (the canonical domain included) get the platform branding. The icons keep the space-separated "any maskable"
  purpose the original public/manifest.json used. Key order is the TS object's, so the JSON is the same."""
  b = get_branding()
  brand = await resolve_brand_by_host(host, session=session) if host else None
  icons = [
    {"src": f"{b.pwa_icon_base_path}/icon-{size}.png", "sizes": f"{size}x{size}", "type": "image/png", "purpose": "any maskable"} for size in PWA_ICON_SIZES
  ]
  return {
    "name": brand.app_name if brand is not None else b.app_name,
    "short_name": brand.app_name if brand is not None else b.app_name,
    "description": b.app_description,
    "start_url": "/",
    "display": "standalone",
    "background_color": b.manifest_background_color,
    "theme_color": brand.brand_color if brand is not None else b.manifest_theme_color,
    "orientation": "portrait-primary",
    "icons": icons,
    "categories": ["business", "finance", "productivity"],
    "lang": "sv-SE",
  }
