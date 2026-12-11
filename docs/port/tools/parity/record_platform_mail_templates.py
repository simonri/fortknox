"""Re-record the platform.api.09 mail template fixture from Accounted (PLAN §6.2): every branch of the attest,
bank-connect, bank-switch, payment-failed, payment-signing and Peppol mails (and platform.api.10's signing
request and signed copy mails, ported early), subject, html and text byte for byte.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_mail_templates.py   # writes the fixture

| Fixture                                       | TS                                                    | Python                                   |
| --------------------------------------------- | ----------------------------------------------------- | ---------------------------------------- |
| platform/mail_templates_api09.expected.json.gz | parity:platform_mail_templates_oracle.ts#render     | api.mailer.<template>_templates          |

`getBranding()` is the parity copy's default (Accounted's), which the Python test stands in with ACCOUNTED_BRANDING.
The inputs are fixed, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import gzip
import itertools
import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/platform/mail_templates_api09.expected.json.gz"

NAMES = ["Möbelfirman AB", "Bolaget & Co <AB>", 'Citat "AB"', "  Kontorsvaror i Norr AB  "]
AMOUNTS = [100, 12500.5, 0.1, 1234567.891, -42.25, 0]
CURRENCIES = ["SEK", "EUR", "USD", "NOK"]
DUES = ["2026-11-05", "2026-02-29", "2026-12-31T23:30:00Z", "not a date"]


def invoices(n: int, offset: int = 0) -> list[dict[str, object]]:
  out: list[dict[str, object]] = []
  for k in range(n):
    i = k + offset
    out.append(
      {
        "supplierName": NAMES[i % len(NAMES)],
        "invoiceNumber": None if i % 3 == 1 else ("" if i % 5 == 4 else f"F-{1000 + i}"),
        "arrivalNumber": 7 + i,
        "total": AMOUNTS[i % len(AMOUNTS)],
        "currency": CURRENCIES[i % len(CURRENCIES)],
        "dueDate": DUES[i % len(DUES)],
      }
    )
  return out


def with_app(data: dict[str, object], app: str | None) -> dict[str, object]:
  return data if app is None else {**data, "appName": app}


def cases() -> list[list[object]]:
  out: list[list[object]] = []
  apps = [None, "Siffra", "Byrån & Co"]
  for kind, n, registered, app in itertools.product(["request", "reminder"], [1, 2, 4], [None, "Kim <Ek>", ""], apps):
    data = {
      "kind": kind,
      "companyName": "Kundbolaget & Co AB",
      "invoices": invoices(n, n),
      "registeredBy": registered,
      "url": 'https://byra.accounted.se/attest/lista/t?a=1&b="2"',
    }
    out.append(["attest_batch", with_app(data, app)])
  for kind, n, reason, app in itertools.product(["overdue", "blocked"], [1, 3], ["registrant", "fallback"], apps):
    data = {
      "kind": kind,
      "companyName": "Kundbolaget <AB>",
      "invoices": invoices(n, 2),
      "url": "https://byra.accounted.se/supplier-invoices?tab=registered&x=1",
      "reason": reason,
    }
    out.append(["attest_notice", with_app(data, app)])
  decisions = [["approved"], ["rejected"], ["approved", "approved"], ["rejected", "rejected"], ["approved", "rejected", "rejected"]]
  comments = [None, "", "Fel belopp <se bilaga> & \"moms\""]
  for pattern, comment, reason, app in itertools.product(decisions, comments, ["registrant", "fallback"], [None, "Siffra"]):
    invs = [{**inv, "decision": d, "comment": comment} for inv, d in zip(invoices(len(pattern), 1), pattern, strict=True)]
    data = {
      "companyName": "Kundbolaget AB",
      "attesterName": "Alex <Attest>",
      "invoices": invs,
      "listUrl": "https://app.accounted.se/supplier-invoices?tab=to-pay",
      "reason": reason,
    }
    out.append(["attest_decision", with_app(data, app)])
  for i, (registered, app) in enumerate(itertools.product([None, "Kim & Co", ""], apps)):
    inv = invoices(1, i)[0]
    data = {
      "companyName": "Kundbolaget & Co AB",
      **inv,
      "registeredBy": registered,
      "approveUrl": "https://app.accounted.se/attest/t?d=approve&x=<1>",
      "rejectUrl": "https://app.accounted.se/attest/t?d=reject",
      "expiresAt": "2026-11-12T08:00:00.000Z",
    }
    out.append(["attest_request", with_app(data, app)])
  for bank, offer, app in itertools.product([None, "Swedbank", "S&B <Bank>", ""], [True, False], apps):
    data = {
      "companyName": "Bolaget & Co AB",
      "requester": "Byrån <Ekonomi>",
      "bankName": bank,
      "inviteUrl": "https://app.accounted.se/koppla/abc?x=1&y=2",
      "offerPayments": offer,
    }
    out.append(["bank_connect_invite", with_app(data, app)])
  bank_sets = [["Swedbank"], ["Swedbank", "SEB"], [" Swedbank ", "SEB", "Nordea"], [], ["  ", "Handelsbanken & Co"]]
  uncovered_sets = [None, [], ["Lunar"], ["Lunar", " ", "Northmill <Bank>"]]
  for kind, banks, days_left, company, byra, uncovered in itertools.product(
    ["announcement", "reminder", "sunset", "uncovered"], bank_sets, [14, 1, 0, -1], ["Bolaget & Co AB", ""], [False, True], uncovered_sets
  ):
    data: dict[str, object] = {
      "kind": kind,
      "bankNames": banks,
      "deadline": "2026-03-31",
      "daysLeft": days_left,
      "switchUrl": "https://app.accounted.se/settings/integrations?connection=1&x=<2>",
      "companyName": company,
      "byraManaged": byra,
    }
    if uncovered is not None:
      data["uncoveredBankNames"] = uncovered
    out.append(["bank_switch", data])
  payment_lines = [
    {
      "payee": "Möbelfirman <AB>",
      "invoiceLabel": "faktura 1042",
      "amount": 12500.5,
      "currency": "SEK",
      "executionDate": "2026-10-17",
      "reason": "Kontot saknar täckning.",
    },
    {"payee": "Hyresvärden & Co", "invoiceLabel": None, "amount": 0.1, "currency": "EUR", "executionDate": "2026-10-18", "reason": 'Banken svarade "AC04".'},
    {"payee": "Elbolaget", "invoiceLabel": "", "amount": 1000, "currency": "SEK", "executionDate": "bad", "reason": "Okänt fel."},
  ]
  for n, company, app in itertools.product([1, 2, 3], ["Bolaget AB", "A\nB & C"], apps):
    data = {"companyName": company, "payments": payment_lines[:n], "paymentsUrl": "https://app.accounted.se/payments?x=1&y=<2>"}
    out.append(["payment_failed", with_app(data, app)])
  only_payee = {**payment_lines[0], "payee": "Rad\r\nbrytning AB "}
  out.append(["payment_failed", {"companyName": "Bolaget AB", "payments": [only_payee], "paymentsUrl": "https://app.accounted.se/payments"}])
  notes = [None, "", "   ", "Leverantörerna för oktober <3", "  Rad ett\nRad två & tre  "]
  expiries = ["2026-10-17T12:05:00.000Z", "2026-01-10T07:30:00.000Z", "2026-03-29T00:59:00.000Z", "2026-12-31T23:00:00.000Z"]
  for (count, total), note, expiry, app in itertools.product([(1, 100), (3, 12500.5), (12, 0.1)], notes, expiries[:2], apps):
    data = {
      "companyName": "Bolaget & Co AB",
      "requester": "Byrån <AB>",
      "orderCount": count,
      "totalAmount": total,
      "currency": "SEK",
      "signingUrl": "https://app.accounted.se/betala/abc?x=1&y=2",
      "expiresAt": expiry,
      "note": note,
    }
    out.append(["payment_signing_request", with_app(data, app)])
  for expiry in expiries[2:]:
    data = {
      "companyName": "AB",
      "requester": "AB",
      "orderCount": 2,
      "totalAmount": 5,
      "currency": "EUR",
      "signingUrl": "https://x",
      "expiresAt": expiry,
      "note": None,
    }
    out.append(["payment_signing_request", data])
  for company, app in itertools.product(["Bolaget & Co <AB>", "Enkel AB"], apps):
    out.append(["peppol_plan_required", with_app({"companyName": company, "billingUrl": "https://app.accounted.se/settings/billing?x=1&y=<2>"}, app)])
  out.extend(signing_cases())
  return out


LOGOS = [
  None,
  {"src": "https://storage.example.test/logos/c/logo-1.png?a=1&b=2", "width": 47, "height": 48},
  {"src": "https://x.test/wide.png", "width": 160, "height": 40},
]


def signing_cases() -> list[list[object]]:
  """platform.api.10's signing mails, ported early: the request (reminder, message, page and signer counts, logo or
  initials, the requester equal to the company) and the signed copy (roles, counts, verify URLs)."""
  out: list[list[object]] = []
  people = [("Anna Andersson", "Arcim Technology AB"), (" arcim technology ab ", "Arcim Technology AB"), ("", "Bolaget & <Co> AB")]
  messages = [None, "", "  Hej!\nSe avtalet & <bilagan>.\r\nMvh  "]
  for (requester, company), message, reminder, (pages, signers), logo, platform in itertools.product(
    people, messages, [False, True], [(None, None), (3, 2), (1, 1), (0, 0)], LOGOS, [None, "Byrån & Co"]
  ):
    data: dict[str, object] = {
      "companyName": company,
      "requester": requester,
      "title": "Hyresavtal\n2026 & <bilaga>",
      "signingUrl": "https://app.accounted.se/signera/tok?x=1&y=<2>",
      "expiresAt": "2026-11-05T08:18:00.000Z",
      "message": message,
      "reminder": reminder,
      "pageCount": pages,
      "signerCount": signers,
      "logo": logo,
    }
    if platform is not None:
      data["platformName"] = platform
    out.append(["signing_request", data])
  for expires in ["2026-03-29T00:59:00.000Z", "2026-03-29T01:00:00.000Z", "2026-10-25T00:30:00.000Z", "2026-12-31T23:00:00.000Z"]:
    out.append(["signing_request", {"companyName": "AB", "requester": "AB", "title": "T", "signingUrl": "https://x", "expiresAt": expires}])
  signer_sets = [
    [{"name": "Anna Andersson", "role": "VD", "signedAt": "2026-10-17T12:05:00.000Z"}],
    [{"name": "Anna <A>", "role": None, "signedAt": "2026-01-02T23:30:00.000Z"}, {"name": "Karin", "role": "", "signedAt": "2026-07-01T06:00:00.000Z"}],
  ]
  for signers, pages, verify, logo, company in itertools.product(
    signer_sets, [None, 2, 1], ["https://app.accounted.se/verifiera/", "http://x.test/v?a=1&b=2", "app.test/v"], LOGOS[:2], ["Bolaget AB", " Fisk & <Co> "]
  ):
    data = {
      "companyName": company,
      "title": "Hyresavtal\r\n& <bilaga>",
      "completedAt": "2026-10-17T12:05:00.000Z",
      "signers": signers,
      "pageCount": pages,
      "verifyUrl": verify,
      "logo": logo,
      "platformName": "Accounted",
    }
    out.append(["signing_completed", data])
  return out


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "inputs.json"
    inputs.write_text(json.dumps({"cases": [{"args": c} for c in cases()]}))
    subprocess.run(["node", str(RUN), "parity:platform_mail_templates_oracle.ts", "render", str(inputs), "--out", str(OUT)], check=True)
  print(f"{OUT}: {len(json.loads(gzip.decompress(OUT.read_bytes()))['cases'])} cases")


if __name__ == "__main__":
  main()
