"""Builds the company graph from the tables that exist (port of src/lib/arkiv/graph/build.ts). Every read is capped
(api.arkiv.repository.graph_rows), and a cap that was hit marks the graph as truncated.

Aggregation is the default: documents fold into one node per group unless an agreement, a fact or a link points at them;
counterparties beyond the top twenty by flow fold into one; only accounts with movement appear; upcoming items stay within
ninety days.

`draw_company_graph` is the picture, pure: rows in, graph out, amounts as Decimals. `build_company_graph` reads the rows and
answers the graph as jsonb and the API carry it."""

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.graph.merchant_key import is_payment_text, merchant_key, merchant_label
from api.arkiv.graph.types import CLUSTER_LABELS, ClusterId, CompanyGraph, GraphLink, GraphNode, LinkKind, NodeKind
from api.arkiv.numbers import json_ready, now_iso, whole
from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.common.dates import add_days_iso
from api.common.invariants.account_number import is_account_number
from api.common.js_error import js_slice, js_str
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import from_double, round_ore, to_double

MONTHS = 12
UPCOMING_DAYS = 90
TOP_PARTIES = 20
ACTIVE_DAYS = 90
"""A counterparty paid within this many days is active; older ones are drawn faded and say so."""
GRAPH_VERSION = 3
"""Bump when the rules that draw the graph change, so stored snapshots are rebuilt instead of served."""

type Authority = Literal["skatteverket", "bolagsverket"]
type Row = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class FactRule:
  authority: Authority
  why: str
  accounts: re.Pattern[str] | None = None
  deadlines: re.Pattern[str] | None = None


_VAT_ACCOUNTS = js_re(r"^26\d\d$")
_REGISTERED = FactRule("bolagsverket", "registered with Bolagsverket")
# What a registration drives. A fact from Skatteverket or Bolagsverket is the reason certain accounts move and certain
# deadlines exist; drawing that as a link is what lets a person (or an agent) walk from "momsregistrerad" to the VAT
# accounts and the next VAT return without knowing the accounting.
FACT_RULES: dict[str, FactRule] = {
  "vat_registered": FactRule(
    "skatteverket", "VAT registration: the VAT accounts move and VAT returns fall due", _VAT_ACCOUNTS, js_re("moms|vat|periodisk", "i")
  ),
  "vat_period": FactRule("skatteverket", "the VAT period sets when VAT returns fall due", _VAT_ACCOUNTS, js_re("moms|vat", "i")),
  "vat_method": FactRule("skatteverket", "the VAT method decides when VAT is reported", _VAT_ACCOUNTS),
  "employer_registered": FactRule(
    "skatteverket",
    "employer registration: payroll taxes are booked and the employer declaration falls due",
    js_re(r"^(27\d\d|75\d\d)$"),
    js_re("arbetsgivar|agi", "i"),
  ),
  "f_skatt": FactRule("skatteverket", "F-skatt: preliminary tax is paid in instalments", deadlines=js_re("f_skatt|skatteinbetalning|preliminär", "i")),
  "fiscal_year": FactRule(
    "bolagsverket",
    "the fiscal year sets when the annual report is due",
    deadlines=js_re("arsredovisning|årsredovisning|annual|bolagsverket|inkomstdeklaration", "i"),
  ),
  "org_number": _REGISTERED,
  "legal_name": _REGISTERED,
  "registered_office": _REGISTERED,
  "share_capital": FactRule("bolagsverket", "registered with Bolagsverket", js_re("^2081$")),
  "share_count": _REGISTERED,
  "board": _REGISTERED,
  "signatories_rule": _REGISTERED,
  "auditor": _REGISTERED,
  "registration_date": _REGISTERED,
  "business_description": _REGISTERED,
}
# What a ledger-derived fact was read from (api.arkiv.facts.derive_company): salary cost from the pay accounts, revenue
# from the 3xxx accounts, a baseline or a loan balance from the accounts its evidence names, a top counterparty from the
# party or merchant node its evidence names.
LEDGER_FACT_RULES: dict[str, tuple[str, re.Pattern[str] | None]] = {
  "monthly_salary_cost": ("averaged from the pay accounts of the last twelve months", js_re(r"^7[0-3]\d\d$")),
  "revenue_12m": ("netted from the revenue accounts of the last twelve months", js_re(r"^3[0-7]\d\d$")),
  "loan_balance": ("the standing balance of the loan accounts", None),
  "monthly_cost_baseline": ("the typical month on this account", None),
  "top_counterparty": ("the money moved with this counterparty in the last twelve months", None),
}

