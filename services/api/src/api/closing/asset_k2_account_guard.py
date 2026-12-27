"""K2 framework gate for the asset register (src/lib/bokslut/assets/k2-account-guard.ts).

The BAS chart marks every account a K2 company may not use with the k2_excluded flag ("Ej K2"). The gate asks the BAS
reference instead of hardcoding number ranges: any account whose flag is set requires the K3 framework.

Those accounts are excluded for DIFFERENT reasons, so the rejection names the rule that actually applies:

- Kontogrupp 10 (immateriella anläggningstillgångar), 1010-1019 and 1081: the egenupparbetade immateriella tillgångar
  that K2 forbids capitalising (BFNAR 2016:10 punkt 10.4), so the message cites that rule.
- Everything else on the list (uppskjuten skatt, verkligt värde, säkringsredovisning, ...) is excluded for unrelated
  reasons and gets a generic message; punkt 10.4 on a deferred-tax account would be a factually wrong legal claim.

The messages never assert which framework the company applies, and never propose switching regelverk as the remedy: that
rewrites the whole årsredovisning and is no fix for one misdirected account. The remedy is the lawful account: an ACQUIRED
intangible belongs on 1090, which K2 permits.

The K2 framing only holds for an entity that prepares an ÅRSREDOVISNING. companies.accounting_framework defaults to
'k2', so an enskild firma trips this gate too, and BFNAR 2016:10 is not its regelverk: its wording states what the BAS
chart marks and what the asset register does. An unknown entity gets the same neutral wording: it may not be handed a
legal citation on a guess.
"""

from collections.abc import Sequence

from api.accounts.bas_reference import get_bas_reference
from api.accounts.bas_types import BASReferenceAccount
from api.companies.entity_type import prepares_arsredovisning


def _is_egenupparbetad_immateriell(account: BASReferenceAccount) -> bool:
  """Group 10 and Ej K2 is exactly the egenupparbetade set (1010, 1011, 1012, 1018, 1019, 1081): read off the chart, so
  a flag change there moves the boundary with it."""
  return account["k2_excluded"] and account["account_class"] == 1 and account["account_group"] == "10"


def find_k2_excluded_account(account_numbers: Sequence[str | None]) -> BASReferenceAccount | None:
  """The first account the BAS reference flags Ej K2, None when all are allowed under K2. An unknown number is allowed:
  the range checks and the chart own that concern."""
  for account_number in account_numbers:
    if not account_number:
      continue
    reference = get_bas_reference(account_number)
    if reference is not None and reference["k2_excluded"]:
      return reference
  return None


def k2_excluded_account_messages(account: BASReferenceAccount, entity_type: str | None = None) -> dict[str, str]:
  """{message_sv, message_en} of the K2_EXCLUDED_ACCOUNT rejection. The legal citation depends on what triggered the
  gate and on the entity preparing an årsredovisning (see the module docstring)."""
  label = f"{account['account_number']} ({account['account_name']})"
  prepares = prepares_arsredovisning(entity_type) if entity_type else False  # type: ignore[arg-type]

  if _is_egenupparbetad_immateriell(account):
    if not prepares:
      return {
        "message_sv": f"Konto {label} är i BAS-kontoplanen reserverat för egenupparbetade "
        + "utvecklingsutgifter och markerat Ej K2: anläggningsregistret tar inte emot det. "
        + "En förvärvad immateriell tillgång bokförs på 1090 "
        + "(Övriga immateriella anläggningstillgångar).",
        "message_en": f"Account {label} is reserved in the BAS chart of accounts for internally generated "
        + "development expenditure and marked Ej K2: the asset register does not accept it. "
        + "An acquired intangible asset belongs on 1090 "
        + "(Övriga immateriella anläggningstillgångar).",
      }
    return {
      "message_sv": f"Konto {label} är reserverat för egenupparbetade utvecklingsutgifter, som bara får "
      + "aktiveras enligt K3 (BFNAR 2016:10 punkt 10.4). En förvärvad immateriell tillgång "
      + "bokförs på 1090 (Övriga immateriella anläggningstillgångar).",
      "message_en": f"Account {label} is reserved for internally generated development expenditure, which "
      + "may only be capitalized under K3 (BFNAR 2016:10 paragraph 10.4). An acquired "
      + "intangible asset belongs on 1090 (Övriga immateriella anläggningstillgångar).",
    }

  if not prepares:
    return {
      "message_sv": f"Konto {label} är markerat Ej K2 i BAS-kontoplanen: anläggningsregistret tar inte emot det. Välj ett annat konto för tillgången.",
      "message_en": f"Account {label} is marked Ej K2 in the BAS chart of accounts: the asset register "
      + "does not accept it. Choose a different account for the asset.",
    }

  return {
    "message_sv": f"Konto {label} är markerat Ej K2 i BAS-kontoplanen och förutsätter K3.",
    "message_en": f"Account {label} is marked Ej K2 in the BAS chart of accounts and presumes the K3 framework.",
  }
