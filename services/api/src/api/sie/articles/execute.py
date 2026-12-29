"""Writing a confirmed article import (port of src/app/api/import/articles/execute/route.ts). The batch is planned in
memory and written set-based: a supplier price list (crm#1383) written row by row took one database round trip per row."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.articles.service import RevenueAccountStatus, check_revenue_account, ensure_article_number
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE
from api.common.error_messages import get_error_message
from api.events.bus import event_bus
from api.events.types import ArticleCreated, event
from api.parties.rows import insert_many_returning, insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.sie.articles.bulk_update import PlannedArticleUpdate, plan_article_upserts
from api.sie.articles.match import load_article_keys
from api.sie.articles.types import ArticleImportError
from api.sie.notices import ImportNotice, make_notice
from api.sie.register_runs import record_register_import_run, snapshot_rows_for_undo
from api.sie.shared.column_utils import normalize_name_key

# Articles per insert or upsert statement.
ARTICLE_WRITE_SLICE = 500


@dataclass(slots=True)
class _PlannedInsert:
  """A new article this batch inserts, with the file row it came from."""

  row_index: int
  name: str
  payload: dict[str, Any]


class _FileValues:
  """The currency and revenue account a row names, kept only when the company can use them; one it cannot is dropped with
  one warning for the whole file."""

  def __init__(self, ctx: OperationContext, warnings: list[str], notices: list[ImportNotice]) -> None:
    self._ctx = ctx
    self._warnings = warnings
    self._notices = notices
    self._currencies: set[str] | None = None
    self._currencies_read = False
    self._accounts: dict[str, RevenueAccountStatus] = {}
    self._dropped_currencies: set[str] = set()

  async def currency(self, code: str | None) -> str | None:
    """Read only when a row names one: most files have no currency column. When the table cannot be read the code passes
    through, and the foreign key is the backstop."""
    if not code:
      return None
    if not self._currencies_read:
      found = await select_rows(self._ctx.session, "currencies", {}, columns="code")
      self._currencies = {row["code"] for row in found.rows} if found.error is None else None
      self._currencies_read = True
    if self._currencies is None or code in self._currencies:
      return code
    if code not in self._dropped_currencies:
      self._dropped_currencies.add(code)
      self._warnings.append(f"Valutan {code} stöds inte, ignorerades: priset importerades som SEK.")
      self._notices.append(make_notice("articles_currency_unsupported", "notice", {"code": code}))
    return None

  async def revenue_account(self, account: str | None) -> str | None:
    if not account:
      return None
    status = self._accounts.get(account)
    if status is None:
      status = self._accounts[account] = await check_revenue_account(self._ctx.session, self._ctx.company_id, account)
      if status == "activatable":
        self._warnings.append(f"Försäljningskonto {account} är inte aktiverat i kontoplanen. Artiklar importerades utan kontoöverstyrning.")
        self._notices.append(make_notice("articles_account_inactive", "action", {"account": account}))
      elif status == "invalid":
        self._warnings.append(f"Försäljningskonto {account} är ogiltigt, ignorerades.")
        self._notices.append(make_notice("articles_account_invalid", "notice", {"account": account}))
    return account if status == "ok" else None


def _merged_fields(row: Mapping[str, Any], revenue_account: str | None, currency: str | None) -> dict[str, Any]:
  """The fields the file clearly carries a value for. Type, unit and VAT rate carry the parser's defaults, which cannot be
  told from an absent column, so they are left as they are; an absent currency never puts an article back to SEK."""
  merged: dict[str, Any] = {}
  if row["name"]:
    merged["name"] = row["name"]
  if row["name_en"]:
    merged["name_en"] = row["name_en"]
  if row["price_excl_vat"] > 0:
    merged["price_excl_vat"] = row["price_excl_vat"]
  if row["cost_price"] is not None:
    merged["cost_price"] = row["cost_price"]
  for key in ("ean", "housework_type", "notes"):
    if row[key]:
      merged[key] = row[key]
  if revenue_account:
    merged["revenue_account"] = revenue_account
  if currency:
    merged["currency"] = currency
  return merged


async def execute_article_import(ctx: OperationContext, rows: Sequence[Mapping[str, Any]], *, update_duplicates: bool) -> dict[str, Any]:
  """Import the confirmed rows. An existing article (matched by number, then by name) is updated or skipped, as
  `update_duplicates` says. Answers the result the route sends."""
  session, company_id = ctx.session, ctx.company_id
  warnings: list[str] = []
  notices: list[ImportNotice] = []
  errors: list[ArticleImportError] = []
  values = _FileValues(ctx, warnings, notices)

  by_number: dict[str, str | _PlannedInsert] = {}
  by_name: dict[str, str | _PlannedInsert] = {}
  for article in await load_article_keys(session, company_id):
    if article["article_number"]:
      by_number[article["article_number"]] = article["id"]
    if key := normalize_name_key(article["name"]):
      by_name.setdefault(key, article["id"])

  inserts: list[_PlannedInsert] = []
  updates: dict[str, PlannedArticleUpdate] = {}
  skipped = updated_count = 0

  for row in rows:
    number, name_key = row["article_number"], normalize_name_key(row["name"])
    match = (by_number.get(number) if number else None) or (by_name.get(name_key) if name_key else None)
    revenue_account = await values.revenue_account(row["revenue_account"])
    currency = await values.currency(row.get("currency"))

    if match is not None:
      merged = _merged_fields(row, revenue_account, currency) if update_duplicates else {}
      if not merged:
        skipped += 1
      elif isinstance(match, _PlannedInsert):
        # A second row for an article this batch creates goes into the same insert.
        match.payload |= merged
        updated_count += 1
      elif planned := updates.get(match):
        # Rows naming the same article become one update; the later values win.
        planned.merged |= merged
        planned.rows.append((row["row_index"], row["name"]))
      else:
        updates[match] = PlannedArticleUpdate(match, merged, [(row["row_index"], row["name"])])
      continue

    insert = _PlannedInsert(
      row["row_index"],
      row["name"],
      {
        "user_id": ctx.user_id,
        "company_id": company_id,
        "name": row["name"],
        "name_en": row["name_en"],
        "type": row["type"],
        "unit": row["unit"] or "st",
        "price_excl_vat": row["price_excl_vat"],
        "currency": currency or "SEK",
        "vat_rate": row["vat_rate"],
        "revenue_account": revenue_account,
        "cost_price": row["cost_price"],
        "ean": row["ean"],
        "housework_type": row["housework_type"],
        "notes": row["notes"],
        "article_number": number,
      },
    )
    inserts.append(insert)
    # Later rows match the planned article too.
    if number:
      by_number[number] = insert
    if name_key:
      by_name.setdefault(name_key, insert)

  before = await snapshot_rows_for_undo(session, company_id, "articles", list(updates), update_duplicates=update_duplicates)

  created: list[dict[str, Any]] = []
  for i in range(0, len(inserts), ARTICLE_WRITE_SLICE):
    batch = inserts[i : i + ARTICLE_WRITE_SLICE]
    written = await insert_many_returning(session, "articles", [insert.payload for insert in batch])
    if written.error is None:
      created += json_rows(written)
      continue
    # One statement is all or nothing, so the failing row is found by writing them one at a time.
    for insert in batch:
      single = await insert_returning(session, "articles", insert.payload)
      if single.error is None:
        created += json_rows(single)
      elif sqlstate(single.error) == "23505":
        skipped += 1  # The number is another article's.
      else:
        errors.append({"row_index": insert.row_index, "name": insert.name, "reason": str(get_error_message(single.error))})

  # Best effort: an article without a number can still be used, and numbered later.
  for article in created:
    if article["article_number"]:
      continue
    try:
      article["article_number"] = await ensure_article_number(session, company_id, article["id"])
    except Exception as err:
      ctx.log.warning("article number assignment failed", error=str(err), articleId=article["id"])

  updated: list[dict[str, Any]] = []
  slices, row_by_row = plan_article_upserts(updates.values(), before, company_id, ARTICLE_WRITE_SLICE)
  for upserts in slices:
    written = await insert_many_returning(session, "articles", [upsert.payload for upsert in upserts], upsert=True)
    if written.error is not None:
      ctx.log.warning("article upsert slice failed, writing it row by row", error=str(written.error), size=len(upserts))
      row_by_row += [upsert.planned for upsert in upserts]
      continue
    updated += json_rows(written)
    updated_count += sum(len(upsert.planned.rows) for upsert in upserts)
  for planned in row_by_row:
    single = await update_returning(session, "articles", planned.merged, {"id": planned.id, "company_id": company_id})
    if single.error is None and single.rows:
      updated += json_rows(single)
      updated_count += len(planned.rows)
      continue
    reason = str(get_error_message(single.error or {"code": "PGRST116", "message": SINGLE_ROW_MESSAGE}))
    errors += [{"row_index": index, "name": name, "reason": reason} for index, name in planned.rows]
  errors.sort(key=lambda e: e["row_index"])

  for article in created:
    await event_bus.emit(event(ArticleCreated(article=article, company_id=str(company_id), user_id=str(ctx.user_id))), session=session)

  await record_register_import_run(session, company_id, ctx.user_id, "articles", created=created, updated=updated, before=before, log=ctx.log)

  return {
    "success": not errors,
    "created": len(created),
    "updated": updated_count,
    "skipped": skipped,
    "failed": len(errors),
    "errors": errors,
    "warnings": warnings,
    "notices": notices,
  }