AUTHORITY_DOC_TYPES: dict[str, Authority] = {
  "registration.bolagsverket": "bolagsverket",
  "filing.bolagsverket": "bolagsverket",
  "decision.skatteverket": "skatteverket",
}
_DOC_GROUPS: dict[str, frozenset[str]] = {
  "authority": frozenset(AUTHORITY_DOC_TYPES),
  "corporate": frozenset({"minutes.board", "minutes.agm", "share_subscription_list", "annual_report"}),
  "receipts_invoices": frozenset({"receipt", "supplier_invoice", "credit_note", "customer_invoice"}),
  "statements": frozenset({"bank_statement", "tax_account_statement"}),
}
GROUP_LABELS = {
  "agreements": "Avtal utan koppling",
  "authority": "Myndighetsdokument",
  "corporate": "Bolagshandlingar",
  "receipts_invoices": "Kvitton och fakturor",
  "statements": "Kontoutdrag",
  "other": "Övriga dokument",
}
INVOICE_SOURCE_TYPES = frozenset({"invoice_created", "invoice_paid", "invoice_cash_payment", "credit_note"})

_TAX_ACCOUNT = js_re(r"^(26|27)\d\d$")
_STAFF_ACCOUNT = js_re(r"^7\d\d\d$")
_NOT_IN_REF = js_re("[^a-z0-9åäö]+")
_BOLAGSVERKET_DEADLINE = js_re("bolagsverket|annual|arsredovisning", "i")


def _evidence_accounts(evidence: Any) -> list[str]:
  """The account numbers a fact's evidence (one row of sources) names, whether stored as strings or as { account } rows."""
  if not isinstance(evidence, dict):
    return []
  found = [evidence["account"]] if isinstance(evidence.get("account"), str) else []
  accounts = evidence.get("accounts")
  for account in accounts if isinstance(accounts, list) else []:
    if isinstance(account, str) and is_account_number(account):
      found.append(account)
    elif isinstance(account, dict) and isinstance(account.get("account"), str):
      found.append(account["account"])
  return list(dict.fromkeys(found))


def document_group(doc_type: str | None) -> str:
  if doc_type and doc_type.startswith("agreement."):
    return "agreements"
  return next((group for group, types in _DOC_GROUPS.items() if doc_type in types), "other")


def months_back_iso(today: str, months: int) -> str:
  """`setUTCMonth(getUTCMonth() - months)`: a day the target month lacks rolls into the next one (31 March less one month is 3
  March), unlike add_months_iso, which clamps."""
  day = date.fromisoformat(today)
  years, month = divmod(day.year * 12 + day.month - 1 - months, 12)
  return (date(years, month + 1, 1) + timedelta(days=day.day - 1)).isoformat()


def _amount(value: Any) -> Decimal:
  return Decimal(0) if value is None else Decimal(str(value))


@dataclass(slots=True)
class _Tally:
  amount: Decimal = Decimal(0)
  count: int = 0

  def add(self, amount: Decimal) -> None:
    self.amount += amount
    self.count += 1


@dataclass(slots=True)
class _Merchant:
  label: str
  entries: dict[Any, None] = field(default_factory=dict)
  flow: Decimal = Decimal(0)
  last: str = ""
  accounts: dict[str, _Tally] = field(default_factory=dict)


def _tally[K](tallies: dict[K, _Tally], key: K, amount: Decimal) -> None:
  tallies.setdefault(key, _Tally()).add(amount)


def _later(days: dict[Any, str], key: Any, day: str | None) -> None:
  if day and days.get(key, "") < day:
    days[key] = day


