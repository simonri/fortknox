"""The K2 note on immateriella and materiella anläggningstillgångar (src/lib/bokslut/arsredovisning/k2-fixed-asset-note.ts;
ÅRL 5 kap. 8 §, BFNAR 2016:10 punkt 18.10) as data: one table per balance sheet post, each a set of blocks
(anskaffningsvärden, avskrivningar, nedskrivningar) that roll the year forward from the opening to the closing balance. Both
documents print these rows: the PDF as text (the note body), the iXBRL as a table with every figure tagged.

The rows, their labels and their order are the K2 taxonomy's (se-gen-base, the note of each post in the element list of
version 2024-09-12), which Bokföringsnämnden's example 18 c and Bolagsverket's test criteria follow. A row's amount is
positive in the direction the taxonomy's standard label names ("Ökning ...", "Minskning ...", "Periodens avskrivningar");
`effect` says what that does to the block's balance.

Every figure has one source:
  - the anläggningsregister (anlaggningstillgangar_note.py), per post: the opening balances, the year's new assets on the row
    of how they came in (acquisition_type: Inköp, Rörelseförvärv, Fusion, Omklassificeringar), försäljningar/utrangeringar,
    the year's avskrivningar and nedskrivningar. The avskrivningar an asset carried when it came in by fusion or
    omklassificering (its opening amount) are the Fusion and Omklassificeringar rows of the avskrivningar block, so next
    year's opening balance holds them without anyone restating them;
  - the ledger's write-down accounts, for what they hold beyond the register (a nedskrivning booked by hand, taken over, or
    from before Accounted): the table of a post shows every nedskrivning of the post, so its opening balance is last year's
    closing whatever the source;
  - the rows neither can tell apart (FIXED_ASSET_STATED_ROWS), which the user states for the year
    (arsredovisning_narratives.fixed_asset_note_rows): omräkningsdifferenser, and which part of what the write-down accounts
    moved beyond the register came by fusion, försäljning or utrangering, omklassificering or omräkning instead of being the
    year's nedskrivning or återföring. An omräkningsdifferens stays in the post's balances until a later row takes it out, so
    a year opens with what the years before it stated (carried_from_earlier_years).

The note must tie to the books post by post, at the end of the year and at its start (fixed_asset_post_tie_out): the report
build checks it, and a stated row that breaks a tie blocks the document.

Not here: uppskrivningar (K2 allows them on byggnader och mark only, and they need the uppskrivningsfond disclosures of ÅRL 5
kap. 8 § första stycket 6 and 11 § beside them), and the posts whose note has other rows (pågående nyanläggningar and
förskott). A register asset booked on an account of such a post still gets a table, under the post's name and untagged: its
rows are not that post's rows in the taxonomy.
"""

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from api.annual_report.anlaggningstillgangar_note import CATEGORY_LABELS, AnlaggningAsset, CategoryRollforward, build_rollforward, empty_rollforward
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.ledger_fixed_asset_notes import PostGrossMovement, WriteDownsOutsideRegister
from api.annual_report.pdf_format import format_note_kronor, format_pdf_kronor
from api.annual_report.types import FixedAssetNoteBlock, FixedAssetNoteRow, FixedAssetNoteTable
from api.money import Number, round_ore, to_double

type FixedAssetBlockKey = Literal["cost", "depreciation", "impairment"]
type K2FixedAssetNotePost = str
type FixedAssetStatedRow = str
# The year's stated rows per post (arsredovisning_narratives.fixed_asset_note_rows).
type FixedAssetNoteRows = dict[K2FixedAssetNotePost, dict[FixedAssetStatedRow, Decimal]]
# What a save sends: a row with an amount, a row or a post to clear (None), or None for everything.
type FixedAssetNoteRowsPatch = Mapping[str, Mapping[str, Number | None] | None] | None

_ZERO = Decimal(0)

# The balance sheet posts whose note the K2 taxonomy defines with these rows, in balance sheet order. A stated row names one
# of them.
K2_FIXED_ASSET_NOTE_POSTS: tuple[K2FixedAssetNotePost, ...] = (
  "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter",
  "HyresratterLiknandeRattigheter",
  "Goodwill",
  "ByggnaderMark",
  "MaskinerAndraTekniskaAnlaggningar",
  "InventarierVerktygInstallationer",
  "ForbattringsutgifterAnnansFastighet",
  "OvrigaMateriellaAnlaggningstillgangar",
)

