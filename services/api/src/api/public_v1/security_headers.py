"""Security headers of the public /api/v1 answers (port of src/lib/api/v1/security-headers.ts).

The discovery routes (/llms.txt, the skills index, the OpenAPI document) and the other public reads answer without the auth
wrapper, so they set these themselves.
"""

from typing import Final

# No script, style, image or form context in JSON or plain text: the strictest CSP costs nothing. X-Robots-Tag is left out on
# purpose: the discovery routes exist to be read by AI agents.
PUBLIC_SECURITY_HEADERS: Final[dict[str, str]] = {
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "X-Frame-Options": "DENY",
  "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}

# The authenticated v1 responses: a crawler that respects X-Robots-Tag skips them for training.
WRAPPED_RESPONSE_HEADERS: Final[dict[str, str]] = {**PUBLIC_SECURITY_HEADERS, "X-Robots-Tag": "noai, noimageai"}


def with_public_security_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
  return {**PUBLIC_SECURITY_HEADERS, **(extra or {})}