class _Drawing:
  """The nodes and links drawn so far, and the ledger facts every later stage reads."""

  def __init__(self, today: str, rows: Mapping[str, Sequence[Row]]) -> None:
    self.today = today
    self.rows = rows
    self.nodes: dict[str, GraphNode] = {}
    self.links: dict[tuple[str, str, LinkKind], GraphLink] = {}
    self.months = [months_back_iso(today, i)[:7] for i in range(MONTHS - 1, -1, -1)]
    self.series: dict[str, list[Decimal]] = {}
    self.movement: dict[str, Decimal] = {}
    self.entry_accounts: dict[Any, dict[str, Decimal]] = {}
    self.entry_source: dict[Any, tuple[str, Any]] = {}
    self.entry_date: dict[Any, str] = {}

  def add(self, ref: str, cluster: ClusterId, kind: NodeKind, label: str, weight: Decimal | int, meta: dict[str, Any]) -> None:
    self.nodes.setdefault(ref, {"ref": ref, "cluster": cluster, "kind": kind, "label": label, "weight": Decimal(weight), "meta": meta})

  def link(self, source: str, target: str, kind: LinkKind, evidence: dict[str, Any]) -> None:
    if source == target or source not in self.nodes or target not in self.nodes:
      return
    self.links.setdefault((source, target, kind), {"source": source, "target": target, "kind": kind, "evidence": evidence})

  def link_moved(self, source: str, accounts: re.Pattern[str] | None, evidence: dict[str, Any]) -> None:
    """Links `source` to every account with movement that `accounts` names."""
    for account, moved in self.movement.items():
      if accounts and accounts.search(account):
        self.link(source, f"account:{account}", "link", {**evidence, "movement": round_ore(moved)})

  def is_active(self, last_seen: str) -> bool:
    return last_seen >= add_days_iso(self.today, -ACTIVE_DAYS)

  def ledger(self) -> None:
    """Accounts with posted movement in the period, with a monthly series."""
    month_index = {month: i for i, month in enumerate(self.months)}
    names = {str(a["account_number"]): a["account_name"] for a in self.rows["accounts"]}
    for line in self.rows["lines"]:
      account, entry, day = str(line["account_number"]), line["journal_entry_id"], line["entry_date"] or ""
      amount = _amount(line["debit_amount"]) + _amount(line["credit_amount"])
      self.movement[account] = self.movement.get(account, Decimal(0)) + amount
      series = self.series.setdefault(f"account:{account}", [Decimal(0)] * MONTHS)
      if (i := month_index.get(day[:7])) is not None:
        series[i] = round_ore(series[i] + amount)
      accounts = self.entry_accounts.setdefault(entry, {})
      accounts[account] = accounts.get(account, Decimal(0)) + amount
      self.entry_source[entry] = (line["source_type"], line["source_id"])
      _later(self.entry_date, entry, day)
    for account, moved in self.movement.items():
      label = js_trim(f"{account} {names.get(account) or ''}")
      self.add(f"account:{account}", "ledger", "account", label, round_ore(moved), {"account": account, "movement": round_ore(moved)})

  def _party_entries(self) -> tuple[dict[Any, Any], dict[str, _Merchant]]:
    """Which party each verifikat belongs to, from what was booked against invoices and supplier invoices and from the bank
    side; and the merchants of the bank texts that name no party."""
    customer_party = {c["id"]: c["party_id"] for c in self.rows["customers"]}
    supplier_party = {s["id"]: s["party_id"] for s in self.rows["suppliers"]}
    invoice_party = {i["id"]: party for i in self.rows["invoices"] if (party := customer_party.get(i["customer_id"]))}
    entry_party = {
      entry: invoice_party[source_id]
      for entry, (source_type, source_id) in self.entry_source.items()
      if source_type in INVOICE_SOURCE_TYPES and source_id in invoice_party
    }
    for invoice in self.rows["supplier_invoices"]:
      if party := supplier_party.get(invoice["supplier_id"]):
        for entry in (invoice["registration_journal_entry_id"], invoice["payment_journal_entry_id"]):
          if entry:
            entry_party[entry] = party
    # A booked transaction whose counterparty alias names a party ties its verifikat to that party. Without an alias, a
    # party whose name cleans to the same key as the bank text is the same counterpart; and a bank text with no party at
    # all becomes a merchant node of its own, folded by its key.
    alias_party = {a["alias_key"]: a["party_id"] for a in self.rows["aliases"]}
    party_by_key: dict[str, Any] = {}
    for party in self.rows["parties"]:
      if key := merchant_key(party["display_name"]):
        party_by_key.setdefault(key, party["id"])
    merchants: dict[str, _Merchant] = {}
    for tx in self.rows["booked_transactions"]:
      entry = tx["journal_entry_id"]
      if not entry or entry in entry_party:
        continue
      texts = [raw for raw in (tx["original_description"], tx["merchant_name"], tx["description"]) if raw]
      known = next((p for raw in texts if (p := alias_party.get(normalize_counterparty_name(raw)) or party_by_key.get(merchant_key(raw)))), None)
      if known:
        entry_party[entry] = known
        _later(self.entry_date, entry, tx["date"])
        continue
      raw = tx["merchant_name"] or tx["original_description"] or tx["description"]
      key = merchant_key(raw)
      # A salary transfer or an own withdrawal names a payment, not a payee: the employees and the owner are drawn elsewhere.
      if not key or is_payment_text(key):
        continue
      merchants.setdefault(key, _Merchant(merchant_label(raw))).entries[entry] = None
      _later(self.entry_date, entry, tx["date"])
    return entry_party, merchants

  def counterparties(self) -> None:
    entry_party, merchants = self._party_entries()
    flow: dict[Any, Decimal] = {}
    last_seen: dict[Any, str] = {}
    account_flow: dict[tuple[Any, str], _Tally] = {}
    for entry, party in entry_party.items():
      if entry not in self.entry_accounts:
        continue
      _later(last_seen, party, self.entry_date.get(entry))
      for account, amount in self.entry_accounts[entry].items():
        flow[party] = flow.get(party, Decimal(0)) + amount
        _tally(account_flow, (party, account), amount)
    for merchant in merchants.values():
      for entry in merchant.entries:
        if entry not in self.entry_accounts:
          continue
        merchant.last = max(merchant.last, self.entry_date.get(entry, ""))
        for account, amount in self.entry_accounts[entry].items():
          merchant.flow += amount
          _tally(merchant.accounts, account, amount)
    merchants = {key: m for key, m in merchants.items() if m.flow > 0}

    # Parties and merchants share the same room, ranked by flow; a party an agreement names is always drawn.
    referenced = {a["counterparty_party_id"]: None for a in self.rows["agreements"] if a["counterparty_party_id"]}
    documented = {link["party_id"] for link in self.rows["document_links"] if link["target_kind"] == "party" and link["party_id"]}
    ranked: list[tuple[Literal["party", "merchant"], Any, Decimal]] = [("party", p["id"], flow.get(p["id"], Decimal(0))) for p in self.rows["parties"]]
    ranked += [("merchant", key, m.flow) for key, m in merchants.items()]
    ranked.sort(key=lambda c: c[2], reverse=True)
    drawn = [(kind, key) for kind, key, moved in ranked if moved > 0 or (kind == "party" and key in referenced)][:TOP_PARTIES]
    kept = dict.fromkeys([key for kind, key in drawn if kind == "party"] + list(referenced))
    kept_merchants = {key for kind, key in drawn if kind == "merchant"}

    by_id = {p["id"]: p for p in self.rows["parties"]}
    for party in kept:
      if party not in by_id:
        continue
      last, moved = last_seen.get(party), round_ore(flow.get(party, Decimal(0)))
      active = self.is_active(last) if last else party in referenced
      meta = {"party_kind": by_id[party]["kind"], "flow": moved, "last_seen": last, "active": active, "documented": party in documented}
      self.add(f"party:{party}", "party", "party", by_id[party]["display_name"], moved, meta)
    for (party, account), tally in account_flow.items():
      if party in kept:
        source = "invoices and supplier invoices booked in the period"
        self.link(
          f"party:{party}",
          f"account:{account}",
          "posting",
          {"kind": "derived", "amount": round_ore(tally.amount), "entries": tally.count, "source": source},
        )
    # The bank text is the node until the resolver makes a party of it.
    for key, merchant in merchants.items():
      if key in kept_merchants:
        self._merchant(key, merchant)
    folded = sum(p["id"] not in kept for p in self.rows["parties"]) + len(merchants) - len(kept_merchants)
    if folded > 0:
      self.add("parties:others", "party", "parties_folded", f"Övriga motparter, {folded} st", folded, {"count": folded})

  def _merchant(self, key: str, merchant: _Merchant) -> None:
    ref = f"merchant:{_NOT_IN_REF.sub('-', key)}"
    moved = round_ore(merchant.flow)
    meta = {
      "flow": moved,
      "last_seen": merchant.last or None,
      "active": bool(merchant.last) and self.is_active(merchant.last),
      "documented": False,
      "payments": len(merchant.entries),
      "bank_text": key,
    }
    self.add(ref, "party", "merchant", merchant.label, moved, meta)
    source = "bank transactions booked in the period, matched on the bank text"
    for account, tally in merchant.accounts.items():
      self.link(ref, f"account:{account}", "posting", {"kind": "derived", "amount": round_ore(tally.amount), "entries": tally.count, "source": source})

  def authorities(self) -> None:
    """Static nodes, linked by what they said and what they take."""
    self.add("authority:skatteverket", "authority", "authority", "Skatteverket", 4, {})
    self.add("authority:bolagsverket", "authority", "authority", "Bolagsverket", 3, {})
    for account, moved in self.movement.items():
      if _TAX_ACCOUNT.search(account):
        self.link("authority:skatteverket", f"account:{account}", "posting", {"kind": "derived", "movement": round_ore(moved)})

  def agreements(self) -> None:
    for a in self.rows["agreements"]:
      size = a["principal"] if a["principal"] is not None else a["amount"]
      weight = max(2.0, min(12.0, math.log10(max(1.0, to_double(_amount(size)))) * 2))
      meta = {"agreement_kind": a["kind"], **{k: a[k] for k in ("status", "ends_on", "amount", "period", "principal")}}
      self.add(f"agreement:{a['id']}", "agreement", "agreement", a["title"], from_double(weight), meta)

  def documents(self) -> None:
    """One node per document something points at or an authority sent; the rest fold into one node per group."""
    sources: Iterable[Row] = (*self.rows["agreements"], *self.rows["facts"])
    referenced = {r["source_document_id"] for r in sources if r["source_document_id"]} | {link["document_id"] for link in self.rows["document_links"]}
    groups: dict[str, list[Row]] = {}
    for d in self.rows["documents"]:
      if d["id"] in referenced or d["doc_type"] in AUTHORITY_DOC_TYPES:
        self.add(f"document:{d['id']}", "document", "document", d["file_name"], 2, {"doc_type": d["doc_type"], "created_at": d["created_at"]})
      else:
        groups.setdefault(document_group(d["doc_type"]), []).append(d)
    for group, folded in groups.items():
      meta = {"group": group, "count": len(folded), "sample": [d["file_name"] for d in folded[:3]]}
      weight = from_double(max(2.0, math.log10(len(folded) + 1) * 4))
      self.add(f"documents:{group}", "document", "documents_folded", f"{GROUP_LABELS[group]}, {len(folded)} st", weight, meta)
      # What the folded documents book against: the accounts of their vouchers.
      entries = [d["journal_entry_id"] for d in folded if d["journal_entry_id"]]
      booked: dict[str, Decimal] = {}
      for entry in entries:
        for account, amount in self.entry_accounts.get(entry, {}).items():
          booked[account] = booked.get(account, Decimal(0)) + amount
      for account, amount in sorted(booked.items(), key=lambda b: b[1], reverse=True)[:8]:
        self.link(f"documents:{group}", f"account:{account}", "posting", {"kind": "aggregate", "amount": round_ore(amount), "documents": len(entries)})
    for a in self.rows["agreements"]:
      if a["counterparty_party_id"]:
        self.link(f"agreement:{a['id']}", f"party:{a['counterparty_party_id']}", "party", {"kind": "fk"})
      if a["source_document_id"]:
        self.link(f"agreement:{a['id']}", f"document:{a['source_document_id']}", "source", {"kind": "fk"})

  def facts(self) -> None:
    doc_type = {d["id"]: d["doc_type"] for d in self.rows["documents"]}
    for f in self.rows["facts"]:
      ref, predicate, value = f"fact:{f['id']}", f["predicate"], f["value_text"]
      meta = {"predicate": predicate, "value": js_slice(value, 200), "valid_from": f["valid_from"]}
      self.add(ref, "fact", "fact", f"{predicate}: {js_slice(value, 60)}", 2, meta)
      if source := f["source_document_id"]:
        self.link(ref, f"document:{source}", "source", {"kind": "fk"})
        if authority := AUTHORITY_DOC_TYPES.get(doc_type.get(source) or ""):
          self.link(f"authority:{authority}", ref, "authority", {"kind": "derived", "via": "source document type"})
      # A registration is not just a fact about the company: it is why certain accounts move and certain deadlines exist.
      if rule := FACT_RULES.get(predicate):
        self.link(f"authority:{rule.authority}", ref, "authority", {"kind": "rule", "via": rule.why})
        self.link_moved(ref, rule.accounts, {"kind": "rule", "via": rule.why})
      # A fact read off the ledger points back at the accounts and the counterparty it was read from: the evidence a
      # derive records is the fact's source row (record_company_fact stores it in sources).
      if ledger := LEDGER_FACT_RULES.get(predicate):
        why, accounts = ledger
        self.link_moved(ref, accounts, {"kind": "derived", "via": why})
        for evidence in f.get("sources") or []:
          for account in _evidence_accounts(evidence):
            self.link(ref, f"account:{account}", "link", {"kind": "derived", "via": why})
          if isinstance(evidence, dict) and isinstance(evidence.get("node"), str):
            self.link(ref, evidence["node"], "link", {"kind": "derived", "via": why})

  def document_links(self) -> None:
    for d in self.rows["documents"]:
      if authority := AUTHORITY_DOC_TYPES.get(d["doc_type"] or ""):
        self.link(f"authority:{authority}", f"document:{d['id']}", "authority", {"kind": "derived", "via": "document type"})
    for link in self.rows["document_links"]:
      for kind in ("party", "agreement"):
        if link["target_kind"] == kind and (target := link[f"{kind}_id"]):
          self.link(f"document:{link['document_id']}", f"{kind}:{target}", "link", {"kind": "fk"})

  def obligations(self) -> None:
    """Matched ones tie an agreement to the accounts that paid; expected ones within ninety days are upcoming."""
    tx_entry = {t["id"]: t["journal_entry_id"] for t in self.rows["transactions"]}
    paid: dict[tuple[Any, str], _Tally] = {}
    for o in self.rows["obligations"]:
      if o["status"] == "matched" and o["transaction_id"]:
        for account, amount in self.entry_accounts.get(tx_entry.get(o["transaction_id"]), {}).items():
          _tally(paid, (o["agreement_id"], account), amount)
      if o["status"] == "expected" and o["due_on"] >= self.today:
        ref, amount = f"obligation:{o['id']}", _amount(o["amount"])
        meta = {"due_on": o["due_on"], "amount": amount, "obligation_kind": o["kind"], "direction": o["direction"]}
        self.add(ref, "upcoming", "obligation", f"{o['kind']} {o['due_on']}, {whole(amount)} kr", 2, meta)
        self.link(f"agreement:{o['agreement_id']}", ref, "upcoming", {"kind": "fk"})
    for (agreement, account), tally in paid.items():
      self.link(f"agreement:{agreement}", f"account:{account}", "matched", {"kind": "match", "amount": round_ore(tally.amount), "payments": tally.count})

  def people(self) -> None:
    """The payroll; the accounts the salary runs booked are what tie a person to the books."""
    # Which verifikat each salary run booked: the run is the source of its salary, employer-contribution, pension and
    # vacation entries.
    run_entries: dict[Any, list[Any]] = {}
    for entry, (source_type, source_id) in self.entry_source.items():
      if source_type == "salary_payment" and source_id:
        run_entries.setdefault(source_id, []).append(entry)
    booked: dict[Any, dict[str, tuple[Decimal, set[Any]]]] = {}
    for r in self.rows["run_employees"]:
      run = r["salary_run_id"]
      for entry in run_entries.get(run, []):
        for account in self.entry_accounts.get(entry, {}):
          if not _STAFF_ACCOUNT.search(account):
            continue
          accounts = booked.setdefault(r["employee_id"], {})
          amount, runs = accounts.get(account, (Decimal(0), set()))
          accounts[account] = (amount if run in runs else amount + _amount(r["gross_salary"]), runs | {run})
    for e in self.rows["employees"]:
      if e["employment_end"] and e["employment_end"] < self.today:
        continue
      ref = f"person:{e['id']}"
      self.add(ref, "person", "person", js_trim(f"{e['first_name']} {e['last_name']}"), 2, {"role": e["employment_type"]})
      ties = booked.get(e["id"], {})
      for account, (amount, runs) in ties.items():
        evidence = {"kind": "derived", "amount": round_ore(amount), "payments": len(runs), "source": "salary runs booked in the period"}
        self.link(ref, f"account:{account}", "role", evidence)
      if not ties and "7010" in self.movement and e["employment_type"] == "employee":
        self.link(ref, "account:7010", "role", {"kind": "derived", "via": "salary account has movement"})

  def upcoming(self) -> None:
    """Deadlines and what the books say is missing."""
    ruled = [(f["id"], rule) for f in self.rows["facts"] if (rule := FACT_RULES.get(f["predicate"]))]
    for d in self.rows["deadlines"]:
      ref, kind, tax_kind = f"deadline:{d['id']}", d["deadline_type"], d.get("tax_deadline_type")
      meta = {"due_date": d["due_date"], "deadline_type": kind, "tax_deadline_type": tax_kind, "status": d["status"]}
      self.add(ref, "upcoming", "deadline", f"{d['title']}, {d['due_date']}", 2, meta)
      authority: Authority = "bolagsverket" if _BOLAGSVERKET_DEADLINE.search(kind) else "skatteverket"
      self.link(f"authority:{authority}", ref, "authority", {"kind": "derived", "via": "deadline type"})
      for fact, rule in ruled:
        if rule.deadlines and rule.deadlines.search(f"{kind} {tax_kind or ''} {d['title']}"):
          self.link(f"fact:{fact}", ref, "upcoming", {"kind": "rule", "via": rule.why})
    for x in self.rows["expected"]:
      ref, detail = f"expected:{x['id']}", x["detail"]
      rule_name = js_str("document" if detail.get("rule") is None else detail["rule"])
      expected_type, evidence = detail.get("expected_type"), detail.get("evidence")
      label = f"Saknas: {rule_name if expected_type is None else js_str(expected_type)}"
      self.add(ref, "agreement", "expected", label, 3, {"rule": rule_name, "expected_type": expected_type, "evidence": evidence, "missing": True})
      accounts = evidence.get("accounts") if isinstance(evidence, dict) else None
      for account in accounts or []:
        self.link(ref, f"account:{account}", "expected", {"kind": "derived", "via": "the evidence behind the request"})


