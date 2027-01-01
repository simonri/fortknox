"""The language the assistant answers in: the one the user's app renders in (port of src/lib/agent/reply-language.ts). The rule
lives here once and every assistant surface picks it from the user's locale; the prompts themselves stay Swedish, and statutory
terms keep their Swedish names with a short English gloss."""

from typing import Final

from api.agent.ask.errors import Locale

_ENGLISH: Final = (
  "Du svarar alltid på engelska: användaren kör appen på engelska. Det gäller även när instruktionerna, verktygssvaren, "
  + "underlagen eller tidigare meddelanden i konversationen är på svenska eller ber om svenska, och mallar och exempel i "
  + "instruktionerna skriver du också på engelska. Svenska facktermer som står på myndigheternas blanketter och i appens "
  + "bokföringsvyer (moms, verifikation, F-skatt, momsdeklaration, BAS-kontonamn) behåller du på svenska, med en kort engelsk "
  + 'förklaring första gången du använder dem, t.ex. "momsdeklaration (VAT return)".'
)


def reply_language_rule(locale: Locale | None = None) -> str:
  return _ENGLISH if locale == "en" else "Du svarar alltid på svenska."