# Goodwill arises in a rörelseförvärv, never by a purchase of its own: the taxonomy has no Inköp row for it, so what the
# register holds as bought prints as Rörelseförvärv.
_NO_PURCHASE_ROW_POST = "Goodwill"

# The rows the user states, as `block.row`. Amounts are whole kronor and follow the row's standard label: an
# omräkningsdifferens of anskaffningsvärden is positive when it raises them ("Ökning (minskning)"); one of avskrivningar or
# nedskrivningar and an omklassificering of nedskrivningar are positive when they lower the accumulated amount ("Minskning
# (ökning)"). The nedskrivning rows say where a movement on the post's write-down accounts beyond the register came from.
FIXED_ASSET_STATED_ROWS: tuple[FixedAssetStatedRow, ...] = (
  "cost.omrakningsdifferenser",
  "depreciation.omrakningsdifferenser",
  "impairment.fusion",
  "impairment.forsaljningar",
  "impairment.omklassificeringar",
  "impairment.omrakningsdifferenser",
)

# The stated rows that take no negative amount, each with what to tell the user. Their standard labels name one direction:
# nedskrivningar taken over in a fusion can only add (the taxonomy's documentation of the row: "I K2 endast ökning av
# ackumulerade nedskrivningar"), and "Återförda nedskrivningar i samband med försäljningar eller utrangeringar" has no
# reverse.
_NEVER_NEGATIVE_ROWS = {
  "impairment.fusion": "Nedskrivningar som övertagits genom fusion kan bara öka de ackumulerade nedskrivningarna: ange ett positivt belopp.",
  "impairment.forsaljningar": "Nedskrivningar som lämnat posten genom försäljning eller utrangering anges som ett positivt belopp.",
}


def stated_row_issue(row: FixedAssetStatedRow, amount: Number) -> str | None:
  """Why a stated amount cannot stand on its row, or None when it can."""
  if not to_double(amount).is_integer():
    return "Ange beloppet i hela kronor."
  return _NEVER_NEGATIVE_ROWS.get(row) if to_double(amount) < 0 else None


@dataclass(frozen=True)
class _RowDef:
  row: str
  label: str
  effect: Literal[1, -1]


@dataclass(frozen=True)
class _BlockDef:
  key: FixedAssetBlockKey
  contra: bool
  opening: str
  closing: str
  rows: tuple[_RowDef, ...]


# Blocks and rows in print order, labelled with the taxonomy's row labels and with the direction of each row's standard
# label.
_BLOCKS = (
  _BlockDef(
    "cost",
    False,
    "Ingående anskaffningsvärden",
    "Utgående anskaffningsvärden",
    (
      _RowDef("inkop", "Inköp", 1),
      _RowDef("rorelseforvarv", "Rörelseförvärv", 1),
      _RowDef("fusion", "Fusion", 1),
      _RowDef("forsaljningar", "Försäljningar/utrangeringar", -1),
      _RowDef("omklassificeringar", "Omklassificeringar", 1),
      _RowDef("omrakningsdifferenser", "Omräkningsdifferenser", 1),
    ),
  ),
  _BlockDef(
    "depreciation",
    True,
    "Ingående avskrivningar",
    "Utgående avskrivningar",
    (
      _RowDef("fusion", "Fusion", 1),
      _RowDef("forsaljningar", "Försäljningar/utrangeringar", -1),
      _RowDef("omklassificeringar", "Omklassificeringar", -1),
      _RowDef("arets", "Årets avskrivningar", 1),
      _RowDef("omrakningsdifferenser", "Omräkningsdifferenser", -1),
    ),
  ),
  _BlockDef(
    "impairment",
    True,
    "Ingående nedskrivningar",
    "Utgående nedskrivningar",
    (
      _RowDef("fusion", "Fusion", 1),
      _RowDef("forsaljningar", "Försäljningar/utrangeringar", -1),
      _RowDef("aterforda", "Återförda nedskrivningar", -1),
      _RowDef("omklassificeringar", "Omklassificeringar", -1),
      _RowDef("arets", "Årets nedskrivningar", 1),
      _RowDef("omrakningsdifferenser", "Omräkningsdifferenser", -1),
    ),
  ),
)

