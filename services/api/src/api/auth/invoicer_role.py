"""The invoicing-only company role (src/lib/auth/invoicer-role.ts, auth.api.04's row).

Ported ahead by tenancy.delta.03 for the portfolio scope (api.teams.portfolio.resolve_company_scope): only the role
constant and its one-line test, as the TS spells them. auth.api.04 brings the route and page lists with the file.
"""

INVOICER_ROLE = "invoicer"


def is_invoicer_role(role: str | None) -> bool:
  return role == INVOICER_ROLE
