"""VENDOR_LOGOS_FETCH switches the vendor-logo cron on (true or 1; port of src/lib/vendor-logos/flag.ts). Off by default:
until an operator sets it, the cron answers "skipped" and no vendor website is ever contacted. Icons already stored keep
showing either way; the flag only governs fetching."""

from api.common.switches._env import Env, process_env
from api.common.zod import js_trim


def vendor_logos_fetch_enabled(env: Env | None = None) -> bool:
  return js_trim(process_env(env).get("VENDOR_LOGOS_FETCH") or "").lower() in ("true", "1")
