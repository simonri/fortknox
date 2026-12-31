"""The company profile behind the `fetchCompanyProfile` service (port of src/extensions/general/tic/lib/profile.ts): the Lens search document
plus six detail calls, folded into the TICCompanyProfile the company snapshot reads. The keys are the wire's: the snapshot is stored.

None when TIC has no company under the number. Raises what the TIC client raises for the search; a failed detail call only leaves its
sections empty and names them in `incompleteSections`."""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, cast

from api.common.logger import create_logger
from api.common.zod import js_trim
from api.company_lookup.tic import tic_client
from api.company_lookup.tic.lens_status import is_lens_document_ceased
from api.company_lookup.tic.lookup import lens_address, lens_bankgiros, lens_email, lens_phone, lens_sni_codes, pick_company_name, registration_date_to_ms
from api.company_lookup.tic.tic_types import (
  TICBeneficialOwner,
  TICCompanyProfile,
  TICFinancialReportSummary,
  TICProfileBoardSummary,
  TICProfileFinancials,
  TICProfileFiscalYear,
  TICProfilePayrollPeriod,
  TICProfileRepresentative,
  TICProfileSignatory,
  TICProfileStatus,
)

log = create_logger("tic")

type _Row = Mapping[str, Any]
type _Rows = Sequence[_Row]

_STATUS_COLORS: Final = frozenset({"red", "yellow", "green", "neutral"})
# The detail calls in the order they are made: what each is called in the log, and the profile keys a failure leaves empty.
_DETAILS: Final = (
  ("documents", ("financialReports", "financialReportsComplete")),
  ("fiscal years", ("fiscalYear", "fiscalYearHistory")),
  ("payrolls", ("payrolls",)),
  ("representatives", ("board", "representatives")),
  ("status", ("statuses",)),
  ("beneficial-owners", ("beneficialOwners",)),
)


def _newest(rows: _Rows, key: str) -> list[_Row]:
  return sorted(rows, key=lambda row: row.get(key) or "", reverse=True)


def _pick(row: _Row, *keys: str) -> Any:
  return {key: row.get(key) for key in keys}


def _financial_report_summary(doc: _Row) -> TICFinancialReportSummary:
  """An annual report in the summary shape Lens v1 answered. v2 names the auditor instead of saying whether it was audited. An absent field
  is left out."""
  meta = doc.get("financialReportMetadata") or {}
  audited = bool(meta.get("auditor") or meta.get("auditorFullName") or meta.get("auditCompanyName"))
  opinion = meta.get("auditorFullName")
  summary = {
    "title": "Årsredovisning",
    **_pick(meta, "arrivalDate", "registrationDate", "periodStart", "periodEnd", "isInterimReport", "isConsolidatedAccounts"),
    "isAudited": True if audited else None,
    "auditOpinion": opinion if opinion is not None else meta.get("auditCompanyName"),
  }
  return cast(TICFinancialReportSummary, {key: value for key, value in summary.items() if value is not None})


def _fiscal_years(rows: _Rows) -> tuple[TICProfileFiscalYear | None, list[TICProfileFiscalYear]]:
  """The fiscal year in use (the latest updated row with both ends) and the distinct start/end pairs, newest first."""
  entries: list[TICProfileFiscalYear] = [
    {**_pick(row, "startMonthDay", "endMonthDay"), "description": row.get("startEndDescription")} for row in _newest(rows, "lastUpdatedAtUtc")
  ]
  history: dict[tuple[str, str], TICProfileFiscalYear] = {}
  for entry in entries:
    if entry["startMonthDay"] or entry["endMonthDay"]:
      history.setdefault((entry["startMonthDay"] or "", entry["endMonthDay"] or ""), entry)
  return next((e for e in entries if e["startMonthDay"] and e["endMonthDay"]), None), list(history.values())


def _signatory(doc: _Row) -> list[TICProfileSignatory]:
  description = js_trim((doc.get("mostRecentSignatory") or {}).get("signatureDescription") or "")
  return [{"description": description}] if description else []


def _board(rows: _Rows) -> TICProfileBoardSummary | None:
  if not rows:
    return None
  latest = _newest(rows, "lastUpdatedAtUtc")[0]
  return _pick(latest, "numberOfBoardMembers", "numberOfDeputyBoardMembers", "hasVacancy", "missingCEODate", "missingAuditor", "lastChangeDate")


def _representatives(rows: _Rows, now: str) -> list[TICProfileRepresentative]:
  """The positions still held, the latest first."""
  return [
    {"name": row.get("roleByPersonName"), **_pick(row, "positionType", "positionDescription", "positionStart", "positionEnd")}
    for row in _newest([row for row in rows if not row.get("positionEnd") or row["positionEnd"] > now], "positionStart")
  ]


def _payrolls(rows: _Rows) -> list[TICProfilePayrollPeriod]:
  return [
    _pick(
      row,
      "periodStart",
      "periodEnd",
      "numberOfEmployees",
      "sumPayrollTax",
      "calculatedPersonnelCosts",
      "personnelCostsInAnnualReport",
      "deviation",
      "numberOfLateFeesForPeriod",
    )
    for row in _newest(rows, "periodEnd")
  ]


def _status(row: _Row) -> TICProfileStatus:
  described = row.get("companyStatusDescription") or {}
  descriptions = (described.get("name_SE"), row.get("statusDescription"), described.get("name_EN"))
  color = row.get("statusColor")
  return {
    "code": described.get("code"),
    "description": next((d for d in descriptions if d is not None), None),
    "color": color if color in _STATUS_COLORS else None,
    "statusDate": row.get("statusDate"),
    "isCeased": described.get("isCeased"),
  }


