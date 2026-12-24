# ruff: noqa: E501 - the texts are kept on one line each, as in the catalog
"""The bank_payments texts failed_payment_reason_text reads, in Swedish, for the mail about a failed payment (order_outcome_notify):
Accounted's server read them from messages/sv.json, which the API image does not carry. A copy of apps/web/src/messages/sv.json,
held to it by tests/banking/test_payments_order_outcome_notify.py."""

from collections.abc import Mapping

BANK_PAYMENTS_SV: dict[str, str] = {
  "provider_EXECUTION_DATE_INVALID": "Banken tar emot betalningsdagar från nästa bankdag och upp till tolv månader fram. Välj ett senare datum.",
  "provider_EXECUTION_DATE_INVALID_PAST": "Betalningsdagen har passerat. Välj ett senare datum.",
  "provider_OCR_REF_INVALID": "Mottagaren godtar inte OCR-numret. Kontrollera det mot fakturan, rätta det på leverantörsfakturan och försök igen.",
  "provider_PAYEE_ACCOUNT_INVALID": "Mottagarens konto godtas inte av banken.",
  "provider_AMOUNT_INVALID": "Beloppet godtas inte av banken.",
  "provider_PAYMENT_REFUSED": "Banken avvisade betalningen.",
  "provider_CONNECTOR_BANK_THROTTLED": "Banken är upptagen, försök om en stund.",
  "provider_CONNECTOR_QUOTA_EXCEEDED": "Anslutningsnyckelns bankbetalningar för månaden är slut. Kontakta support@fortknox.example om du behöver fler.",
  "provider_CONNECTOR_NOT_OWNED": "Anslutningsnyckeln gäller inte det här bolaget eller den här betalningen. Kontakta support@fortknox.example för att lägga till bolaget.",
  "provider_FUNDS_NOT_AVAILABLE": "Betalningen kunde inte genomföras: otillräckliga medel på kontot.",
  "provider_CREDITOR_ACCOUNT_INVALID": "Betalningen misslyckades: ogiltigt mottagarkonto. Kontrollera mottagarens kontouppgifter.",
  "provider_DEBTOR_ACCOUNT_INVALID": "Betalningen misslyckades: ogiltigt avsändarkonto. Kontrollera kontot du betalar från.",
  "provider_DAILY_PAYMENT_LIMIT_EXCEEDED": "Den dagliga betalningsgränsen har överskridits. Ändra gränsen i internetbanken.",
  "provider_PSU_ACCOUNT_LIMIT_EXCEEDED": "Användaren har överskridit sin betalningsgräns. Ändra gränsen för användaren i internetbanken.",
  "provider_AMOUNT_LIMITATION_CONTROL_FAILED": "Beloppsgränsen har överskridits. Ändra den dagliga betalningsgränsen i internetbanken.",
  "provider_OCR_REF_REQUIRED": "Mottagaren tar bara emot betalningar med OCR-nummer. Lägg in OCR-numret från fakturan på leverantörsfakturan och försök igen.",
  "provider_PAYMENT_DUPLICATES_EXISTS": "Betalningen misslyckades: banken har redan en likadan betalning (dubblett).",
  "provider_PAYMENT_PRODUCT_AGREEMENT_MISSING": "Nödvändigt avtal för att genomföra betalningen saknas. Kontrollera i internetbanken att betalningstjänsten är aktiv.",
  "provider_PAYMENT_PSU_CANCELLED": "Betalningen avbröts i banken.",
  "provider_PAYMENT_EXECUTION_ERROR": "Betalningen gick fel hos banken. Kontakta banken.",
  "provider_TPP_KYC_INVALID": "Företaget behöver verifieras (KYC) hos betalningsleverantören innan betalningar kan göras.",
  "provider_KYC_INVALID": "Banken behöver uppdaterad kundkännedom (KYC). Fyll i uppgifterna i internetbanken.",
  "provider_PSU_RIGHTS_MISSING": "Användaren saknar behörighet att betala från kontot. Ändra behörigheterna i internetbanken.",
  "provider_PSU_AUTHORISER_ID_MISSING": "Nordea Corporate Netbank behöver ert inloggnings-ID. Fyll i det och försök igen.",
  "provider_PSU_CREDENTIALS_INVALID": "Det valda avtalet i banken stämmer inte med företagets organisationsnummer. Kontrollera användaren i internetbanken.",
  "provider_PSU_OPEN_BANKING_RIGHTS_MISSING": "Behörighet saknas för Open Banking. Lägg till tredjepartstjänster (API/Open Banking) i internetbanken.",
  "provider_BANK_AGREEMENT_MISSING": "Avtal med internetbanken saknas. Logga in i internetbanken och kontrollera kontots inställningar.",
  "provider_BANKID_NOT_ACTIVATED": "BankID är inte aktiverat för banken. Logga in i internetbanken med Mobilt BankID först.",
  "provider_BANKID_EXTENDED_USE_REQUIRED": "För att lägga till en ny mottagare behöver Mobilt BankID för utökad användning aktiveras hos banken.",
  "provider_PSU_ACCOUNT_MISSING": "Banken hittade inga konton för företaget med den här inloggningen. Välj rätt bank eller bankkontor, och kontrollera att du har tillgång till företagets konton.",
  "provider_PSU_ACCOUNT_MULTIPLE_AFFILIATED_BANKS": "Användaren har konton i flera anslutna banker. Koppla kontot på nytt och välj rätt bank.",
  "provider_SIGNING_SESSION_EXPIRED": "Signeringssessionen gick ut: du har cirka 30 sekunder att signera. Försök igen.",
  "provider_SIGNING_SESSION_ONGOING": "En annan signeringssession pågår redan. Vänta en stund och försök igen.",
  "provider_SIGNING_SESSION_PSU_CANCELLED": "Signeringen avbröts. Försök igen utan att avbryta.",
  "provider_SIGNING_UNSUCCESSFUL": "Signeringen misslyckades. Försök igen.",
  "provider_SCA_REDIRECT_UNSUPPORTED": "Banken kräver signering på sin egen sida för den här betalningen.",
  "provider_BASKET_PAYMENT_PRODUCT_NOT_SUPPORTED": "Betalningsprodukten stöds inte i en samlad signering. Signera betalningen för sig.",
  "provider_BASKET_PAYMENTS_PARTIALLY_REJECTED": "En eller flera betalningar i signeringen misslyckades. Kontrollera varje betalning för sig.",
  "failed_reason_rejected": "Banken avvisade betalningen.",
  "failed_reason_failed": "Banken tog inte emot betalningen.",
  "failed_reason_code": "{reason} Bankens kod: {code}.",
}


class SwedishBankPaymentsTexts:
  """swedishBankPaymentsTexts: the BankPaymentsTranslator over those texts, whatever language anyone's screen is in."""

  def __call__(self, key: str, values: Mapping[str, str] | None = None) -> str:
    return BANK_PAYMENTS_SV[key].format_map(values or {})

  def has(self, key: str) -> bool:
    return key in BANK_PAYMENTS_SV