# What a positive amount on each row does to its block's balance.
_EFFECTS = {f"{block.key}.{row.row}": row.effect for block in _BLOCKS for row in block.rows}

FIXED_ASSET_CARRYING_LABEL = "Redovisat värde"


def normalize_fixed_asset_note_rows(value: Any) -> FixedAssetNoteRows:
  """Only known posts and rows with an amount other than zero, in whole kronor. An amount its row cannot carry
  (stated_row_issue) is dropped; the API refuses it before it is stored."""
  result: FixedAssetNoteRows = {}
  if not isinstance(value, Mapping):
    return result
  for post, rows in value.items():
    if post not in K2_FIXED_ASSET_NOTE_POSTS or not isinstance(rows, Mapping):
      continue
    kept: dict[FixedAssetStatedRow, Decimal] = {}
    for row, amount in rows.items():
      if row not in FIXED_ASSET_STATED_ROWS or isinstance(amount, bool) or not isinstance(amount, int | float | Decimal) or not math.isfinite(amount):
        continue
      rounded = round_whole(amount)
      if rounded != 0 and stated_row_issue(row, rounded) is None:
        kept[row] = rounded
    if kept:
      result[post] = kept
  return result


def merge_fixed_asset_note_rows(stored: Any, sent: FixedAssetNoteRowsPatch) -> FixedAssetNoteRows:
  """The stored rows with a save applied, row by row: a row sent replaces that row, a None row removes it, a None post
  removes the post's rows, None removes everything, and what is not named stays. A user or an agent states one row at a time,
  so a save must never drop the rows it did not repeat."""
  if sent is None:
    return {}
  merged: dict[str, dict[str, Any]] = {post: dict(rows) for post, rows in normalize_fixed_asset_note_rows(stored).items()}
  for post, rows in sent.items():
    if rows is None:
      merged.pop(post, None)
      continue
    merged[post] = {row: amount for row, amount in {**merged.get(post, {}), **rows}.items() if amount is not None}
  return normalize_fixed_asset_note_rows(merged)


@dataclass(frozen=True)
class CarriedOpening:
  """What the earlier years' stated rows left in a post's opening balances."""

  # In the ingående anskaffningsvärden beyond the register's.
  cost: Decimal = _ZERO
  # In the ingående avskrivningar beyond the register's.
  depreciation: Decimal = _ZERO


def carried_from_earlier_years(earlier_years: Iterable[FixedAssetNoteRows]) -> dict[K2FixedAssetNotePost, CarriedOpening]:
  """What the stated rows of the years before left in each post's opening balances, oldest year first. An
  omräkningsdifferens changes the booked anskaffningsvärden or avskrivningar without the register knowing, and it stays on
  the post's accounts: every later year opens with it, until a stated row takes it out again (when the asset is sold, the
  opposite amount). The nedskrivning rows need no carrying: they describe movements on the write-down accounts, whose balance
  the ledger holds."""
  carried: dict[K2FixedAssetNotePost, CarriedOpening] = {}

  def moved(stated: Mapping[str, Decimal], row: FixedAssetStatedRow) -> Decimal:
    return _EFFECTS[row] * stated.get(row, _ZERO)

  for year in earlier_years:
    for post in K2_FIXED_ASSET_NOTE_POSTS:
      if stated := year.get(post):
        before = carried.get(post, CarriedOpening())
        carried[post] = CarriedOpening(
          round_ore(before.cost + moved(stated, "cost.omrakningsdifferenser")),
          round_ore(before.depreciation + moved(stated, "depreciation.omrakningsdifferenser")),
        )
  return {post: amounts for post, amounts in carried.items() if amounts.cost or amounts.depreciation}


class _StatedImpairment(NamedTuple):
  increase: Decimal
  decrease: Decimal


def _stated_impairment(stated: Mapping[FixedAssetStatedRow, Decimal]) -> _StatedImpairment:
  """What the stated nedskrivning rows of a post do to its accumulated nedskrivningar in the year, gross: `increase` raises
  them, `decrease` lowers them, both positive."""
  effects = [_EFFECTS[row] * stated.get(row, _ZERO) for row in FIXED_ASSET_STATED_ROWS if row.startswith("impairment.")]
  return _StatedImpairment(round_ore(sum((e for e in effects if e > 0), _ZERO)), round_ore(-sum((e for e in effects if e < 0), _ZERO)))


