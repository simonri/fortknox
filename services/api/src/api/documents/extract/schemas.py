"""Extraction schemas, version 1 (port of src/lib/documents/extract/schemas.ts).
One schema per document type, a small generic one for `other`. Every field is grounded: the model returns the
value, the page it read it from and a short verbatim quote; the reading layer's word boxes turn the quote into a
region. Kinds drive normalisation, comparison and checks.

text is a short name or identifier, compared ignoring case and punctuation. prose is descriptive text that two
readings never word alike; they agree when both found it. An enum has no "unknown" option: null means the document
does not say.

The definitions are the TS objects as they are (camelCase `schemaType`), so the extraction route serves them as JSON
unchanged. SCHEMAS is pinned to the TS value by tests/parity/documents/extract_schemas.
"""

from typing import Any, Literal, NotRequired, TypedDict

from api.documents.due_date_labels import DUE_DATE_RULE

type FieldKind = Literal["text", "prose", "amount", "date", "orgnr", "int", "percent", "enum"]


class FieldDef(TypedDict):
  name: str
  kind: FieldKind
  description: str
  required: NotRequired[bool]
  # For enum kinds.
  options: NotRequired[list[str]]


class ExtractionSchemaDef(TypedDict):
  schemaType: str
  version: int
  # What the reader is looking at, in one phrase, for the prompt.
  subject: str
  fields: list[FieldDef]
  # Words that mark the pages worth sending for long documents.
  keywords: list[str]


def _field(name: str, kind: FieldKind, description: str, *, options: list[str] | None = None, required: bool | None = None) -> FieldDef:
  """One field as the TS literal wrote it: `required` and `options` only where the literal had them."""
  f: FieldDef = {"name": name, "kind": kind, "description": description}
  if required is not None:
    f["required"] = required
  if options is not None:
    f["options"] = options
  return f


def _party(prefix: str, label: str) -> list[FieldDef]:
  return [
    _field(f"{prefix}_name", "text", f"Name of the {label}.", required=True),
    _field(f"{prefix}_org_number", "orgnr", f"Swedish organisation number of the {label}, if printed."),
  ]


