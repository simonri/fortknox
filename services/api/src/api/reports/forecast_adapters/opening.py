"""The opening balance: what the banks last reported for the company's SEK bank accounts (cash_accounts.balance), with its age (port of
src/lib/forecast/adapters/opening.ts). Only when no bank account has a reported balance does the forecast start from the booked
balance (the bank_balance measure), and it says so: bank rows without a verifikat are not in a booked balance."""

import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.invoice_payee import is_bank_cash_account
from api.common.dates import days_between_iso, today_iso_stockholm
from api.currency.currency_utils import is_ledger_currency
from api.money import round_ore, sum_ore, to_double
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_types import ForecastCaveat, ForecastOpening
from api.reports.measures import registry as measures


class OpeningFromBank(NamedTuple):
  opening: ForecastOpening | None
  caveats: list[ForecastCaveat]
  balance_times: dict[str, datetime]
  """cash_account_id -> when its balance was reported: an executed payment after it is not in the opening yet."""


class LoadedOpening(NamedTuple):
  opening: ForecastOpening
  caveats: list[ForecastCaveat]
  balance_times: dict[str, datetime]


def opening_from_bank_balances(rows: Iterable[Mapping[str, Any]], today: str) -> OpeningFromBank:
  """openingFromBankBalances: the bank-reported opening, or None when no SEK bank account has a reported balance. `rows` are
  cash_accounts as PostgREST's JSON objects."""
  banks = [r for r in rows if r["enabled"] and (r.get("kind") or "bank") == "bank" and is_bank_cash_account(r)]
  sek = [r for r in banks if is_ledger_currency(r["currency"])]
  reported = [r for r in sek if r["balance"] is not None and math.isfinite(to_double(r["balance"]))]
  unreported = ", ".join(r["ledger_account"] for r in sek if r not in reported)
  balance_times = {r["id"]: datetime.fromisoformat(r["balance_updated_at"]) for r in reported if r["balance_updated_at"]}

  caveats: list[ForecastCaveat] = []
  if foreign := len(banks) - len(sek):
    caveats.append(
      {
        "code": "FOREIGN_CURRENCY_ACCOUNTS_LEFT_OUT",
        "message_sv": f"{foreign} bankkonto i annan valuta än SEK ingår inte i prognosen.",
        "message_en": f"{foreign} bank account(s) in a currency other than SEK are not in the forecast.",
      }
    )
  if not reported:
    return OpeningFromBank(None, caveats, balance_times)
  if unreported:
    caveats.append(
      {
        "code": "BANK_ACCOUNTS_WITHOUT_BALANCE",
        "message_sv": f"Saldot från banken saknas för {unreported}. De kontona ingår inte i ingående saldo.",
        "message_en": f"No bank balance for {unreported}. Those accounts are not in the opening balance.",
      }
    )
  oldest = min((r["balance_updated_at"] for r in reported if r["balance_updated_at"]), default=None)
  opening: ForecastOpening = {
    "amount": sum_ore(r["balance"] for r in reported),
    "source": "bank",
    "as_of": oldest,
    "age_days": max(0, int(days_between_iso(today_iso_stockholm(datetime.fromisoformat(oldest)), today))) if oldest else None,
    "accounts": [
      {
        "cash_account_id": r["id"],
        "ledger_account": r["ledger_account"],
        "name": r["name"],
        "balance": round_ore(r["balance"]),
        "balance_updated_at": r["balance_updated_at"],
      }
      for r in reported
    ],
  }
  return OpeningFromBank(opening, caveats, balance_times)


async def load_opening(session: AsyncSession, company_id: UUID | str, today: str) -> LoadedOpening:
  opening, caveats, balance_times = opening_from_bank_balances(await ForecastRepository(session, company_id).cash_accounts(), today)
  if opening is not None:
    return LoadedOpening(opening, caveats, balance_times)

  measured = await measures.get_measure(session, company_id, "bank_balance", {"as_of_date": today}, today=today)
  if not measured.ok:
    unknown: ForecastCaveat = {
      "code": "OPENING_BALANCE_UNKNOWN",
      "message_sv": "Inget banksaldo och inget bokfört saldo kunde läsas. Prognosen startar från 0 kr.",
      "message_en": "Neither a bank balance nor a booked balance could be read. The forecast starts from SEK 0.",
    }
    nothing: ForecastOpening = {"amount": Decimal(0), "source": "unknown", "as_of": None, "age_days": None, "accounts": []}
    return LoadedOpening(nothing, [*caveats, unknown], balance_times)
  is_booked: ForecastCaveat = {
    "code": "OPENING_BALANCE_BOOKED",
    "message_sv": (
      "Inget bankkonto har ett saldo från banken, så prognosen startar från det bokförda banksaldot. Banktransaktioner som inte är bokförda ingår inte i det."
    ),
    "message_en": (
      "No bank account has a balance reported by the bank, so the forecast starts from the booked bank balance. Bank transactions not yet booked are not in it."
    ),
  }
  booked: ForecastOpening = {
    "amount": round_ore(measured.data["value"]),
    "source": "booked",
    "as_of": measured.data["as_of"],
    "age_days": 0,
    "accounts": [],
  }
  return LoadedOpening(booked, [*caveats, is_booked], balance_times)