def _signed_kronor(amount: Number) -> str:
  """With the note's minus sign, as in every note body. A zero never carries a sign."""
  return format_note_kronor(round_whole(amount))


def stated_write_down_issues(
  stated: FixedAssetNoteRows, outside_write_downs: Mapping[str, WriteDownsOutsideRegister], label_of_post: Callable[[str], str]
) -> list[str]:
  """A stated nedskrivning row relabels a movement on the post's write-down accounts beyond the register. The rows that raise
  the nedskrivningar therefore cannot exceed what those accounts were credited beyond the register, nor the rows that lower
  them what they were debited. The krona the rows are stated in covers the rounding of what is booked (the accounts are in
  öre); with nothing booked in a direction, no row in it stands. Two rows that are both too large by the same amount would
  otherwise cancel in the closing balance and pass the tie."""

  def unbooked(stated_amount: Decimal, booked: Decimal) -> bool:
    return stated_amount > 0 and (booked < Decimal("0.005") or stated_amount - booked > 1)

  issues: list[str] = []
  for post in K2_FIXED_ASSET_NOTE_POSTS:
    rows = stated.get(post)
    if not rows:
      continue
    increase, decrease = _stated_impairment(rows)
    outside, label = outside_write_downs.get(post, WriteDownsOutsideRegister()), label_of_post(post)
    if unbooked(increase, outside.written):
      issues.append(
        f"Anläggningsnoten för {label}: de angivna raderna ökar nedskrivningarna med {format_pdf_kronor(increase)} kr, men postens "
        + f"nedskrivningskonton har krediterats {format_pdf_kronor(outside.written)} kr utöver anläggningsregistret under året. En "
        + "angiven nedskrivningsrad måste vara bokförd på postens nedskrivningskonton."
      )
    if unbooked(decrease, outside.released):
      issues.append(
        f"Anläggningsnoten för {label}: de angivna raderna minskar nedskrivningarna med {format_pdf_kronor(decrease)} kr, men postens "
        + f"nedskrivningskonton har debiterats {format_pdf_kronor(outside.released)} kr utöver anläggningsregistret under året. En "
        + "angiven nedskrivningsrad måste vara bokförd på postens nedskrivningskonton."
      )
  return issues


def stated_translation_issues(tables: Iterable[FixedAssetNoteTable], stated: FixedAssetNoteRows, gross_movements: Mapping[str, PostGrossMovement]) -> list[str]:
  """A stated omräkningsdifferens must be on the post's accounts, block by block: what the anskaffningskonton moved in the year
  beyond the rows the register fills is the stated difference of the anskaffningsvärden, and likewise for the accumulated
  avskrivningar (within the krona the rows are stated in). The tie of the post's value cannot see it: one row in each block of
  the same amount, neither of them booked, leaves the redovisat värde where it was. Meant for the posts that tie: on one that
  does not, the tie-out has already named the difference, and this would name it again."""
  issues: list[str] = []
  for table in tables:
    if table["post"] is None:
      continue
    rows = stated.get(table["post"], {})
    gross = gross_movements.get(table["post"], PostGrossMovement())

    def beyond_register(key: str, moved: Decimal, table: FixedAssetNoteTable = table) -> Decimal:
      """`moved` less what the register's rows of the block did to its balance in the year."""
      block = next((block for block in table["blocks"] if block["key"] == key), None)
      movements = [row for row in block["rows"] if row["kind"] == "movement" and row["key"] != f"{key}.omrakningsdifferenser"] if block else []
      return round_ore(moved - round_ore(sum((row["effect"] * row["amount"] for row in movements), _ZERO)))  # type: ignore[arg-type,misc]

    def unbooked(row: FixedAssetStatedRow, beyond: Decimal, rows: Mapping[str, Decimal] = rows) -> bool:
      return abs(beyond - _EFFECTS[row] * rows[row]) > 1

    if cost := rows.get("cost.omrakningsdifferenser"):
      beyond = beyond_register("cost", gross.cost)
      if unbooked("cost.omrakningsdifferenser", beyond):
        issues.append(
          f"Anläggningsnoten för {table['label']}: omräkningsdifferensen i anskaffningsvärdena är angiven till {_signed_kronor(cost)} kr, men "
          + f"postens anskaffningskonton har under året ändrats med {_signed_kronor(beyond)} kr utöver anläggningsregistret. En angiven "
          + "omräkningsdifferens måste vara bokförd på postens konton."
        )
    depreciation = rows.get("depreciation.omrakningsdifferenser")
    if depreciation and gross.depreciation is not None:
      beyond = beyond_register("depreciation", gross.depreciation)
      if unbooked("depreciation.omrakningsdifferenser", beyond):
        issues.append(
          f"Anläggningsnoten för {table['label']}: omräkningsdifferensen i avskrivningarna är angiven till {_signed_kronor(depreciation)} kr (ett "
          + "positivt belopp minskar de ackumulerade avskrivningarna), men postens konton för ackumulerade avskrivningar har under året "
          + f"ändrats med {_signed_kronor(beyond)} kr utöver anläggningsregistret (ett positivt belopp ökar dem). En angiven omräkningsdifferens "
          + "måste vara bokförd på postens konton."
        )
  return issues