_STAGES: tuple[Callable[[_Drawing], None], ...] = (
  _Drawing.ledger,
  _Drawing.counterparties,
  _Drawing.authorities,
  _Drawing.agreements,
  _Drawing.documents,
  _Drawing.facts,
  _Drawing.document_links,
  _Drawing.obligations,
  _Drawing.people,
  _Drawing.upcoming,
)


def draw_company_graph(company_id: UUID | str, today: str, rows: Mapping[str, Sequence[Row]]) -> CompanyGraph:
  """The graph of the rows `repository.graph_rows` reads."""
  drawing = _Drawing(today, rows)
  for stage in _STAGES:
    stage(drawing)
  nodes = list(drawing.nodes.values())
  return {
    "company": {"ref": f"company:{company_id}", "name": rows["company"][0]["name"] if rows["company"] else ""},
    "version": GRAPH_VERSION,
    "computed_at": now_iso(),
    "period": {"from": months_back_iso(today, MONTHS), "to": today},
    "months": drawing.months,
    "series": drawing.series,
    "clusters": [{"id": id_, "label": label, "count": sum(n["cluster"] == id_ for n in nodes)} for id_, label in CLUSTER_LABELS.items()],
    "nodes": nodes,
    "links": list(drawing.links.values()),
    "truncated": len(rows["lines"]) >= repository.GRAPH_LINE_CAP
    or len(rows["booked_transactions"]) >= repository.GRAPH_TRANSACTION_CAP
    or len(rows["documents"]) >= repository.GRAPH_DOCUMENT_CAP,
  }


async def build_company_graph(session: AsyncSession, company_id: UUID | str, today: str) -> CompanyGraph:
  rows = await repository.graph_rows(session, company_id, from_=months_back_iso(today, MONTHS), today=today, horizon=add_days_iso(today, UPCOMING_DAYS))
  return json_ready(draw_company_graph(company_id, today, rows))