SCHEMAS: dict[str, ExtractionSchemaDef] = {
  "agreement.rental": {
    "schemaType": "agreement.rental",
    "version": 1,
    "subject": "a rental contract for premises (hyresavtal lokal)",
    "keywords": ["hyra", "hyran", "uppsägning", "avtalstid", "index", "deposition", "säkerhet", "underskrift"],
    "fields": [
      *_party("landlord", "landlord (hyresvärd)"),
      _field("premises_address", "text", "Address or designation of the premises."),
      _field("monthly_rent", "amount", "Rent per month excluding VAT, as a number.", required=True),
      _field("rent_currency", "text", "Currency of the rent, ISO code (SEK if kronor)."),
      _field("rent_includes_vat", "enum", "Whether the stated rent includes VAT.", options=["yes", "no"]),
      _field("starts_on", "date", "Start of the contract term, YYYY-MM-DD.", required=True),
      _field("ends_on", "date", "End of the current term, YYYY-MM-DD."),
      _field("notice_months", "int", "Notice period in months."),
      _field("renewal_terms", "prose", "How the contract renews if not terminated (e.g. 3 years at a time)."),
      _field("deposit_amount", "amount", "Deposit or bank guarantee amount."),
      _field("index_clause", "prose", "Indexation clause (e.g. KPI October)."),
      _field("signed_on", "date", "Date of the last signature, YYYY-MM-DD."),
    ],
  },
  "agreement.lease": {
    "schemaType": "agreement.lease",
    "version": 1,
    "subject": "a leasing contract for equipment or a vehicle",
    "keywords": ["leasing", "leasingavgift", "restvärde", "löptid", "objekt", "ränta", "underskrift"],
    "fields": [
      *_party("lessor", "lessor (leasegivare)"),
      _field("object_description", "prose", "The leased object, including registration number if a vehicle.", required=True),
      _field("monthly_fee", "amount", "Leasing fee per month excluding VAT.", required=True),
      _field("currency", "text", "Currency, ISO code."),
      _field("term_months", "int", "Term in months."),
      _field("starts_on", "date", "Start date, YYYY-MM-DD."),
      _field("ends_on", "date", "End date, YYYY-MM-DD."),
      _field("residual_value", "amount", "Residual value at the end of the term."),
      _field("first_payment", "amount", "Initial or extra first payment."),
      _field("interest_rate", "percent", "Interest rate in percent, if stated."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.loan": {
    "schemaType": "agreement.loan",
    "version": 1,
    "subject": "a loan, credit or convertible loan agreement or promissory note (skuldebrev)",
    "keywords": ["lån", "kredit", "ränta", "amortering", "förfall", "säkerhet", "pant", "borgen", "konvertering", "skuldebrev", "underskrift"],
    "fields": [
      *_party("lender", "lender (långivare)"),
      _field("principal", "amount", "Principal amount of the loan.", required=True),
      _field("currency", "text", "Currency, ISO code."),
      _field("interest_rate", "percent", "Annual interest rate in percent."),
      _field("interest_terms", "prose", "How interest is set and paid (fixed, base rate plus margin, compounded, monthly)."),
      _field("term_months", "int", "Term in months."),
      _field("disbursed_on", "date", "Disbursement or agreement date, YYYY-MM-DD."),
      _field("maturity_on", "date", "Final repayment date, YYYY-MM-DD."),
      _field("amortisation_free_months", "int", "Number of amortisation-free months at the start."),
      _field("instalment_amount", "amount", "Regular amortisation instalment amount."),
      _field("instalment_frequency", "prose", "How often instalments fall due."),
      _field("security", "prose", "Security, pledges or guarantees."),
      _field("conversion_terms", "prose", "Conversion terms for a convertible loan (trigger, discount, cap)."),
      _field("loan_number", "text", "Loan or credit number, if printed."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.subscription": {
    "schemaType": "agreement.subscription",
    "version": 1,
    "subject": "subscription or service terms the company is bound by",
    "keywords": ["abonnemang", "prenumeration", "avgift", "uppsägning", "bindningstid", "förnyelse", "pris"],
    "fields": [
      *_party("provider", "provider"),
      _field("service_description", "prose", "What is subscribed to.", required=True),
      _field("fee_amount", "amount", "Fee per period excluding VAT."),
      _field("currency", "text", "Currency, ISO code."),
      _field("fee_period", "enum", "Billing period.", options=["monthly", "quarterly", "yearly", "one_time"]),
      _field("starts_on", "date", "Start date, YYYY-MM-DD."),
      _field("ends_on", "date", "End of the binding period, YYYY-MM-DD."),
      _field("notice_period", "prose", "Notice period."),
      _field("auto_renewal", "enum", "Whether it renews automatically.", options=["yes", "no"]),
      _field("signed_on", "date", "Date of signature or acceptance."),
    ],
  },
  "registration.bolagsverket": {
    "schemaType": "registration.bolagsverket",
    "version": 1,
    "subject": "a registreringsbevis or extract from Bolagsverket",
    "keywords": ["organisationsnummer", "säte", "aktiekapital", "styrelse", "firmateckning", "revisor", "räkenskapsår", "verksamhet"],
    "fields": [
      _field("org_number", "orgnr", "Organisationsnummer of the company.", required=True),
      _field("company_name", "text", "Registered company name.", required=True),
      _field("registered_office", "text", "Säte (municipality and county)."),
      _field("postal_address", "text", "Registered postal address."),
      _field("registration_date", "date", "Date the company was registered, YYYY-MM-DD."),
      _field("share_capital", "amount", "Registered share capital."),
      _field("share_count", "int", "Number of shares."),
      _field("board_members", "prose", "Board members and deputies with roles, separated by semicolons."),
      _field("signatories_rule", "prose", "Firmateckning: who may sign for the company."),
      _field("auditor", "text", "Registered auditor, or null when none is registered."),
      _field("fiscal_year", "text", "Räkenskapsår as printed."),
      _field("business_description", "prose", "Verksamhet as printed."),
      _field("issued_on", "date", "Date the extract was issued, YYYY-MM-DD."),
      _field("case_number", "text", "Ärendenummer, if printed."),
    ],
  },
  "decision.skatteverket": {
    "schemaType": "decision.skatteverket",
    "version": 1,
    "subject": "a decision, registration letter or register extract from Skatteverket",
    "keywords": ["f-skatt", "moms", "arbetsgivare", "registrerad", "beslut", "avgift", "redovisningsperiod", "organisationsnummer"],
    "fields": [
      _field("decision_type", "prose", "What the letter is (registerutdrag, beslut om F-skatt, förseningsavgift, momsregistrering).", required=True),
      _field("org_number", "orgnr", "Organisationsnummer the decision concerns."),
      _field("decision_date", "date", "Date of the letter, YYYY-MM-DD."),
      _field("f_skatt", "enum", "F-skatt status.", options=["approved", "not_approved"]),
      _field("f_skatt_from", "date", "F-skatt valid from, YYYY-MM-DD."),
      _field("vat_registered", "enum", "Registered for VAT.", options=["yes", "no"]),
      _field("vat_from", "date", "VAT registration valid from, YYYY-MM-DD."),
      _field("vat_period", "prose", "VAT reporting period (månad, kvartal, helt beskattningsår)."),
      _field("vat_method", "prose", "Redovisningsmetod (faktureringsmetoden or bokslutsmetoden)."),
      _field("employer_registered", "enum", "Registered as employer.", options=["yes", "no"]),
      _field("employer_from", "date", "Employer registration valid from, YYYY-MM-DD."),
      _field("amount", "amount", "Amount decided, if the letter is about a fee or tax."),
      _field("reference", "text", "Reference or case number."),
    ],
  },
  "agreement.insurance": {
    "schemaType": "agreement.insurance",
    "version": 1,
    "subject": "an insurance policy or letter (försäkringsbrev)",
    "keywords": ["försäkring", "premie", "självrisk", "försäkringsperiod", "omfattning", "uppsägning", "förnyelse"],
    "fields": [
      *_party("insurer", "insurer (försäkringsgivare)"),
      _field("policy_number", "text", "Policy or insurance number."),
      _field("cover_description", "prose", "What is insured and the main cover (e.g. företagsförsäkring, egendom, ansvar).", required=True),
      _field("premium_amount", "amount", "Premium per period."),
      _field("currency", "text", "Currency, ISO code."),
      _field("premium_period", "enum", "How often the premium is paid.", options=["monthly", "quarterly", "yearly", "one_time"]),
      _field("deductible_amount", "amount", "Deductible (självrisk) if stated."),
      _field("starts_on", "date", "Start of the insurance period, YYYY-MM-DD."),
      _field("ends_on", "date", "End of the insurance period, YYYY-MM-DD."),
      _field("notice_months", "int", "Notice period in months, if stated."),
      _field("auto_renewal", "enum", "Whether the policy renews automatically.", options=["yes", "no"]),
      _field("signed_on", "date", "Date of the letter or signature."),
    ],
  },
  "agreement.employment": {
    "schemaType": "agreement.employment",
    "version": 1,
    "subject": "an employment contract (anställningsavtal)",
    "keywords": ["anställning", "lön", "tillträde", "uppsägningstid", "provanställning", "semester", "arbetstid", "kollektivavtal"],
    "fields": [
      _field("employee_name", "text", "Name of the employee. Never a personal identity number.", required=True),
      _field("role_title", "text", "Position or title."),
      _field(
        "employment_form",
        "enum",
        "Form of employment (tillsvidare, visstid, provanställning, timanställning).",
        options=["permanent", "fixed_term", "probation", "hourly"],
      ),
      _field("starts_on", "date", "First day of employment, YYYY-MM-DD."),
      _field("ends_on", "date", "Last day for a fixed term or probation, YYYY-MM-DD."),
      _field("monthly_salary", "amount", "Monthly salary before tax."),
      _field("currency", "text", "Currency, ISO code."),
      _field("hours_per_week", "amount", "Working hours per week."),
      _field("vacation_days", "int", "Vacation days per year."),
      _field("notice_months", "int", "Notice period in months."),
      _field("collective_agreement", "prose", "Collective agreement that applies, if any."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.shareholder": {
    "schemaType": "agreement.shareholder",
    "version": 3,
    "subject": "a shareholders agreement (aktieägaravtal) or an adherence agreement to one",
    "keywords": ["aktieägaravtal", "shareholders", "hembud", "förköp", "drag", "tag", "styrelse", "överlåtelse", "adherence", "anslutning"],
    "fields": [
      _field("company_name", "text", "The company the agreement concerns."),
      _field(
        "adherence",
        "enum",
        "yes when this document is an adherence agreement (anslutningsavtal) by which a new party joins an existing shareholders agreement; no when it is the shareholders agreement itself.",  # noqa: E501
        options=["yes", "no"],
      ),
      _field(
        "adhering_party_name", "text", "Name of the party joining through the adherence agreement. Null when the document is the shareholders agreement itself."
      ),
      _field("adhering_party_org_number", "orgnr", "Swedish organisation number of the joining party, if printed."),
      _field("parties_summary", "prose", "The shareholders that are parties, with holdings if stated.", required=True),
      _field("transfer_restrictions", "prose", "Restrictions on transferring shares (hembud, förköp, samtycke)."),
      _field("drag_along", "enum", "Whether a drag-along clause exists.", options=["yes", "no"]),
      _field("tag_along", "enum", "Whether a tag-along clause exists.", options=["yes", "no"]),
      _field("board_composition", "prose", "How the board is appointed."),
      _field("reserved_matters", "prose", "Decisions that need a qualified majority or consent."),
      _field("effective_on", "date", "Date the agreement takes effect, YYYY-MM-DD."),
      _field("ends_on", "date", "End date or term, YYYY-MM-DD, if stated."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.investment": {
    "schemaType": "agreement.investment",
    "version": 3,
    "subject": "an investment or share subscription agreement, or an adherence agreement to one",
    "keywords": ["investering", "teckning", "aktier", "emission", "värdering", "pre-money", "tillträde", "closing", "investment", "subscription"],
    "fields": [
      _field(
        "investor_name",
        "text",
        "Name of the investor. Null when several investors are listed in a schedule: never a summary such as \"multiple investors\".",
        required=True,
      ),
      _field("investor_org_number", "orgnr", "Swedish organisation number of the investor, if printed."),
      _field(
        "adherence",
        "enum",
        "yes when this document is an adherence agreement by which an additional investor joins an existing investment agreement; no when it is the investment agreement itself.",  # noqa: E501
        options=["yes", "no"],
      ),
      _field("investment_amount", "amount", "Amount invested.", required=True),
      _field("currency", "text", "Currency, ISO code."),
      _field("share_count", "int", "Number of shares subscribed."),
      _field("price_per_share", "amount", "Subscription price per share."),
      _field("pre_money_valuation", "amount", "Pre-money valuation, if stated."),
      _field("closing_on", "date", "Closing or payment date, YYYY-MM-DD."),
      _field("conditions", "prose", "Conditions precedent or special terms."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.customer": {
    "schemaType": "agreement.customer",
    "version": 1,
    "subject": "a contract with a customer for the company's own sales or services",
    "keywords": ["kund", "uppdrag", "leverans", "arvode", "pris", "fakturering", "uppsägning", "avtalstid"],
    "fields": [
      *_party("customer", "customer"),
      _field("service_description", "prose", "What the company delivers.", required=True),
      _field("fee_amount", "amount", "Fee per period, excluding VAT."),
      _field("currency", "text", "Currency, ISO code."),
      _field("fee_period", "enum", "How often the fee is invoiced.", options=["monthly", "quarterly", "yearly", "one_time"]),
      _field("starts_on", "date", "Start date, YYYY-MM-DD."),
      _field("ends_on", "date", "End date, YYYY-MM-DD."),
      _field("notice_months", "int", "Notice period in months."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "agreement.other": {
    "schemaType": "agreement.other",
    "version": 1,
    "subject": "a signed agreement binding the company",
    "keywords": ["avtal", "parter", "avtalstid", "uppsägning", "ersättning", "underskrift"],
    "fields": [
      *_party("counterparty", "other party"),
      _field("subject", "prose", "What the agreement is about, in one or two sentences.", required=True),
      _field("amount", "amount", "The main amount, if any."),
      _field("currency", "text", "Currency, ISO code."),
      _field("starts_on", "date", "Start date, YYYY-MM-DD."),
      _field("ends_on", "date", "End date, YYYY-MM-DD."),
      _field("notice_months", "int", "Notice period in months."),
      _field("signed_on", "date", "Date of the last signature."),
    ],
  },
  "minutes.board": {
    "schemaType": "minutes.board",
    "version": 1,
    "subject": "board minutes (styrelseprotokoll)",
    "keywords": ["styrelseprotokoll", "styrelsemöte", "beslut", "närvarande", "ordförande", "justeras", "protokollförare"],
    "fields": [
      _field("meeting_date", "date", "Date of the meeting, YYYY-MM-DD.", required=True),
      _field("meeting_number", "text", "Meeting or minutes number, if any."),
      _field("chair", "text", "Chair of the meeting."),
      _field("attendees", "prose", "Who attended, separated by semicolons."),
      _field("decisions", "prose", "Every decision taken, one sentence each, separated by semicolons.", required=True),
      _field("signed_on", "date", "Date the minutes were signed, YYYY-MM-DD."),
    ],
  },
  "minutes.agm": {
    "schemaType": "minutes.agm",
    "version": 1,
    "subject": "general meeting minutes (bolagsstämmoprotokoll)",
    "keywords": [
      "bolagsstämma",
      "årsstämma",
      "extra bolagsstämma",
      "beslut",
      "utdelning",
      "styrelse",
      "revisor",
      "ansvarsfrihet",
      "emission",
      "teckningsoptioner",
    ],
    "fields": [
      _field("meeting_date", "date", "Date of the meeting, YYYY-MM-DD.", required=True),
      _field("meeting_kind", "enum", "Årsstämma or extra bolagsstämma.", options=["agm", "extra"]),
      _field("chair", "text", "Chair of the meeting."),
      _field("attendees", "prose", "Shareholders present and their votes, if listed."),
      _field("decisions", "prose", "Every decision taken, one sentence each, separated by semicolons.", required=True),
      _field("dividend_amount", "amount", "Dividend decided, total amount."),
      _field("board_elected", "prose", "Board members elected, if any, with roles."),
      _field("auditor_elected", "text", "Auditor elected, if any."),
      _field("signed_on", "date", "Date the minutes were signed, YYYY-MM-DD."),
    ],
  },
  "share_subscription_list": {
    "schemaType": "share_subscription_list",
    "version": 1,
    "subject": "a subscription list (teckningslista) for shares or warrants",
    "keywords": ["teckningslista", "teckning", "teckningskurs", "aktier", "teckningsoptioner", "emission", "betalning"],
    "fields": [
      *_party("issuer", "issuing company"),
      _field("instrument", "enum", "What is subscribed.", options=["shares", "warrants", "convertibles"]),
      _field("decision_date", "date", "Date of the issue decision, YYYY-MM-DD."),
      _field("subscription_period_start", "date", "Subscription period start, YYYY-MM-DD."),
      _field("subscription_period_end", "date", "Subscription period end, YYYY-MM-DD."),
      _field("price_per_share", "amount", "Subscription price per share or warrant."),
      _field("quantity_offered", "int", "Number offered."),
      _field("total_amount", "amount", "Total subscription amount, if stated."),
      _field("subscribers", "prose", "Subscribers with quantities, separated by semicolons."),
    ],
  },
  "annual_report": {
    "schemaType": "annual_report",
    "version": 1,
    "subject": "an annual report (årsredovisning) or annual accounts",
    "keywords": [
      "årsredovisning",
      "förvaltningsberättelse",
      "resultaträkning",
      "balansräkning",
      "nettoomsättning",
      "eget kapital",
      "revisionsberättelse",
      "räkenskapsår",
    ],
    "fields": [
      _field("fiscal_year_start", "date", "First day of the fiscal year, YYYY-MM-DD.", required=True),
      _field("fiscal_year_end", "date", "Last day of the fiscal year, YYYY-MM-DD.", required=True),
      _field("revenue", "amount", "Net revenue (nettoomsättning) for the year."),
      _field("operating_result", "amount", "Operating result (rörelseresultat)."),
      _field("net_result", "amount", "Result for the year (årets resultat)."),
      _field("total_assets", "amount", "Balance sheet total."),
      _field("equity", "amount", "Total equity at year end."),
      _field("employees_average", "amount", "Average number of employees."),
      _field("auditor_report", "enum", "Whether an audit report (revisionsberättelse) is included.", options=["yes", "no"]),
      _field("board_signatures", "prose", "Who signed the report and when."),
      _field("signed_on", "date", "Date of signature, YYYY-MM-DD."),
    ],
  },
  "filing.bolagsverket": {
    "schemaType": "filing.bolagsverket",
    "version": 1,
    "subject": "a notification or application the company sends to Bolagsverket",
    "keywords": ["anmälan", "ändringsanmälan", "bolagsverket", "ärende", "avgift", "styrelse", "företrädare", "bolagsordning"],
    "fields": [
      _field("filing_type", "prose", "What is filed (e.g. ändringsanmälan, nyemission, ändrad styrelse).", required=True),
      _field("org_number", "orgnr", "Organisationsnummer of the company."),
      _field("case_number", "text", "Ärendenummer, if any."),
      _field("filed_on", "date", "Date filed or signed, YYYY-MM-DD."),
      _field("changes_summary", "prose", "The changes notified, one sentence each, separated by semicolons."),
      _field("fee_amount", "amount", "Fee to Bolagsverket, if stated."),
    ],
  },
  "receipt": {
    "schemaType": "receipt",
    "version": 1,
    "subject": "a receipt for a purchase already paid",
    "keywords": ["kvitto", "moms", "totalt", "betalt", "kort", "org", "datum"],
    "fields": [
      *_party("merchant", "merchant"),
      _field("receipt_date", "date", "Date of purchase, YYYY-MM-DD.", required=True),
      _field("receipt_number", "text", "Receipt or transaction number."),
      _field("total_amount", "amount", "Total paid including VAT.", required=True),
      _field("vat_amount", "amount", "VAT amount, if printed."),
      _field("currency", "text", "Currency, ISO code."),
      _field("payment_method", "prose", "How it was paid (card, Swish, cash) and card ending, if printed."),
      _field("items_summary", "prose", "The items bought, separated by semicolons."),
    ],
  },
  "supplier_invoice": {
    "schemaType": "supplier_invoice",
    "version": 1,
    "subject": "an invoice the company must pay",
    "keywords": ["faktura", "fakturanummer", "förfallodatum", "oss tillhanda", "att betala", "moms", "bankgiro", "plusgiro", "ocr"],
    "fields": [
      *_party("supplier", "supplier"),
      _field("invoice_number", "text", "Invoice number.", required=True),
      _field("invoice_date", "date", "Invoice date, YYYY-MM-DD."),
      _field("due_date", "date", f"Due date, YYYY-MM-DD: {DUE_DATE_RULE}"),
      _field("total_amount", "amount", "Total to pay including VAT.", required=True),
      _field("vat_amount", "amount", "VAT amount."),
      _field("currency", "text", "Currency, ISO code."),
      _field("ocr_reference", "text", "OCR or payment reference."),
      _field("bankgiro", "text", "Bankgiro number to pay to."),
      _field("plusgiro", "text", "Plusgiro number to pay to."),
      _field("items_summary", "prose", "What is invoiced, separated by semicolons."),
    ],
  },
  "credit_note": {
    "schemaType": "credit_note",
    "version": 1,
    "subject": "a credit note that reduces an earlier invoice",
    "keywords": ["kreditfaktura", "kreditnota", "kreditering", "avser faktura", "moms"],
    "fields": [
      *_party("supplier", "issuer"),
      _field("credit_note_number", "text", "Credit note number."),
      _field("invoice_reference", "text", "The invoice it credits."),
      _field("credit_date", "date", "Date, YYYY-MM-DD."),
      _field("total_amount", "amount", "Credited amount including VAT.", required=True),
      _field("vat_amount", "amount", "VAT amount."),
      _field("currency", "text", "Currency, ISO code."),
    ],
  },
  "customer_invoice": {
    "schemaType": "customer_invoice",
    "version": 1,
    "subject": "a copy of the company's own sales invoice",
    "keywords": ["faktura", "fakturanummer", "förfallodatum", "oss tillhanda", "kund", "moms", "att betala"],
    "fields": [
      *_party("customer", "customer"),
      _field("invoice_number", "text", "Invoice number.", required=True),
      _field("invoice_date", "date", "Invoice date, YYYY-MM-DD."),
      _field("due_date", "date", f"Due date, YYYY-MM-DD: {DUE_DATE_RULE}"),
      _field("total_amount", "amount", "Total including VAT.", required=True),
      _field("vat_amount", "amount", "VAT amount."),
      _field("currency", "text", "Currency, ISO code."),
    ],
  },
  "bank_statement": {
    "schemaType": "bank_statement",
    "version": 1,
    "subject": "a bank account statement",
    "keywords": ["kontoutdrag", "saldo", "ingående", "utgående", "period", "konto", "clearing", "iban"],
    "fields": [
      _field("bank_name", "text", "Name of the bank."),
      _field("account_number", "text", "Account number, IBAN or clearing plus number, as printed."),
      _field("period_start", "date", "First day of the statement period, YYYY-MM-DD.", required=True),
      _field("period_end", "date", "Last day of the statement period, YYYY-MM-DD.", required=True),
      _field("opening_balance", "amount", "Opening balance."),
      _field("closing_balance", "amount", "Closing balance."),
      _field("currency", "text", "Currency, ISO code."),
      _field("transaction_count", "int", "Number of transactions listed."),
    ],
  },
  "tax_account_statement": {
    "schemaType": "tax_account_statement",
    "version": 1,
    "subject": "a skattekonto statement from Skatteverket",
    "keywords": ["skattekonto", "kontoutdrag", "saldo", "ingående", "utgående", "inbetalning", "debitering"],
    "fields": [
      _field("org_number", "orgnr", "Organisationsnummer the account belongs to."),
      _field("period_start", "date", "First day of the period, YYYY-MM-DD.", required=True),
      _field("period_end", "date", "Last day of the period, YYYY-MM-DD.", required=True),
      _field("opening_balance", "amount", "Opening balance; negative when a debt."),
      _field("closing_balance", "amount", "Closing balance; negative when a debt."),
    ],
  },
  "generic": {
    "schemaType": "generic",
    "version": 1,
    "subject": "a business document",
    "keywords": [],
    "fields": [
      *_party("counterparty", "other party"),
      _field("document_date", "date", "Date of the document, YYYY-MM-DD."),
      _field("total_amount", "amount", "The main amount, if any."),
      _field("currency", "text", "Currency, ISO code."),
      _field("key_terms", "prose", "The three to five most important terms or facts, in one sentence each, separated by semicolons."),
    ],
  },
}


def schema_for_type(doc_type: str | None) -> ExtractionSchemaDef:
  """The schema of a document type; the generic one for `other`, an unknown type and none."""
  return (SCHEMAS.get(doc_type) if doc_type else None) or SCHEMAS["generic"]


def json_schema_for(definition: ExtractionSchemaDef) -> dict[str, Any]:
  """JSON schema for the forced tool call. Flat on purpose: each field is three scalar properties (`name`,
  `name_page`, `name_quote`), because smaller models mangle nested per-field objects into strings."""
  properties: dict[str, Any] = {}
  for f in definition["fields"]:
    properties[f["name"]] = {**_value_schema(f), "description": f["description"]}
    properties[f"{f['name']}_page"] = {"type": ["integer", "null"], "description": f"The page {f['name']} was read from."}
    properties[f"{f['name']}_quote"] = {"type": ["string", "null"], "description": f"Up to twelve words copied exactly from that page around {f['name']}."}
  return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


def _value_schema(f: FieldDef) -> dict[str, Any]:
  match f["kind"]:
    case "amount" | "percent" | "int":
      return {"type": ["number", "null"]}
    case "enum":
      return {"type": ["string", "null"], "enum": [*f.get("options", []), None]}
    case _:
      return {"type": ["string", "null"]}


def readings_from_answer(definition: ExtractionSchemaDef, answer: Any) -> dict[str, dict[str, Any]]:
  """A model's answer to the flat tool schema, as one unvalidated reading per field. A key the answer lacks reads as
  absent (UNDEFINED in the TS), here None, which every reader of a reading treats the same."""
  flat: dict[str, Any] = answer if isinstance(answer, dict) else {}
  return {
    f["name"]: {"value": flat.get(f["name"]), "page": flat.get(f"{f['name']}_page"), "quote": flat.get(f"{f['name']}_quote")} for f in definition["fields"]
  }


def primary_fields(definition: ExtractionSchemaDef) -> set[str]:
  """The fields a page shows before folding the rest: the required ones, money, dates, organisation numbers and
  names."""
  return {f["name"] for f in definition["fields"] if f.get("required") or f["kind"] in ("amount", "date", "orgnr") or f["name"].endswith("_name")}


def field_kinds(definition: ExtractionSchemaDef) -> dict[str, FieldKind]:
  return {f["name"]: f["kind"] for f in definition["fields"]}
