"""BAS-to-SRU account mappings for INK2R (räkenskapsschema). Port of src/lib/reports/ink2/account-mappings.ts.

Ranges follow the official BAS kopplingstabell (official_ink2r_coupling.json, bas.se INK2_P1_intervall-241119.xlsx); a
test pins every 4-digit number to it. Extensions beyond the official file are commented on the post.

Pure data: this module is shared by the INK2 engine (filing) and by api.accounts.sru_mapping (the sru_code shown in the
chart of accounts, seeded on new accounts and written to SIE #SRU), so the two can never disagree about which field an
account lands in.
"""

from dataclasses import dataclass
from typing import Literal

INK2Section = Literal["assets", "equity_liabilities", "income_statement"]
NormalBalance = Literal["debit", "credit", "net"]


@dataclass(frozen=True, slots=True)
class AccountRange:
  start: str
  end: str
  exclude: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class INK2AccountMapping:
  sru_code: str
  description: str
  section: INK2Section
  normal_balance: NormalBalance
  account_ranges: tuple[AccountRange, ...]


# Source: bas.se/kontoplaner/sru/ (stable since 2017).
INK2R_ACCOUNT_MAPPINGS: tuple[INK2AccountMapping, ...] = (
  # ---- Balance sheet: Assets ----
  INK2AccountMapping(
    "7201", "Koncessioner, patent, licenser, varumärken, goodwill", "assets", "debit", (AccountRange("1000", "1087"), AccountRange("1089", "1099"))
  ),
  INK2AccountMapping("7202", "Förskott immateriella anläggningstillgångar", "assets", "debit", (AccountRange("1088", "1088"),)),
  INK2AccountMapping(
    "7214", "Byggnader och mark", "assets", "debit", (AccountRange("1100", "1119"), AccountRange("1130", "1179"), AccountRange("1190", "1199"))
  ),
  INK2AccountMapping("7215", "Maskiner, inventarier, övriga materiella", "assets", "debit", (AccountRange("1200", "1279"), AccountRange("1290", "1299"))),
  INK2AccountMapping("7216", "Förbättringsutgifter på annans fastighet", "assets", "debit", (AccountRange("1120", "1129"),)),
  INK2AccountMapping("7217", "Pågående nyanläggningar, förskott materiella", "assets", "debit", (AccountRange("1180", "1189"), AccountRange("1280", "1289"))),
  # 1310 (group account) and 1317/1318 (foreign subsidiaries, nedskrivningar)
  # belong to the same post; they were dropped from the form until 2026-09.
  INK2AccountMapping("7230", "Andelar i koncernföretag", "assets", "debit", (AccountRange("1310", "1319"),)),
  INK2AccountMapping("7231", "Andelar i intresseföretag", "assets", "debit", (AccountRange("1330", "1335"), AccountRange("1338", "1339"))),
  INK2AccountMapping(
    "7233", "Ägarintressen övriga företag + långfristiga värdepapper", "assets", "debit", (AccountRange("1336", "1337"), AccountRange("1350", "1359"))
  ),
  INK2AccountMapping(
    "7232", "Fordringar koncern/intresse", "assets", "debit", (AccountRange("1320", "1329"), AccountRange("1340", "1345"), AccountRange("1348", "1349"))
  ),
  INK2AccountMapping("7234", "Lån till delägare eller närstående", "assets", "debit", (AccountRange("1360", "1369"),)),
  INK2AccountMapping("7235", "Övriga långfristiga fordringar", "assets", "debit", (AccountRange("1346", "1347"), AccountRange("1370", "1389"))),
  # 1420-1429 (tillsatsmaterial och förnödenheter) is the same K2 post as
  # 1410-1419 (råvaror); it was dropped from the form until 2026-09.
  INK2AccountMapping("7241", "Råvaror och förnödenheter", "assets", "debit", (AccountRange("1410", "1429"),)),
  INK2AccountMapping("7242", "Varor under tillverkning", "assets", "debit", (AccountRange("1440", "1449"),)),
  INK2AccountMapping("7243", "Färdiga varor och handelsvaror", "assets", "debit", (AccountRange("1450", "1469"),)),
  INK2AccountMapping("7244", "Övriga lagertillgångar", "assets", "debit", (AccountRange("1490", "1499"),)),
  INK2AccountMapping("7245", "Pågående arbeten för annans räkning", "assets", "debit", (AccountRange("1470", "1479"),)),
  INK2AccountMapping("7246", "Förskott till leverantörer", "assets", "debit", (AccountRange("1480", "1489"),)),
  INK2AccountMapping("7251", "Kundfordringar", "assets", "debit", (AccountRange("1510", "1559"), AccountRange("1580", "1589"))),
  # 1670 (group account) is not on the official table; kept with its 167x children.
  INK2AccountMapping(
    "7252",
    "Fordringar koncern/intresse (kortfristiga)",
    "assets",
    "debit",
    (AccountRange("1560", "1572"), AccountRange("1574", "1579"), AccountRange("1660", "1672"), AccountRange("1674", "1679")),
  ),
  INK2AccountMapping(
    "7261",
    "Övriga fordringar",
    "assets",
    "debit",
    (AccountRange("1573", "1573"), AccountRange("1610", "1619"), AccountRange("1630", "1659"), AccountRange("1673", "1673"), AccountRange("1680", "1699")),
  ),
  INK2AccountMapping("7262", "Upparbetad men ej fakturerad intäkt", "assets", "debit", (AccountRange("1620", "1629"),)),
  INK2AccountMapping("7263", "Förutbetalda kostnader och upplupna intäkter", "assets", "debit", (AccountRange("1700", "1799"),)),
  INK2AccountMapping("7270", "Andelar i koncernföretag (kortfristiga)", "assets", "debit", (AccountRange("1860", "1869"),)),
  INK2AccountMapping("7271", "Övriga kortfristiga placeringar", "assets", "debit", (AccountRange("1800", "1859"), AccountRange("1870", "1899"))),
  INK2AccountMapping("7281", "Kassa, bank och redovisningsmedel", "assets", "debit", (AccountRange("1900", "1999"),)),
  # ---- Balance sheet: Equity & Liabilities ----
  # 2010-2079 (enskild firma / handelsbolag equity) are not on the aktiebolag table; kept so mixed charts still classify.
  INK2AccountMapping("7301", "Bundet eget kapital", "equity_liabilities", "credit", (AccountRange("2010", "2089"),)),
  INK2AccountMapping("7302", "Fritt eget kapital", "equity_liabilities", "credit", (AccountRange("2090", "2099"),)),
  INK2AccountMapping("7321", "Periodiseringsfonder", "equity_liabilities", "credit", (AccountRange("2110", "2139"),)),
  INK2AccountMapping("7322", "Ackumulerade överavskrivningar", "equity_liabilities", "credit", (AccountRange("2150", "2159"),)),
  INK2AccountMapping("7323", "Övriga obeskattade reserver", "equity_liabilities", "credit", (AccountRange("2160", "2199"),)),
  INK2AccountMapping("7331", "Pensionsavsättningar tryggandelagen", "equity_liabilities", "credit", (AccountRange("2210", "2219"),)),
  INK2AccountMapping("7332", "Övriga pensionsavsättningar", "equity_liabilities", "credit", (AccountRange("2230", "2239"),)),
  INK2AccountMapping("7333", "Övriga avsättningar", "equity_liabilities", "credit", (AccountRange("2220", "2229"), AccountRange("2240", "2299"))),
  INK2AccountMapping("7350", "Obligationslån", "equity_liabilities", "credit", (AccountRange("2310", "2329"),)),
  INK2AccountMapping("7351", "Checkräkningskredit (långfristig)", "equity_liabilities", "credit", (AccountRange("2330", "2339"),)),
  INK2AccountMapping("7352", "Övriga skulder kreditinstitut (långfristiga)", "equity_liabilities", "credit", (AccountRange("2340", "2359"),)),
  INK2AccountMapping(
    "7353", "Skulder koncern/intresse (långfristiga)", "equity_liabilities", "credit", (AccountRange("2360", "2372"), AccountRange("2374", "2379"))
  ),
  INK2AccountMapping("7354", "Övriga skulder (långfristiga)", "equity_liabilities", "credit", (AccountRange("2373", "2373"), AccountRange("2380", "2399"))),
  INK2AccountMapping("7360", "Checkräkningskredit (kortfristig)", "equity_liabilities", "credit", (AccountRange("2480", "2489"),)),
  INK2AccountMapping("7361", "Övriga skulder kreditinstitut (kortfristiga)", "equity_liabilities", "credit", (AccountRange("2410", "2419"),)),
  INK2AccountMapping("7362", "Förskott från kunder", "equity_liabilities", "credit", (AccountRange("2420", "2429"),)),
  INK2AccountMapping("7363", "Pågående arbeten (skuldsida)", "equity_liabilities", "credit", (AccountRange("2430", "2439"),)),
  INK2AccountMapping("7364", "Fakturerad men ej upparbetad intäkt", "equity_liabilities", "credit", (AccountRange("2450", "2459"),)),
  INK2AccountMapping("7365", "Leverantörsskulder", "equity_liabilities", "credit", (AccountRange("2440", "2449"),)),
  INK2AccountMapping("7366", "Växelskulder", "equity_liabilities", "credit", (AccountRange("2492", "2492"),)),
  # 2473 and 2860-2873 (skulder till koncern-/intresseföretag) are not on the official table; kept with their siblings.
  INK2AccountMapping(
    "7367", "Skulder koncern/intresse (kortfristiga)", "equity_liabilities", "credit", (AccountRange("2460", "2479"), AccountRange("2860", "2879"))
  ),
  INK2AccountMapping(
    "7369",
    "Övriga skulder (kortfristiga)",
    "equity_liabilities",
    "credit",
    (AccountRange("2490", "2491"), AccountRange("2493", "2499"), AccountRange("2600", "2859"), AccountRange("2880", "2899")),
  ),
  INK2AccountMapping("7368", "Skatteskulder", "equity_liabilities", "credit", (AccountRange("2500", "2599"),)),
  INK2AccountMapping("7370", "Upplupna kostnader och förutbetalda intäkter", "equity_liabilities", "credit", (AccountRange("2900", "2999"),)),
  # ---- Income statement ----
  INK2AccountMapping("7410", "Nettoomsättning", "income_statement", "credit", (AccountRange("3000", "3799"),)),
  INK2AccountMapping("7412", "Aktiverat arbete för egen räkning", "income_statement", "credit", (AccountRange("3800", "3899"),)),
  INK2AccountMapping("7413", "Övriga rörelseintäkter", "income_statement", "credit", (AccountRange("3900", "3999"),)),
  INK2AccountMapping(
    "7411",
    "Förändring av lager",
    "income_statement",
    "net",
    (AccountRange("4900", "4909"), AccountRange("4930", "4959"), AccountRange("4970", "4979"), AccountRange("4990", "4999")),
  ),
  # 48xx (fri kontogrupp) is not on the official table; kept as råvaror. 40xx-47xx is listed under both 7511 and 7512: the split (46xx = handelsvaror) is ours.
  INK2AccountMapping(
    "7511", "Råvaror och förnödenheter", "income_statement", "debit", (AccountRange("4000", "4599"), AccountRange("4700", "4899"), AccountRange("4910", "4920"))
  ),
  # Official: 40xx-47xx (shared with 7511), 496x, 498x. 46xx is our split.
  INK2AccountMapping(
    "7512", "Handelsvaror", "income_statement", "debit", (AccountRange("4600", "4699"), AccountRange("4960", "4969"), AccountRange("4980", "4989"))
  ),
  # CRITICAL: BAS 5000-6999 ALL map to SRU 7513
  INK2AccountMapping("7513", "Övriga externa kostnader", "income_statement", "debit", (AccountRange("5000", "6999"),)),
  INK2AccountMapping("7514", "Personalkostnader", "income_statement", "debit", (AccountRange("7000", "7699"),)),
  # Official BAS kopplingstabell for INK2R 3.9: 7700-7739, 7750-7789,
  # 7800-7899 (nedskrivningar of anläggningstillgångar + återföringar);
  # only 774x/779x belong on 3.10. Mirrors K2_RR_MAPPINGS in
  # the iXBRL K2 mapper.
  INK2AccountMapping(
    "7515",
    "Av- och nedskrivningar materiella/immateriella",
    "income_statement",
    "debit",
    (AccountRange("7700", "7739"), AccountRange("7750", "7789"), AccountRange("7800", "7899")),
  ),
  INK2AccountMapping("7516", "Nedskrivningar omsättningstillgångar", "income_statement", "debit", (AccountRange("7740", "7749"), AccountRange("7790", "7799"))),
  INK2AccountMapping("7517", "Övriga rörelsekostnader", "income_statement", "debit", (AccountRange("7900", "7999"),)),
  INK2AccountMapping("7414", "Resultat från andelar i koncernföretag", "income_statement", "net", (AccountRange("8000", "8069"), AccountRange("8090", "8099"))),
  INK2AccountMapping(
    "7415",
    "Resultat från andelar i intresseföretag",
    "income_statement",
    "net",
    (
      AccountRange("8100", "8112"),
      AccountRange("8114", "8117"),
      AccountRange("8119", "8122"),
      AccountRange("8124", "8132"),
      AccountRange("8134", "8169"),
      AccountRange("8190", "8199"),
    ),
  ),
  INK2AccountMapping(
    "7423",
    "Resultat från övriga företag med ägarintresse",
    "income_statement",
    "net",
    (AccountRange("8113", "8113"), AccountRange("8118", "8118"), AccountRange("8123", "8123"), AccountRange("8133", "8133")),
  ),
  INK2AccountMapping(
    "7416", "Resultat från övriga finansiella anläggningstillgångar", "income_statement", "net", (AccountRange("8200", "8269"), AccountRange("8290", "8299"))
  ),
  INK2AccountMapping("7417", "Övriga ränteintäkter och liknande", "income_statement", "credit", (AccountRange("8300", "8369"), AccountRange("8390", "8399"))),
  INK2AccountMapping("7522", "Räntekostnader och liknande", "income_statement", "debit", (AccountRange("8400", "8499"),)),
  INK2AccountMapping(
    "7521",
    "Nedskrivningar finansiella anläggningstillgångar",
    "income_statement",
    "debit",
    (AccountRange("8070", "8089"), AccountRange("8170", "8189"), AccountRange("8270", "8289"), AccountRange("8370", "8389")),
  ),
  # Bokslutsdispositioner: account numbers per BAS 2020 (verified against
  # api.accounts.bas_data).
  INK2AccountMapping("7525", "Avsättning till periodiseringsfond", "income_statement", "debit", (AccountRange("8811", "8811"),)),
  # 8810 (group account) goes to 7420 when the net is a credit and to 7525 when it is a debit; see the twin handling in engine.py.
  INK2AccountMapping("7420", "Återföring av periodiseringsfond", "income_statement", "credit", (AccountRange("8810", "8810"), AccountRange("8819", "8819"))),
  INK2AccountMapping("7419", "Mottagna koncernbidrag", "income_statement", "credit", (AccountRange("8820", "8829"),)),
  INK2AccountMapping("7524", "Lämnade koncernbidrag", "income_statement", "debit", (AccountRange("8830", "8839"),)),
  # 8850 = grupp, 8851-8853 = per kategori (immateriella, byggnader, M&I)
  INK2AccountMapping("7421", "Förändring av överavskrivningar", "income_statement", "net", (AccountRange("8850", "8859"),)),
  # 8840 = Lämnade gottgörelser, 8860-8899 = övriga
  # 884x (lämnade gottgörelser) is listed only on the negative twin 7527; it sits here and the twin handling moves a debit net there.
  INK2AccountMapping("7422", "Övriga bokslutsdispositioner", "income_statement", "net", (AccountRange("8840", "8849"), AccountRange("8860", "8899"))),
  INK2AccountMapping("7528", "Skatt på årets resultat", "income_statement", "debit", (AccountRange("8900", "8989"),)),
  # 7450/7550 (årets resultat vinst/förlust) are calculated, not mapped from accounts
)


def is_account_in_mapping(account_number: str, mapping: INK2AccountMapping) -> bool:
  """The account number falls within one of the mapping's ranges and is not one of that range's exclusions."""
  return any(r.start <= account_number <= r.end and account_number not in r.exclude for r in mapping.account_ranges)