def _beneficial_owners(notifications: Any) -> list[TICBeneficialOwner]:
  """The owners of the latest notification. Their personnummer are left out: the profile is stored, and nothing needs them."""
  if not isinstance(notifications, list):
    return []
  with_owners = [n for n in notifications if n and isinstance(n.get("bolagsverket_BeneficialOwner"), list)]
  if not with_owners:
    return []
  latest = _newest(with_owners, "notificationDate")[0]
  from_date = latest.get("fromDate")
  owners: list[TICBeneficialOwner] = []
  for owner in latest["bolagsverket_BeneficialOwner"]:
    parts = [js_trim(owner.get(part) or "") for part in ("firstName", "middleName", "lastName")]
    name = " ".join(part for part in parts if part) or js_trim(owner.get("fallbackName") or "")
    if name:
      owners.append(
        {
          "name": name,
          **_pick(owner, "extentCode", "extentDescription", "citizenshipCountryCode", "countryOfResidenceCode"),
          "registeredAt": from_date if from_date is not None else latest.get("notificationDate"),
        }
      )
  return owners


def _financials(doc: _Row) -> TICProfileFinancials | None:
  fin = doc.get("mostRecentFinancialSummary")
  if not fin:
    return None
  return {
    "periodStart": fin.get("periodStart"),
    "periodEnd": fin.get("periodEnd"),
    "netSalesK": fin.get("rs_NetSalesK"),
    "operatingProfitK": fin.get("rs_OperatingProfitOrLossK"),
    "totalAssetsK": fin.get("bs_TotalAssetsK"),
    "numberOfEmployees": fin.get("fn_NumberOfEmployees"),
    "operatingMargin": fin.get("km_OperatingMargin"),
    "netProfitMargin": fin.get("km_NetProfitMargin"),
    "equityAssetsRatio": fin.get("km_EquityAssetsRatio"),
  }


async def build_company_profile(org_number: str, *, purpose: str | None = None) -> TICCompanyProfile | None:
  """Every call is charged to the caller's purpose, 'profile' when it named none: seven Lens calls when nothing is cached."""
  charge = purpose if purpose is not None else "profile"
  doc = await tic_client.search_company_by_org_number(org_number, purpose=charge)
  if not doc:
    return None
  company_id = doc["companyId"]

  # Only what the search document does not carry already: its bank accounts, industries, contacts, purpose and signatory are read from it.
  results = await asyncio.gather(
    tic_client.get_company_documents(company_id, purpose=charge),
    tic_client.get_fiscal_years(company_id, purpose=charge),
    tic_client.get_payrolls(company_id, purpose=charge),
    tic_client.get_representatives(company_id, purpose=charge),
    tic_client.get_company_status(company_id, purpose=charge),
    tic_client.get_beneficial_owners(company_id, purpose=charge),
    return_exceptions=True,
  )
  incomplete: list[str] = []
  for (name, sections), result in zip(_DETAILS, results, strict=True):
    if isinstance(result, BaseException):
      incomplete.extend(sections)
      log.warn(f"profile: {name} fetch failed", {"orgNumber": org_number, "companyId": company_id, "reason": str(result)})
  documents, fiscal_years, payrolls, representatives, statuses, owners = (None if isinstance(r, BaseException) else r for r in results)

  now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
  fiscal_year, fiscal_year_history = _fiscal_years(fiscal_years or [])
  address = lens_address(doc)
  sector = doc.get("cSector")
  return {
    "companyId": company_id,
    "orgNumber": doc["registrationNumber"],
    "companyName": pick_company_name(doc["names"]),
    "legalEntityType": doc.get("legalEntityType"),
    "registrationDate": registration_date_to_ms(doc.get("registrationDate")) or 0,
    # A deregistered company is 'ceased', as in Lens v1.
    "activityStatus": "ceased" if is_lens_document_ceased(doc) else doc.get("activityStatus"),
    "purpose": doc.get("mostRecentPurpose"),
    "address": address,
    "registration": {
      "fTax": doc.get("isRegisteredForFTax") or False,
      "vat": doc.get("isRegisteredForVAT") or False,
      "payroll": doc.get("isRegisteredForPayroll") or False,
    },
    "sector": {"code": sector.get("categoryCode"), "description": sector.get("categoryCodeDescription")} if sector else None,
    "employeeRange": (doc.get("cNbrEmployeesInterval") or {}).get("categoryCodeDescription"),
    "turnoverRange": (doc.get("cTurnoverInterval") or {}).get("categoryCodeDescription"),
    "email": lens_email(doc),
    "phone": lens_phone(doc),
    "sniCodes": lens_sni_codes(doc),
    "bankAccounts": lens_bankgiros(doc),
    "beneficialOwners": _beneficial_owners(owners),
    "financials": _financials(doc),
    "financialReports": [_financial_report_summary(d) for d in documents or [] if d.get("type") == "annualReport"],
    # False when the documents call failed or answered nothing: "no reports" and "could not ask" must not look the same.
    "financialReportsComplete": isinstance(documents, list),
    "fiscalYear": fiscal_year,
    "fiscalYearHistory": fiscal_year_history,
    "signatory": _signatory(doc),
    "board": _board((representatives or {}).get("representativeInformation") or []),
    "representatives": _representatives((representatives or {}).get("representatives") or [], now),
    "payrolls": _payrolls((payrolls or {}).get("payroll2") or []),
    "statuses": [_status(row) for row in _newest(statuses or [], "statusDate")],
    "incompleteSections": incomplete,
    "fetchedAt": now,
  }
