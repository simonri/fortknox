"""Who may start a new Gmail consent (port of src/extensions/general/mail/lib/connect-gate.ts).

While Google's restricted-scope review is open, every consent on the hosted app shows "Google hasn't verified this app",
and prospects bounce off it. The connect button is therefore withheld on hosted unless the company is on
FORTKNOX_GOOGLE_MAIL_CONNECT_COMPANY_IDS:

  empty      nobody can start a consent (the default while in review)
  `*`        everybody (set this once Google has approved the scope)
  `id1,id2`  only those companies (the reviewer's demo company, the company the demo video is recorded in)

Existing connections are untouched: the hunt keeps searching mailboxes connected before, and disconnecting still works.
Self-hosted installs run their own Google app with their own verification status, so the gate does not apply there.
"""

from api.settings import settings


def is_mail_connect_enabled(company_id: str, raw: str | None = None) -> bool:
  """`raw` stands in for the setting."""
  if settings.is_self_hosted():
    return True
  ids = [part.strip() for part in (settings.GOOGLE_MAIL_CONNECT_COMPANY_IDS if raw is None else raw).split(",")]
  return "*" in ids or (company_id != "" and company_id in ids)
