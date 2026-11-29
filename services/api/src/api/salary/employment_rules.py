"""Which employment types an entity type may put on payroll (port of src/lib/salary/employment-rules.ts, ported early
by salary.api.01). The application-layer mirror of the enforce_ef_no_owner_employee trigger (#782): an enskild firma
owner takes egna uttag (2013), never lön, and board members are an aktiebolag concept.
"""

EF_FORBIDDEN_EMPLOYMENT_TYPES = ("company_owner", "board_member")

EF_OWNER_EMPLOYMENT_ERROR = (
  "En enskild firma kan inte ha sin ägare eller styrelse som anställd. "
  + "Som ägare tar du ut pengar via eget uttag (konto 2013), inte lön. "
  + 'Lägg bara upp dina anställda (anställningstyp "employee").'
)


def is_employment_type_allowed_for_entity(entity_type: str | None, employment_type: str | None) -> bool:
  """Permissive for everything except owner/board employment on an enskild firma, and for empty inputs."""
  if entity_type != "enskild_firma":
    return True
  if not employment_type:
    return True
  return employment_type not in EF_FORBIDDEN_EMPLOYMENT_TYPES
