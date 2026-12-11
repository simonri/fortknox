"""The starter chart of accounts per legal form: port of the `seed_chart_of_accounts(p_company_id, p_entity_type)`
database function (db_objects: ledger, python_service), as last defined by Accounted's
20261126150000_migration_reset_replacement_joins_owner_team.sql (the bostadsrättsförening rows of
20261027180101_bostadsrattsforening_foundation.sql, the ideell förening 3901 of
20261015180200_ideell_forening_medlemsavgifter_account.sql).

The rows are the function's VALUES lists, copied verbatim and in the same insert order. They are not derived from the
BAS reference: the enskild firma and ideell förening equity rows deliberately carry no sru_code (EF files NE-bilaga,
föreningar file INK3), which the reference would fill in.

Behavior kept from the SQL:
- user_id on every row is the company's created_by.
- A company that already has any chart_of_accounts row is left alone (the function returned early), which makes the
  seed idempotent and is what correct_company_entity_type relies on after deleting the seeded rows.
- An entity type outside the five branches gets the common rows only; nothing raises.
- No VAT column is written: the BEFORE INSERT trigger set_known_default_vat_rate fills default_vat_rate on 3001/3002.

The function was SECURITY DEFINER; here it is a server-side service writing through the caller's session, the way the
company-creation services write the company's first cash account.
"""

from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# (account_number, account_name, account_class, account_group, account_type, normal_balance, sru_code)
type SeedRow = tuple[str, str, int, str, str, str, str | None]

_ASSETS: Final[tuple[SeedRow, ...]] = (
  ("1510", "Kundfordringar", 1, "15", "asset", "debit", "7251"),
  ("1910", "Kassa", 1, "19", "asset", "debit", "7281"),
  ("1930", "Företagskonto / checkkonto", 1, "19", "asset", "debit", "7281"),
  ("1940", "Övriga bankkonton", 1, "19", "asset", "debit", "7281"),
)

# Enskild firma equity: sru_code intentionally NULL. The BAS reference maps these to INK2 SRU 7221, the aktiebolag
# tax form; EF files NE-bilaga, and owner drawings/contributions on 2013/2018 must not be reported as balance-sheet
# equity by SIE/INK2 consumers.
_EQUITY_ENSKILD_FIRMA: Final[tuple[SeedRow, ...]] = (
  ("2010", "Eget kapital", 2, "20", "equity", "credit", None),
  ("2013", "Övriga egna uttag", 2, "20", "equity", "credit", None),
  ("2018", "Övriga egna insättningar", 2, "20", "equity", "credit", None),
)

_EQUITY_AKTIEBOLAG: Final[tuple[SeedRow, ...]] = (
  ("2081", "Aktiekapital", 2, "20", "equity", "credit", "7301"),
  ("2091", "Balanserat resultat", 2, "20", "equity", "credit", "7302"),
  ("2099", "Årets resultat", 2, "20", "equity", "credit", "7302"),
)

# Ideell förening equity (BAS 2060-2069). The year closes to 2069 and is carried to 2068 at the next year start.
# sru_code NULL: föreningar file INK3, whose SRU codes are not modelled.
_EQUITY_IDEELL_FORENING: Final[tuple[SeedRow, ...]] = (
  ("2067", "Balanserat överskott eller underskott", 2, "20", "equity", "credit", None),
  ("2068", "Överskott eller underskott från föregående år", 2, "20", "equity", "credit", None),
  ("2069", "Årets resultat", 2, "20", "equity", "credit", None),
)

# Bundet eget kapital uses member and debenture contributions, not share capital. Retained and current-year results
# remain in the 2090 group.
_EQUITY_EKONOMISK_FORENING: Final[tuple[SeedRow, ...]] = (
  ("2083", "Medlemsinsatser", 2, "20", "equity", "credit", "7301"),
  ("2084", "Förlagsinsatser", 2, "20", "equity", "credit", "7301"),
  ("2086", "Reservfond", 2, "20", "equity", "credit", "7301"),
  ("2091", "Balanserat resultat", 2, "20", "equity", "credit", "7302"),
  ("2099", "Årets resultat", 2, "20", "equity", "credit", "7302"),
)

# Bundet eget kapital of a bostadsrättsförening: the members' insatser (ÅRL 3 kap. 10 b §; BAS 2083, named Insatser as
# K3 kapitel 38 and the BFN examples name the post) and the fond för yttre underhåll, its own bundet post moved only by
# omföring (K3 38.14-38.15, BAS 2088). The result closes to 2099 and carries to 2098, as for an ekonomisk förening.
# Upplåtelseavgifter have no BAS account and are not seeded.
_EQUITY_BOSTADSRATTSFORENING: Final[tuple[SeedRow, ...]] = (
  ("2083", "Insatser", 2, "20", "equity", "credit", "7301"),
  ("2088", "Fond för yttre underhåll", 2, "20", "equity", "credit", "7301"),
  ("2091", "Balanserat resultat", 2, "20", "equity", "credit", "7302"),
  ("2099", "Årets resultat", 2, "20", "equity", "credit", "7302"),
)

