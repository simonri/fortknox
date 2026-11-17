"""Database round trips of ledger services the ported route tests do not reach (their own Accounted tests are rows of
later chunks: riksbanken.test.ts in ledger.api.08, the account-* lib tests in bookkeeping.api.02). Not case ports:
they guard the SQL the services run, which swallow or skip errors by design and would otherwise fail silently, and the
create services' `created` flag. TestConvertAndFormat is the exception: riksbanken.test.ts's convertToSEK and
formatCurrencyAmount cases, ported early with the parity fixture of the same functions."""

from decimal import Decimal
from uuid import UUID

import pytest
import structlog
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.accounts.account_validation import find_missing_active_accounts, find_unresolvable_accounts
from api.accounts.chart_of_accounts_service import create_account
from api.accounts.ops import LedgerOperationContext
from api.currency import riksbanken
from api.dimensions.registry_service import create_dimension, create_dimension_value
from api.dimensions.rules_service import create_account_dimension_rule
from api.models.user import User
from api.tests.ledger.conftest import account_row, insert_account
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestExchangeRateCache:
  async def test_a_written_rate_is_read_back_and_the_first_writer_wins(self, session: AsyncSession) -> None:
    await riksbanken._write_cached_rate(session, "EUR", "2025-01-15", {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"})
    await riksbanken._write_cached_rate(session, "EUR", "2025-01-15", {"currency": "EUR", "rate": Decimal("99"), "date": "2025-01-15"})
    assert await riksbanken.read_cached_rate(session, "EUR", "2025-01-15") == {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"}
    assert await riksbanken.read_cached_rate(session, "EUR", "2025-01-16") is None
    # The degraded-mode fallback: the latest cached observation on or before the day.
    assert (await riksbanken._read_latest_cached_rate(session, "EUR", "2025-01-20")) == {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"}


@pytest.mark.asyncio
class TestBackfillAndValidation:
  async def test_backfill_seeds_a_missing_bas_account_and_never_resurrects_an_inactive_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "6580", is_active=False)
    seeded = await backfill_standard_bas_accounts(session, company, user.id, ["3740", "6580", "0000"])
    assert seeded == ["3740"]
    row = await account_row(session, company, "3740")
    assert (row["account_name"], row["plan_type"], row["is_active"], row["sru_code"]) == ("Öres- och kronutjämning", "full_bas", True, "7410")
    assert (await account_row(session, company, "6580"))["is_active"] is False

  async def test_find_unresolvable_accounts_reports_unknown_and_deactivated_numbers_only(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930")
    await insert_account(session, company, user.id, "6580", is_active=False)
    numbers = ["1930", "3740", "6580", "0000", "1930", ""]
    assert await find_missing_active_accounts(session, company, numbers) == ["3740", "6580", "0000"]
    # 3740 is in BAS and absent: the engine seeds it, so it is resolvable.
    assert await find_unresolvable_accounts(session, company, numbers) == ["6580", "0000"]


@pytest.mark.asyncio
class TestCreateOutcomes:
  """The four create services answer `created: true` (lib/operations/types.ts), which the v1 operation doors turn
  into 201 (src/lib/operations/v1.ts `outcome.created ? created : ok`); a dry run and a read do not."""

  async def test_each_create_service_marks_its_success_created(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx = LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger("test"), user_id=user.id)

    preview = await create_account(ctx, {"account_number": "3740"}, dry_run=True)
    assert (preview.ok, preview.dry_run, preview.created) == (True, True, False)
    account = await create_account(ctx, {"account_number": "3740"})
    assert (account.ok, account.created) == (True, True)

    dimension = await create_dimension(ctx, {"name": "Projekt"})
    assert (dimension.ok, dimension.created) == (True, True)
    dimension_id = dimension.data["dimension"]["id"]

    value = await create_dimension_value(ctx, str(dimension_id), {"code": "P1", "name": "Projekt 1"})
    assert (value.ok, value.created) == (True, True)

    rule = await create_account_dimension_rule(ctx, {"account_number": "3740", "dimension_id": dimension_id, "rule_type": "required"})
    assert (rule.ok, rule.created) == (True, True)


class TestConvertAndFormat:
  """riksbanken.test.ts's convertToSEK and formatCurrencyAmount cases (the full grid is parity/ledger)."""

  def test_convert_to_sek_converts_amount_correctly(self) -> None:
    assert riksbanken.convert_to_sek(100, Decimal("11.42")) == Decimal(1142)
    assert isinstance(riksbanken.convert_to_sek(100, Decimal("11.42")), Decimal)

  def test_convert_to_sek_handles_zero_amount(self) -> None:
    assert riksbanken.convert_to_sek(0, Decimal("11.42")) == 0

  def test_format_eur_with_symbol_prefix(self) -> None:
    result = riksbanken.format_currency_amount(Decimal("1234.56"), "EUR")
    assert "€" in result
    assert "1" in result
    assert "234" in result

  def test_format_sek_with_currency_suffix(self) -> None:
    assert "SEK" in riksbanken.format_currency_amount(Decimal("1234.56"), "SEK")

  def test_format_nok_with_currency_suffix(self) -> None:
    assert "NOK" in riksbanken.format_currency_amount(100, "NOK")
