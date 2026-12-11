"""Port of src/components/settings/__tests__/migration-reset-attestation.test.ts (new at the f55bc8614 pin;
tenancy.delta.05): the request schema case. The two catalog cases are apps/web's
src/components/settings/migration-reset-attestation.test.ts.

The "Gör om migrering" filing attestation covers filings made on the basis of the bookkeeping in the app, through any
channel, and stays required. The refusal's wording is the head CompanyMigrationResetSchema of src/lib/api/schemas.ts,
a row of platform.delta.03: behind the pin until that chunk lands, and required to pass once it does.
"""

from api.common.api_schemas.tail import CompanyMigrationResetSchema
from api.common.zod import safe_parse
from api.tests.port_manifest import behind_pin

VALID = {
  "confirm_name": "Exempel AB",
  "reason": "Migreringen importerade samma år två gånger.",
  "confirm_no_filed_declarations": True,
  "confirm_retained_archive": True,
}


class TestMigrationResetAttestation:
  @behind_pin("files", "src/lib/api/schemas.ts", "the attestation's refusal names the bookkeeping as the basis at the pin")
  def test_still_required_and_refused_with_the_same_reading(self) -> None:
    assert safe_parse(CompanyMigrationResetSchema, VALID).success is True
    refused = safe_parse(CompanyMigrationResetSchema, {**VALID, "confirm_no_filed_declarations": False})
    assert refused.success is False
    assert refused.error is not None
    assert refused.error.issues[0].path == ["confirm_no_filed_declarations"]
    assert "med den här bokföringen som underlag" in refused.error.issues[0].message