# Liabilities, with the BAS 2026 VAT account labels.
_LIABILITIES: Final[tuple[SeedRow, ...]] = (
  ("2440", "Leverantörsskulder", 2, "24", "liability", "credit", "7365"),
  ("2611", "Utgående moms försäljning inom Sverige, 25%", 2, "26", "liability", "credit", "7369"),
  ("2621", "Utgående moms försäljning inom Sverige, 12%", 2, "26", "liability", "credit", "7369"),
  ("2631", "Utgående moms försäljning inom Sverige, 6%", 2, "26", "liability", "credit", "7369"),
  ("2641", "Debiterad ingående moms", 2, "26", "liability", "credit", "7369"),
  ("2650", "Redovisningskonto för moms", 2, "26", "liability", "credit", "7369"),
  ("2710", "Personalskatt", 2, "27", "liability", "credit", "7369"),
  ("2731", "Avräkning socialavgifter", 2, "27", "liability", "credit", "7369"),
)

_SHAREHOLDER_DEBT_AKTIEBOLAG: Final[tuple[SeedRow, ...]] = (("2893", "Skuld till aktieägare", 2, "28", "liability", "credit", "7369"),)

# A förening has no owner: money settled with a member (utlägg, an advance) is a plain short-term liability, the
# counterpart of EF 2013/2018 and AB 2893 in the booking paths.
_MEMBER_DEBT_IDEELL_FORENING: Final[tuple[SeedRow, ...]] = (("2890", "Övriga kortfristiga skulder", 2, "28", "liability", "credit", None),)
_MEMBER_DEBT_EKONOMISK_FORENING: Final[tuple[SeedRow, ...]] = (("2890", "Övriga kortfristiga skulder", 2, "28", "liability", "credit", "7369"),)

# Member settlement as for an ekonomisk förening, and the inre reparationsfond: the members' own funds, a liability
# (BAS 2892).
_MEMBER_DEBT_BOSTADSRATTSFORENING: Final[tuple[SeedRow, ...]] = (
  ("2890", "Övriga kortfristiga skulder", 2, "28", "liability", "credit", "7369"),
  ("2892", "Inre reparationsfond/underhållsfond", 2, "28", "liability", "credit", "7369"),
)

# Membership fees are övriga rörelseintäkter that are tax-exempt for the association and outside VAT; a dedicated
# sub-account under BAS group 39 lets the INK2S 4.5c adjustment be detected from the ledger.
_MEMBERSHIP_FEES_EKONOMISK_FORENING: Final[tuple[SeedRow, ...]] = (("3901", "Medlemsavgifter", 3, "39", "revenue", "credit", "7413"),)

# Medlemsavgifter in an ideell förening: the first income post of the förenklat årsbokslut (BFNAR 2010:1 bilaga 2),
# income when paid (7.1). BAS has no account for them (BAS INK3R coupling, note 1), so the förening gets the same
# sub-account under group 39 as an ekonomisk förening. sru_code None, as for the rest of the förening's seed: INK3 is
# not modelled.
_MEMBERSHIP_FEES_IDEELL_FORENING: Final[tuple[SeedRow, ...]] = (("3901", "Medlemsavgifter", 3, "39", "revenue", "credit", None),)

# Revenue. 3001/3002 carry the official BAS 2026 names: 3001 takes all 25% revenue and 3002 is the 12% account.
_REVENUE: Final[tuple[SeedRow, ...]] = (
  ("3001", "Försäljning inom Sverige, 25 % moms", 3, "30", "revenue", "credit", "7410"),
  ("3002", "Försäljning inom Sverige, 12 % moms", 3, "30", "revenue", "credit", "7410"),
  ("3100", "Momsfri försäljning", 3, "31", "revenue", "credit", "7410"),
  ("3900", "Övriga rörelseintäkter", 3, "39", "revenue", "credit", "7413"),
  ("3960", "Valutakursvinster", 3, "39", "revenue", "credit", "7413"),
)

_COGS: Final[tuple[SeedRow, ...]] = (("4000", "Varuinköp", 4, "40", "expense", "debit", "7511"),)

