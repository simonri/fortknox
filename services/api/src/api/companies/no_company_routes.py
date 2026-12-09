"""Where a signed-in user with no active company may still go, and where the delete-account action lives (values and
pure helpers of src/lib/company/no-company-routes.ts, tenancy.api.06).

Copied ahead of tenancy by auth.delta.03 for the session gate (RULINGS 1, docs/port/manifest/stubs/auth.csv); pinned by
tests/auth/test_tenancy_stub_values.py. Deleting an account requires owning no companies, so a user who wants to leave
first deletes their last company and is company-less from then on: the gate sends every company-less request to
onboarding except the pages listed here.
"""

# The settings page that holds the delete-account action (AccountDangerZone).
ACCOUNT_DELETION_PATH = "/settings/security"

# Dashboard pages that render the no-company shell instead of redirecting to onboarding: Profil and the page with the
# delete-account action.
NO_COMPANY_DASHBOARD_PATHS: tuple[str, ...] = ("/settings/account", ACCOUNT_DELETION_PATH)

# "Starta aktiebolag": a founder prepares a company that does not exist yet, so the page works with no company at all.
FORMATION_PATH = "/starta-bolag"


def is_no_company_dashboard_path(pathname: str) -> bool:
  """True when `pathname` is one of NO_COMPANY_DASHBOARD_PATHS or below one."""
  return any(pathname == path or pathname.startswith(f"{path}/") for path in NO_COMPANY_DASHBOARD_PATHS)


def is_formation_path(pathname: str) -> bool:
  """True when `pathname` is the formation page or below it."""
  return pathname == FORMATION_PATH or pathname.startswith(f"{FORMATION_PATH}/")
