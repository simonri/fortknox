"""Whether new SIE imports are admitted, SIE_IMPORT_JOBS (port of src/lib/import/__tests__/sie-job-admission.test.ts).
Hosted, they are off unless switched on. An install of one's own has no cutover to stage, so there they are on unless
switched off."""

import pytest
from api.common.user_facing import user_facing_code
from api.settings import settings
from api.sie.import_jobs import SIEJobValidationError
from api.sie.job_submission import accepts_sie_jobs
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_submission import submit_untouched

CONTENT = '#FLAGGA 0\n#SIETYP 4\n#RAR 0 20260101 20261231\n#VER "" "" 20260201 "Synthetic"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'
HOSTED = "Nya SIE-importer är tillfälligt pausade. Pågående importer fortsätter."


def deployment(monkeypatch: pytest.MonkeyPatch, *, self_hosted: bool, flag: str) -> None:
  monkeypatch.setattr(settings, "SELF_HOSTED", "true" if self_hosted else "")
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", flag)


@pytest.mark.parametrize(
  ("self_hosted", "flag", "admitted"),
  # An empty assignment in .env is not a decision to switch it off.
  [(False, "", False), (False, "false", False), (False, "true", True), (True, "", True), (True, "true", True), (True, "false", False)],
)
def test_who_admits_imports(monkeypatch: pytest.MonkeyPatch, *, self_hosted: bool, flag: str, admitted: bool) -> None:
  deployment(monkeypatch, self_hosted=self_hosted, flag=flag)
  assert accepts_sie_jobs() is admitted


@pytest.mark.asyncio
class TestSubmission:
  async def test_hosted_names_no_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
    deployment(monkeypatch, self_hosted=False, flag="")
    with pytest.raises(SIEJobValidationError) as refused:
      await submit_untouched(CONTENT)
    assert str(refused.value) == HOSTED

  async def test_self_hosted_gets_past_the_gate_with_nothing_configured(self, monkeypatch: pytest.MonkeyPatch, parser: None) -> None:
    deployment(monkeypatch, self_hosted=True, flag="")
    # Only the validation after the gate refuses a class 9 target.
    with pytest.raises(SIEJobValidationError) as refused:
      await submit_untouched(CONTENT, [mapping("1930", "1930"), mapping("3001", "9999")])
    assert refused.value.code == "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS"

  async def test_the_operator_is_told_which_setting_switched_it_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    deployment(monkeypatch, self_hosted=True, flag="false")
    with pytest.raises(SIEJobValidationError) as refused:
      await submit_untouched(CONTENT)
    assert str(refused.value) == (
      "SIE-importen är avstängd på den här installationen: FORTKNOX_SIE_IMPORT_JOBS=false i appens miljö (.env). "
      + "Ta bort raden eller sätt FORTKNOX_SIE_IMPORT_JOBS=true och starta om appen. Pågående importer fortsätter."
    )
    # The wizard shows the sentence as written instead of the registry's line.
    assert user_facing_code(refused.value) == "VALIDATION_ERROR"