def unstated_write_down_releases(
  tables: Iterable[FixedAssetNoteTable], stated: FixedAssetNoteRows, outside_write_downs: Mapping[str, WriteDownsOutsideRegister]
) -> list[str]:
  """What a post's write-down accounts were debited beyond the register, and no stated row accounts for, prints as återförda
  nedskrivningar. The same debit is booked when a written-down asset is sold or scrapped, or leaves the post by
  omklassificering, and only the user knows which: the amount and the rows are named, so the row it prints on is a choice and
  not a default nobody saw. One notice per post with a table; nothing within the krona the rows are stated in."""
  notices: list[str] = []
  for table in tables:
    outside = outside_write_downs.get(table["post"]) if table["post"] else None
    if not outside:
      continue
    released = round_ore(outside.released - _stated_impairment(stated.get(table["post"] or "", {})).decrease)
    if released > 1:
      notices.append(
        f"Nedskrivningar utanför anläggningsregistret, {table['label']}: postens nedskrivningskonton har debiterats {format_pdf_kronor(released)} kr "
        + "under året utöver registret, och noten visar beloppet som återförda nedskrivningar. Hör det till en tillgång som sålts eller "
        + "utrangerats, eller har det lämnat posten genom omklassificering, anges det på den raden i noten i stället. Är det en återföring "
        + "behöver inget göras."
      )
  return notices


