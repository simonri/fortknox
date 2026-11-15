"""HMAC identity verification for PostHog Support conversations (port of lib/analytics/identity-hash.ts).

Without it a support ticket is scoped to one browser session; with it PostHog trusts that this browser really is
`distinct_id`, so the thread follows the person. The hash is computed server side: POSTHOG_SECRET_API_KEY is a real
secret and never reaches the browser. Only the per-user hash does, which is useless without the key.
"""

import hashlib
import hmac

from api.settings import settings


def compute_identity_hash(distinct_id: str) -> str | None:
  """None when the key is unset (local dev, CI, self-hosted): callers degrade to unverified tickets."""
  secret = settings.POSTHOG_SECRET_API_KEY
  if not secret or not distinct_id:
    return None
  return hmac.new(secret.encode(), distinct_id.encode(), hashlib.sha256).hexdigest()