_EXTERNAL_EXPENSES: Final[tuple[SeedRow, ...]] = (
  ("5010", "Lokalhyra", 5, "50", "expense", "debit", "7513"),
  ("5410", "Förbrukningsinventarier", 5, "54", "expense", "debit", "7513"),
  ("5420", "Programvaror", 5, "54", "expense", "debit", "7513"),
  ("5460", "Förbrukningsmaterial", 5, "54", "expense", "debit", "7513"),
  ("5800", "Resekostnader", 5, "58", "expense", "debit", "7513"),
  ("5910", "Annonsering", 5, "59", "expense", "debit", "7513"),
  ("6071", "Representation avdragsgill", 6, "60", "expense", "debit", "7513"),
  ("6110", "Kontorsmateriel", 6, "61", "expense", "debit", "7513"),
  ("6212", "Mobiltelefon", 6, "62", "expense", "debit", "7513"),
  ("6230", "Datakommunikation", 6, "62", "expense", "debit", "7513"),
  ("6530", "Redovisningstjänster", 6, "65", "expense", "debit", "7513"),
  ("6570", "Bankavgifter", 6, "65", "expense", "debit", "7513"),
  ("6991", "Övriga avdragsgilla kostnader", 6, "69", "expense", "debit", "7513"),
)

# Personnel. BAS names: 7010 kollektivanställda, 7210 tjänstemän. The payroll engine books gross salaries to 7210
# and vacation pay to 7285 (auto-created with its BAS name when first needed).
_PERSONNEL_EMPLOYERS: Final[tuple[SeedRow, ...]] = (
  ("7010", "Löner till kollektivanställda", 7, "70", "expense", "debit", "7514"),
  ("7210", "Löner till tjänstemän", 7, "72", "expense", "debit", "7514"),
  ("7510", "Arbetsgivaravgifter", 7, "75", "expense", "debit", "7514"),
)

_FX_LOSSES: Final[tuple[SeedRow, ...]] = (("7960", "Valutakursförluster", 7, "79", "expense", "debit", "7517"),)

_FINANCIAL: Final[tuple[SeedRow, ...]] = (
  ("8310", "Ränteintäkter", 8, "83", "revenue", "credit", "7417"),
  ("8410", "Räntekostnader", 8, "84", "expense", "debit", "7522"),
)


def seed_rows(entity_type: str) -> list[SeedRow]:
  """The rows seed_chart_of_accounts inserts for a legal form, in the function's insert order."""
  rows: list[SeedRow] = [*_ASSETS]
  if entity_type == "enskild_firma":
    rows += _EQUITY_ENSKILD_FIRMA
  if entity_type == "aktiebolag":
    rows += _EQUITY_AKTIEBOLAG
  if entity_type == "ideell_forening":
    rows += _EQUITY_IDEELL_FORENING
  if entity_type == "ekonomisk_forening":
    rows += _EQUITY_EKONOMISK_FORENING
  if entity_type == "bostadsrattsforening":
    rows += _EQUITY_BOSTADSRATTSFORENING
  rows += _LIABILITIES
  if entity_type == "aktiebolag":
    rows += _SHAREHOLDER_DEBT_AKTIEBOLAG
  if entity_type == "ideell_forening":
    rows += _MEMBER_DEBT_IDEELL_FORENING
  if entity_type == "ekonomisk_forening":
    rows += _MEMBER_DEBT_EKONOMISK_FORENING
  if entity_type == "bostadsrattsforening":
    rows += _MEMBER_DEBT_BOSTADSRATTSFORENING
  if entity_type == "ekonomisk_forening":
    rows += _MEMBERSHIP_FEES_EKONOMISK_FORENING
  if entity_type == "ideell_forening":
    rows += _MEMBERSHIP_FEES_IDEELL_FORENING
  rows += _REVENUE
  rows += _COGS
  rows += _EXTERNAL_EXPENSES
  if entity_type in ("aktiebolag", "ekonomisk_forening", "bostadsrattsforening"):
    rows += _PERSONNEL_EMPLOYERS
  rows += _FX_LOSSES
  rows += _FINANCIAL
  return rows


_INSERT = text("""
  INSERT INTO chart_of_accounts (
    user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
    plan_type, is_system_account, sru_code
  ) VALUES (
    :user_id, :company_id, :account_number, :account_name, :account_class, :account_group, :account_type, :normal_balance,
    'k1', true, :sru_code
  )
""")


async def seed_chart_of_accounts(session: AsyncSession, company_id: UUID | str, entity_type: str) -> None:
  """Seed the company's starter chart for its legal form, unless it already has any account."""
  user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()

  account_count = (await session.execute(text("SELECT count(*) FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id})).scalar_one()
  if account_count > 0:
    return

  params: list[dict[str, Any]] = [
    {
      "user_id": user_id,
      "company_id": company_id,
      "account_number": number,
      "account_name": name,
      "account_class": account_class,
      "account_group": group,
      "account_type": account_type,
      "normal_balance": normal_balance,
      "sru_code": sru_code,
    }
    for number, name, account_class, group, account_type, normal_balance, sru_code in seed_rows(entity_type)
  ]
  await session.execute(_INSERT, params)