def _build_table(
  post: K2FixedAssetNotePost | None,
  label: str,
  register: CategoryRollforward,
  stated: Mapping[FixedAssetStatedRow, Decimal],
  outside: WriteDownsOutsideRegister,
  carried: CarriedOpening,
) -> FixedAssetNoteTable:
  # The year's new assets, each on the row of how it came in. Goodwill has no Inköp row: what the register holds as bought is
  # a rörelseförvärv.
  came_in = register.tillkommande_per_satt
  no_purchase_row = post == _NO_PURCHASE_ROW_POST
  # What the new assets had been depreciated before they came onto these books (an asset's opening amount). Taken over in a
  # fusion or with an omklassificering it is that row of the avskrivningar block; on an asset bought in the year it is the
  # part of the year's avskrivningar that a previous system booked.
  came_with = register.overtagna_ack

  # The nedskrivningar the write-down accounts hold beyond the register are the post's too. A stated nedskrivning row says
  # which part of what those accounts moved came by fusion, försäljning, omklassificering or omräkning: it is taken out of
  # the year's nedskrivningar and återföringar, where the movement otherwise shows. Rows that exceed what the accounts moved
  # are refused before the document can be locked (stated_write_down_issues).
  stated_write_downs = _stated_impairment(stated)
  written_outside = max(_ZERO, round_ore(outside.written - stated_write_downs.increase))
  released_outside = max(_ZERO, round_ore(outside.released - stated_write_downs.decrease))

  # A row is the register's or the ledger's where they know it, else the stated one.
  known = {
    "cost.opening": register.ib_anskaffning + carried.cost,
    "cost.inkop": _ZERO if no_purchase_row else came_in["purchase"],
    "cost.rorelseforvarv": came_in["business_acquisition"] + (came_in["purchase"] if no_purchase_row else _ZERO),
    "cost.fusion": came_in["merger"],
    "cost.forsaljningar": register.avgaende,
    "cost.omklassificeringar": came_in["reclassification"],
    "depreciation.opening": register.ib_ack + carried.depreciation,
    "depreciation.fusion": came_with["merger"],
    "depreciation.forsaljningar": register.avgaende_ack,
    # "Minskning (ökning)": what came in with the asset raises the accumulated amount.
    "depreciation.omklassificeringar": -came_with["reclassification"],
    "depreciation.arets": register.arets_avskrivning + came_with["purchase"] + came_with["business_acquisition"],
    "impairment.opening": register.ib_ned + outside.opening,
    # The register's disposals, and what left the write-down accounts beyond it the same way.
    "impairment.forsaljningar": register.avgaende_ned + stated.get("impairment.forsaljningar", _ZERO),
    "impairment.aterforda": register.aterforda_ned + released_outside,
    "impairment.arets": register.arets_ned + written_outside,
  }

  def value(key: str) -> Decimal:
    return round_ore(known[key] if key in known else stated.get(key, _ZERO))

  closing: dict[FixedAssetBlockKey, Decimal] = {}
  blocks: list[FixedAssetNoteBlock] = []
  for block in _BLOCKS:
    opening = value(f"{block.key}.opening")
    movements: list[FixedAssetNoteRow] = [
      {"key": f"{block.key}.{row.row}", "label": row.label, "amount": value(f"{block.key}.{row.row}"), "effect": row.effect, "kind": "movement"}
      for row in block.rows
    ]
    moved = [row for row in movements if row["amount"] != 0]
    end = round_ore(sum((row["effect"] * row["amount"] for row in moved), opening))  # type: ignore[arg-type,misc]
    closing[block.key] = end
    # Anskaffningsvärden always print; another block only when it holds a figure.
    if block.key == "cost" or opening != 0 or end != 0 or moved:
      blocks.append(
        {
          "key": block.key,
          "contra": block.contra,
          "rows": [
            {"key": f"{block.key}.opening", "label": block.opening, "amount": opening, "effect": 1, "kind": "opening"},
            *moved,
            {"key": f"{block.key}.closing", "label": block.closing, "amount": end, "effect": 1, "kind": "closing"},
          ],
        }
      )
  carrying = round_ore(closing["cost"] - closing["depreciation"] - closing["impairment"])
  return {"post": post, "label": label, "blocks": blocks, "carrying": carrying}


_UNMAPPED = "category:"


def build_k2_fixed_asset_tables(
  *,
  assets: Iterable[AnlaggningAsset],
  period_start: str,
  period_end: str,
  stated: FixedAssetNoteRows,
  post_of_account: Callable[[str], str | None],
  label_of_post: Callable[[str], str],
  post_order: Sequence[str],
  outside_write_downs: Mapping[str, WriteDownsOutsideRegister] | None = None,
  carried: Mapping[str, CarriedOpening] | None = None,
) -> list[FixedAssetNoteTable]:
  """The note's tables for the year: the register's assets grouped per balance sheet post, with the stated rows. An asset whose
  account is in no post keeps its register category as an untagged table of its own. A post with stated rows, or with an
  amount carried from earlier years, gets its table even without a register asset.

  `post_of_account` gives the balance sheet post of a BAS asset account (None when none covers it), `label_of_post` the label
  the balance sheet prints it with, `post_order` the balance sheet order of the posts (K2_BR_MAPPINGS). `outside_write_downs`
  is what each post's write-down accounts hold beyond the register (write_downs_outside_register_by_post): a post with a table
  shows them in it, the ledger note keeps the posts without one. `carried` is what the earlier years' stated rows left in the
  opening balances (carried_from_earlier_years)."""
  outside_write_downs, carried = outside_write_downs or {}, carried or {}

  def group_of(asset: AnlaggningAsset) -> str:
    account = asset.get("bas_asset_account")
    post = post_of_account(account) if account else None
    return f"{_UNMAPPED}{asset['category']}" if post is None else post

  by_group = {row.category: row for row in build_rollforward(assets, period_start, period_end, group_of)}
  groups = dict.fromkeys([*by_group, *(post for post in (*stated, *carried) if post in K2_FIXED_ASSET_NOTE_POSTS)])
  categories = list(CATEGORY_LABELS)

  def rank(group: str) -> int:
    if group.startswith(_UNMAPPED):
      category = group.removeprefix(_UNMAPPED)
      return len(post_order) + 1 + (categories.index(category) if category in categories else -1)
    return post_order.index(group) if group in post_order else len(post_order)

  tables: list[FixedAssetNoteTable] = []
  for group in sorted(groups, key=rank):
    category = group.removeprefix(_UNMAPPED)
    label = CATEGORY_LABELS.get(category, category) if group.startswith(_UNMAPPED) else label_of_post(group)
    # Only a post whose note has these rows is tagged, tied and takes stated rows: an asset booked on pågående nyanläggningar
    # keeps its table, under that post's name, as plain figures.
    tagged = group in K2_FIXED_ASSET_NOTE_POSTS
    tables.append(
      _build_table(
        group if tagged else None,
        label,
        by_group.get(group) or empty_rollforward(group),
        stated.get(group, {}) if tagged else {},
        (outside_write_downs.get(group) if tagged else None) or WriteDownsOutsideRegister(),
        (carried.get(group) if tagged else None) or CarriedOpening(),
      )
    )
  return tables


def fixed_asset_row_display(block: FixedAssetNoteBlock, row: FixedAssetNoteRow) -> Decimal:
  """How a row's figure prints: a reduction of the redovisat värde with a minus."""
  return (-1 if block["contra"] else 1) * row["effect"] * row["amount"] + _ZERO  # type: ignore[operator,return-value]


def fixed_asset_note_body(tables: Iterable[FixedAssetNoteTable]) -> str:
  """The note body the PDF prints: the same rows as the tagged tables, as text."""
  lines: list[str] = []
  for table in tables:
    lines.append(table["label"])
    lines += [f"  {row['label']}: {_signed_kronor(fixed_asset_row_display(block, row))} kr" for block in table["blocks"] for row in block["rows"]]
    lines += [f"  {FIXED_ASSET_CARRYING_LABEL}: {_signed_kronor(table['carrying'])} kr", ""]
  return "\n".join(lines).rstrip()


def fixed_asset_opening_carrying(table: FixedAssetNoteTable) -> Decimal:
  """Ingående redovisat värde of a table: what its blocks open the year with."""
  return round_ore(sum((-block["rows"][0]["amount"] if block["contra"] else block["rows"][0]["amount"] for block in table["blocks"]), _ZERO))  # type: ignore[misc,operator]


# Why a post can close as the books do and open differently: each is something the register holds that puts an amount in the
# opening balances instead of on a row of the year, or the other way round.
_OPENING_CAUSES = (
  "Vanliga orsaker: en tillgång som kommit in under året (köp, rörelseförvärv, fusion eller omklassificering) har ett tidigare "
  + "anskaffningsdatum än dagen den kom in; redan avskrivet belopp är angivet per ett datum inne i året och postens avskrivningar kan inte "
  + "stämmas av mot bokföringen, så att beloppet helt eller delvis räknas som ingående avskrivningar; en tillgång har flyttats till ett konto i "
  + "en annan post; eller en avyttring är bokförd ett annat år än den är registrerad."
)


@dataclass
class FixedAssetPostTieOut:
  """What the tie of each post to its books found."""

  # Blocking: a post whose figures a user stated does not tie.
  errors: list[str] = field(default_factory=list)
  # A post the register alone fills that closes wrong: replaced by the note-level message when the whole note is off.
  closing_warnings: list[str] = field(default_factory=list)
  # A post the register alone fills that closes right and opens wrong: a finding of its own.
  opening_warnings: list[str] = field(default_factory=list)
  # True when a stated post closes wrong: the same cause as a note-level mismatch, which is then not reported on top.
  closing_blocked: bool = False
  # The posts named above: whatever else is checked on a post presumes it ties.
  untied_posts: set[str] = field(default_factory=set)


def fixed_asset_post_tie_out(
  tables: Iterable[FixedAssetNoteTable],
  stated_posts: AbstractSet[str],
  *,
  booked_opening: Callable[[str], Decimal],
  booked_closing: Callable[[str], Decimal],
) -> FixedAssetPostTieOut:
  """Each post's table against the books of its own balance sheet post, at the end of the year and at its start. A row stated
  on the wrong post leaves the note's total right and both posts wrong, and the iXBRL document tags the figures per post, so a
  post in `stated_posts` (rows stated for the year, or an amount carried from earlier years) that is more than 1 kr from the
  books blocks the document. A post the register alone fills only warns, as the note's total does (a register approximated
  before onboarding can differ by design). `booked_*` is the post's booked value at the start and at the end of the year, less
  what the ledger note discloses.

  The opening balance is compared when the closing ties: a table that closes right and opens wrong shows the year's movements
  wrong by the difference. _OPENING_CAUSES names what the register can hold that does it."""
  result = FixedAssetPostTieOut()
  for table in tables:
    post, carrying = table["post"], table["carrying"]
    if post is None:
      continue
    stated = post in stated_posts
    closing_on_books = booked_closing(post)
    if abs(carrying - closing_on_books) > 1:  # type: ignore[operator]
      result.untied_posts.add(post)
      message = (
        f"Anläggningsnoten för {table['label']}: redovisat värde ({format_pdf_kronor(carrying)} kr) stämmer inte med balansräkningens bokförda "
        + f"värde för posten ({format_pdf_kronor(closing_on_books)} kr)."
      )
      if stated:
        result.closing_blocked = True
        result.errors.append(
          f"{message} Noten har rader som angetts för året eller tidigare år (omräkningsdifferenser eller nedskrivningar som kommit genom "
          + "fusion, försäljning, omklassificering eller omräkning): den måste stämma mot balansräkningen innan årsredovisningen kan låsas. "
          + "Kontrollera att raderna motsvarar det som är bokfört på postens konton."
        )
      else:
        result.closing_warnings.append(
          f"{message} Kontrollera att tillgångarna i anläggningsregistret ligger på postens konton och att årets avskrivningar är bokförda."
        )
      continue
    opening, opening_on_books = fixed_asset_opening_carrying(table), booked_opening(post)
    if abs(opening - opening_on_books) <= 1:
      continue
    result.untied_posts.add(post)
    message = (
      f"Anläggningsnoten för {table['label']}: ingående redovisat värde ({format_pdf_kronor(opening)} kr) stämmer inte med postens bokförda värde "
      + f"vid årets ingång ({format_pdf_kronor(opening_on_books)} kr)."
    )
    if stated:
      result.errors.append(
        f"{message} Noten har rader som angetts för året eller tidigare år: de ingående balanserna måste stämma mot bokföringen innan "
        + f"årsredovisningen kan låsas. Kontrollera de angivna raderna och anläggningsregistret. {_OPENING_CAUSES}"
      )
    else:
      result.opening_warnings.append(f"{message} Årets rader i noten blir då fel med samma belopp. {_OPENING_CAUSES}")
  return result


def align_carrying_with_balance_sheet(
  tables: Iterable[FixedAssetNoteTable], booked_on_post: Callable[[str], Decimal | None], balance_sheet_post: Callable[[str], Decimal | None]
) -> list[FixedAssetNoteTable]:
  """The redovisat värde is the balance sheet post: a table that ties to the post's booked value (the krona
  fixed_asset_post_tie_out allows, on the same unrounded figures) prints the balance sheet's own figure for the post, in whole
  kronor as the balance sheet rounds it, so the note, the balance sheet and both documents show one number. A table that does
  not tie keeps its own figure, which the tie-out reports; so does a post with write-downs the ledger note discloses, whose
  table is not the whole post. `booked_on_post` is what the post's accounts hold at the end of the year, unrounded, None when
  the post is not on the books; `balance_sheet_post` the post as the balance sheet prints it."""
  aligned: list[FixedAssetNoteTable] = []
  for table in tables:
    booked = booked_on_post(table["post"]) if table["post"] else None
    presented = balance_sheet_post(table["post"]) if table["post"] else None
    ties = booked is not None and presented is not None and abs(table["carrying"] - booked) <= 1  # type: ignore[operator]
    aligned.append({**table, "carrying": presented} if ties and presented is not None else table)
  return aligned


def fixed_asset_note_carrying_total(tables: Iterable[FixedAssetNoteTable]) -> Decimal:
  """The note's closing redovisat värde over every table, for the tie to the balance sheet."""
  return round_ore(sum((table["carrying"] for table in tables), _ZERO))  # type: ignore[arg-type,misc]
