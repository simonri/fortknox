"""The behandlingshistorik's lists of audited tables and actions and its Swedish labels (from src/lib/reports/behandlingshistorik.ts).
They stay Swedish in both locales: the report is räkenskapsinformation."""

AUDITED_TABLES = (
  "journal_entries",
  "chart_of_accounts",
  "company_settings",
  "fiscal_periods",
  "api_keys",
  "dimensions",
  "dimension_values",
  "account_dimension_rules",
  "accrual_schedules",
  "document_attachments",
  "mapping_rules",
  "categorization_templates",
  "booking_template_library",
  "sie_imports",
  "sie_import_chunks",
  "bank_file_imports",
  "cash_accounts",
  "invoice_payee_defaults",
  "mail_connections",
  "collection_connections",
  "service_accounts",
  "company_capability_config",
  "company_grants",
  "company_grant_settings",
  "company_attest_policies",
  "company_attest_limits",
  "booking_review_rules",
  "employees",
  "skattekonto_transactions",
  "contract_revenue_settings",
  "company_attest_substitutes",
  "transactions",
  "transaction_voucher_links",
)
"""The audit_log tables the report reads (behandlingshistorik_sources selects by this list): the verifikat, the behandlingsregler, the
access keys and the import logs. Registers are out of scope by BFN's commentary."""

GLOBAL_AUDITED_TABLES = ("salary_payroll_config",)
"""Company-less audit rows: the statutory payroll constants."""

GLOBAL_ACTIONS = (
  "SECURITY_EVENT",
  "INTEGRITY_FAILURE",
  "RETENTION_BLOCK",
  "DOCUMENT_DELETE_BLOCKED",
  "GUARD_BYPASSED",
)
"""Actions that matter regardless of table: security, integrity, retention, and guards deliberately overridden before a booking."""

COMMIT_METHOD_LABELS: dict[str, str] = {
  "user_accept": "Godkänd av användare",
  "bulk_accept": "Godkänd i massbokning",
  "api_key": "Via API-nyckel",
  "agent_relay": "Godkänd via assistenten",
  "migration": "Importerad (SIE)",
}

JOURNAL_ENTRY_FIELDS: dict[str, str] = {
  "description": "Beskrivning",
  "entry_date": "Datum",
  "notes": "Notering",
  "attachment_urls": "Underlag",
  "voucher_series": "Verifikationsserie",
  "voucher_number": "Verifikationsnummer",
  "fiscal_period_id": "Räkenskapsår",
  "status": "Status",
}

ACCOUNT_FIELDS: dict[str, str] = {
  "account_name": "Namn",
  "account_type": "Typ",
  "is_active": "Aktivt",
  "default_vat_code": "Momskod",
  "default_vat_rate": "Momssats",
  "default_vat_treatment": "Momshantering",
  "sru_code": "SRU-kod",
  "k2_excluded": "Exkluderat i K2",
  "description": "Beskrivning",
}

SETTINGS_FIELDS: dict[str, str] = {
  "accounting_method": "Redovisningsmetod",
  "moms_period": "Momsperiod",
  "vat_registered": "Momsregistrerad",
  "vat_filing_method": "Momsdeklaration, inlämningssätt",
  "vat_has_eu_trade": "EU-handel",
  "vat_taxable_base_over_40m": "Beskattningsunderlag över 40 mkr",
  "tax_turnover_over_40m": "Omsättning över 40 mkr",
  "fiscal_year_start_month": "Räkenskapsårets startmånad",
  "default_voucher_series": "Standardserie för verifikat",
  "default_voucher_series_per_source_type": "Verifikationsserier per källa",
  "bookkeeping_locked_through": "Bokföringen låst till och med",
  "auto_lock_period_days": "Automatisk låsning (dagar)",
  "defer_invoice_booking": "Bokför kundfakturor vid betalning",
  "ore_rounding": "Öresavrundning",
  "rot_rut_enabled": "Påminnelse begäran ROT/RUT och grön teknik",
  "oss_enabled": "OSS",
  "ioss_enabled": "IOSS",
  "employer_registered": "Registrerad arbetsgivare",
  "employer_seasonal": "Säsongsarbetsgivare",
  "pays_salaries": "Betalar löner",
  "has_employees": "Har anställda",
  "employee_count": "Antal anställda",
  "salary_pay_day": "Löneutbetalningsdag",
  "salary_vacation_year_basis": "Semesterår",
  "salary_net_rounding": "Avrundning nettolön",
  "salary_default_bank": "Standardbank för lön",
  "salary_deviation_period": "Avvikelseperiod för lön",
  "salary_calculation_policy": "Beräkningsprinciper för lön",
  "salary_vacation_liability_method": "Bokföring av semesterlöneskuld",
  "kontrolluppgifter_enabled": "Kontrolluppgifter",
  "fyllnadsinbetalning_enabled": "Fyllnadsinbetalning",
  "preliminary_tax_monthly": "Preliminärskatt per månad",
  "preliminary_tax_first_due_date": "Första förfallodag för debiterad preliminärskatt",
  "entity_type": "Företagsform",
  "org_number": "Organisationsnummer",
  "company_name": "Företagsnamn",
  "country": "Land",
  "f_skatt": "F-skatt",
  "periodisk_sammanstallning_enabled": "Periodisk sammanställning",
  "periodisk_sammanstallning_period": "Periodisk sammanställning, period",
  "periodisk_sammanstallning_filing_method": "Periodisk sammanställning, inlämningssätt",
  "punktskatt_enabled": "Punktskatt",
  "intrastat_enabled": "Intrastat",
  "dimensions_enabled": "Dimensioner",
  "direct_booking_enabled": "Bokföring med ett klick",
  "auto_book_customer_payments": "Automatisk bokföring av kundbetalningar",
  "invoice_payment_accounts": "Betalkonton för kundfakturor",
  "last_supplier_payment_account": "Standardkonto för leverantörsbetalning",
  "schablon_mileage_rate": "Milersättning (schablon)",
  "mileage_enabled": "Körjournal",
  "selected_modules": "Aktiverade moduler",
  "uses_pos_system": "Kassaregister",
  "aktiekapital": "Aktiekapital",
  "antal_aktier": "Antal aktier",
  "is_sandbox": "Sandlåda",
}
"""The company_settings keys that affect how bokföringsposter are processed (BFNAR 2013:2 p. 9.16, second paragraph). The rest (invoice
layout, onboarding state, running counters) is left out: next_invoice_number alone would add a row per issued invoice."""

SETTINGS_VALUE_LABELS: dict[str, dict[str, str]] = {
  "accounting_method": {"accrual": "Faktureringsmetoden", "invoice": "Faktureringsmetoden", "cash": "Kontantmetoden"},
  "moms_period": {"monthly": "Månad", "quarterly": "Kvartal", "yearly": "Helår", "none": "Ingen"},
  "entity_type": {"aktiebolag": "Aktiebolag", "enskild_firma": "Enskild firma", "ideell_forening": "Ideell förening"},
}

PERIOD_FIELDS: dict[str, str] = {
  "name": "Namn",
  "period_start": "Startdatum",
  "period_end": "Slutdatum",
  "opening_balances_set": "Ingående balanser satta",
  "continuity_verified": "Kontinuitet verifierad",
  "tax_depreciation_method": "Skattemässig avskrivning, metod",
  "tax_depreciation_rule": "Skattemässig avskrivning, regel",
  "tax_depreciation_base": "Skattemässig avskrivning, underlag",
  "tax_depreciation_deduction": "Skattemässig avskrivning, avdrag",
}

API_KEY_FIELDS: dict[str, str] = {
  "name": "Namn",
  "scopes": "Behörigheter",
  "rate_limit_per_minute": "Anrop per minut",
  "expires_at": "Giltig till",
  "is_active": "Aktiv",
  "unattended_commit_limit": "Belopp utan mänsklig granskning",
}
"""unattended_commit_limit is how much the key may post without a person: a change of who approves the bookkeeping, as a scope change is."""

DIMENSION_FIELDS: dict[str, str] = {
  "name": "Namn",
  "code": "Kod",
  "is_active": "Aktiv",
  "dimension_type": "Typ",
  "sie_dimension_number": "SIE-dimension",
}

MAPPING_RULE_FIELDS: dict[str, str] = {
  "rule_name": "Namn",
  "rule_type": "Typ",
  "priority": "Prioritet",
  "merchant_pattern": "Motpartsmönster",
  "description_pattern": "Textmönster",
  "mcc_codes": "MCC-koder",
  "amount_min": "Belopp från",
  "amount_max": "Belopp till",
  "debit_account": "Debetkonto",
  "credit_account": "Kreditkonto",
  "vat_treatment": "Momshantering",
  "vat_debit_account": "Momskonto debet",
  "vat_credit_account": "Momskonto kredit",
  "capitalization_threshold": "Aktiveringsgräns",
  "capitalized_debit_account": "Konto vid aktivering",
  "requires_review": "Kräver granskning",
  "default_private": "Privat som standard",
  "is_active": "Aktiv",
}

CASH_ACCOUNT_FIELDS: dict[str, str] = {
  "voucher_series": "Verifikationsserie",
  "enabled": "Aktivt",
  "is_primary": "Primärt bankkonto",
  "bank_name": "Bank",
  "clearing_number": "Clearingnummer",
  "account_number": "Kontonummer",
  "bankgiro": "Bankgiro",
  "plusgiro": "Plusgiro",
  "swish": "Swish",
  "iban": "IBAN",
  "bic": "BIC/SWIFT",
  "bank_code": "Bankkod",
  "foreign_account_number": "Kontonummer (utländskt)",
  "invoice_payee": "Visas på kundfakturor",
}
"""The cash_accounts columns that are behandlingsregler or that customer invoices print; bank sync's balance and name churn is not."""

INVOICE_PAYEE_DEFAULT_FIELDS: dict[str, str] = {
  "cash_account_id": "Bankkonto",
}

CATEGORIZATION_TEMPLATE_FIELDS: dict[str, str] = {
  "counterparty_name": "Motpart",
  "debit_account": "Debetkonto",
  "credit_account": "Kreditkonto",
  "vat_treatment": "Momshantering",
  "vat_account": "Momskonto",
  "category": "Kategori",
  "line_pattern": "Radmönster",
  "default_dimensions": "Dimensioner",
  "is_active": "Aktiv",
  "always_review": "Granskas alltid",
}
"""counterparty_aliases is left out: aliases grow in the learning write, so an alias-only row is no rule change."""

BOOKING_TEMPLATE_FIELDS: dict[str, str] = {
  "name": "Namn",
  "description": "Beskrivning",
  "category": "Kategori",
  "entity_type": "Företagsform",
  "lines": "Konteringsrader",
  "is_active": "Aktiv",
}

EMPLOYEE_PAY_FIELDS: dict[str, str] = {
  "employment_type": "Anställningstyp",
  "personnel_category": "Personalkategori",
  "employment_start": "Anställningsdatum",
  "employment_end": "Slutdatum",
  "employment_degree": "Sysselsättningsgrad (%)",
  "hours_per_week": "Timmar per vecka",
  "workdays_per_week": "Arbetsdagar per vecka",
  "salary_type": "Löneform",
  "monthly_salary": "Månadslön",
  "hourly_rate": "Timlön",
  "tax_table_number": "Skattetabell",
  "tax_column": "Skattekolumn",
  "is_sidoinkomst": "Sidoinkomst (30 % skatteavdrag)",
  "jamkning_percentage": "Jämkning (%)",
  "jamkning_valid_from": "Jämkning gäller från",
  "jamkning_valid_to": "Jämkning gäller till",
  "extra_tax_amount": "Extra skatteavdrag (kr)",
  "extra_tax_percentage": "Extra skatteavdrag (%)",
  "f_skatt_status": "Skatteform",
  "f_skatt_verified_at": "F-skatt verifierad",
  "vacation_rule": "Semesterregel",
  "vacation_days_per_year": "Semesterdagar per år",
  "vacation_days_saved": "Sparade semesterdagar",
  "vacation_pay_rate": "Semesterlön, procentsats",
  "semestertillagg_rate": "Semestertillägg, procentsats",
  "housing_benefit_type": "Bostadsförmån, typ",
  "vaxa_stod_eligible": "Växa-stöd",
  "vaxa_stod_start": "Växa-stöd från",
  "vaxa_stod_end": "Växa-stöd till",
  "fora_fok_id": "Fora-kod",
  "fora_fok_start_date": "Fora-kod gäller från",
  "default_dimensions": "Dimensioner (standard)",
  "is_active": "Aktiv",
}
"""An employee's pay basis: the columns audit_employee_pay_basis writes to audit_log, in its order (a test holds the two together)."""

EMPLOYEE_VALUE_LABELS: dict[str, dict[str, str]] = {
  "employment_type": {"employee": "Anställd", "company_owner": "Företagsledare", "board_member": "Styrelseledamot"},
  "personnel_category": {"tjansteman": "Tjänsteman", "arbetare": "Arbetare"},
  "salary_type": {"monthly": "Månadslön", "hourly": "Timlön"},
  "vacation_rule": {
    "procentregeln": "Procentregeln",
    "sammaloneregeln": "Sammalöneregeln",
    "semesterersattning": "Semesterersättning",
    "none": "Ingen semesteravsättning",
  },
  "f_skatt_status": {"a_skatt": "A-skatt", "f_skatt": "F-skatt", "fa_skatt": "FA-skatt", "not_verified": "Ej verifierad"},
  "housing_benefit_type": {"smahus": "Småhus", "ej_smahus": "Annan bostad än småhus"},
}

ACCRUAL_FIELDS: dict[str, str] = {
  "description": "Beskrivning",
  "status": "Status",
  "total_amount": "Belopp",
  "start_date": "Startdatum",
  "end_date": "Slutdatum",
  "periods": "Antal perioder",
  "balance_account": "Balanskonto",
  "result_account": "Resultatkonto",
}

DATA_CHOICE_OBJECTS: dict[str, str] = {
  "ai": "AI-bearbetning",
  "data:pooling": "Anonyma mönster delas",
  "data:contribution": "Innehåll till utvärdering och förbättring",
}

GRANT_VAT_LABELS: dict[str, str] = {
  "standard_25": "moms 25 %",
  "reduced_12": "moms 12 %",
  "reduced_6": "moms 6 %",
  "reverse_charge": "omvänd betalningsskyldighet",
  "exempt": "ingen moms",
  "export": "export utan moms",
}

GRANT_REVERSE_CHARGE_LABELS: dict[str, str] = {
  "eu_services": "tjänster från EU",
  "non_eu_services": "tjänster från länder utanför EU",
  "domestic_services": "inom Sverige, till exempel byggtjänster",
}

BOOKING_REVIEW_VAT_LABELS: dict[str, str] = {
  "standard_25": "moms 25 %",
  "reduced_12": "moms 12 %",
  "reduced_6": "moms 6 %",
  "reverse_charge": "omvänd betalningsskyldighet",
  "none": "utan moms",
}

ATTEST_POLICY_RULES: dict[str, str] = {
  "enabled": "Attest krävs",
  "threshold_amount": "Från belopp",
  "mode": "Attest av",
  "attesters": "Attestanter",
  "preparer_may_attest": "Den som registrerat får attestera",
  "two_step_from_sek": "Två attestanter från",
  "pre_attesters": "Förattest av fakturor utan projekt",
  "project_attesters": "Förattest per projekt",
}

COLLECTION_CONNECTION_FIELDS: dict[str, str] = {
  "minimum_amount": "Lägsta belopp att skicka till inkasso",
  "default_start_step": "Första steget",
  "reminder_fee_terms_since": "Påminnelseavgift avtalad sedan",
  "late_interest_percent": "Avtalad dröjsmålsränta (procent)",
  "late_interest_agreed_since": "Dröjsmålsränta avtalad sedan",
  "distribution_enabled": "Utskick via inkassobolaget",
  "ladder_mode": "Förslag på påminnelser i Att göra",
  "ladder_days_after_due": "Dagar efter förfallodagen",
  "clearing_account": "Konto för inbetalningar via inkassobolaget",
  "payout_account": "Konto för utbetalningar från inkassobolaget",
  "auto_book_collected_payments": "Bokför inbetalningar via inkassobolaget automatiskt",
  "auto_book_settlements": "Bokför avräkningar automatiskt",
}
"""The collection_connections columns that are behandlingsregler: what is handed over and how, and how collected money is booked."""

COLLECTION_CONNECTION_VALUE_LABELS: dict[str, dict[str, str]] = {
  "default_start_step": {"reminder": "Påminnelse", "collection": "Inkassokrav direkt"},
  "ladder_mode": {"off": "Av", "staged": "Varje morgon, godkänns av en administratör"},
}

COLLECTION_CONNECTION_STATE_EVENTS: dict[str, dict[str, str]] = {
  "active": {"code": "collection_connection.activated", "event": "Påminnelser och inkasso aktiverat"},
  "needs_setup": {"code": "collection_connection.needs_setup", "event": "Påminnelser och inkasso: inkassobolaget godkände inte eller stängde av kopplingen"},
  "disconnected": {"code": "collection_connection.ended", "event": "Påminnelser och inkasso avslutat"},
  "connecting": {"code": "collection_connection.connecting", "event": "Påminnelser och inkasso: aktivering pågår"},
}

MAIL_REVOCATION_LABELS: dict[str, str] = {
  "revoked": "ja",
  "already_invalid": "redan ogiltig",
  "failed": "ej bekräftat",
  "shared": "nej, brevlådan används av ett annat företag",
  "no_token": "nej, ingen behörighet sparad",
}

GUARD_LABELS: dict[str, dict[str, str]] = {
  "supplier_invoice_duplicate_payment": {
    "code": "supplier_invoice.duplicate_payment_guard_bypassed",
    "event": "Dubbelbetalningskontroll förbikopplad",
    "check": "möjlig dubbelbetalning av leverantörsfaktura",
  },
  "invoice_duplicate_payment": {
    "code": "invoice.duplicate_payment_guard_bypassed",
    "event": "Dubbelbetalningskontroll förbikopplad",
    "check": "möjlig dubbelbetalning av kundfaktura",
  },
}
"""Guards that warn before a booking and can be overridden, by `new_state.guard`; an unknown guard renders nothing."""

DUPLICATE_MATCH_REASON_LABELS: dict[str, str] = {
  "already_booked": "redan bokförd som egen verifikation",
  "ocr_exact": "OCR eller referens stämmer",
  "aggregate_exact": "samlingsbetalning",
  "name_amount_fuzzy": "motpart och belopp stämmer",
  "amount_only": "endast beloppet stämmer",
}
"""Why the detector flagged a bank row."""

CONTRACT_REVENUE_METHOD_LABELS: dict[str, str] = {
  "successiv": "Successiv vinstavräkning",
  "fardigstallande": "Färdigställandemetoden",
}

BANK_LINK_ROLE_LABEL: dict[str, str] = {
  "bank_line": "bankrad",
  "clearing": "clearing",
  "other": "övrigt",
}

COLLECTION_ACTION_LABELS: dict[str, str] = {
  "start": "påminnelser startade",
  "approve_step": "nästa steg godkänt",
  "pause": "ärendet pausat",
  "resume": "ärendet återupptaget",
  "withdraw": "ärendet återkallat",
  "dispute": "markerat som bestritt",
  "contest_dispute": "drivs vidare trots bestridandet",
  "already_paid": "bekräftat som betalt",
  "confirm_not_paid": "besvarat: fakturan är inte betald",
  "approve_legal_action": "godkänt att ärendet går till Kronofogden",
  "decline_legal_action": "avstod från Kronofogden",
}

COLLECTION_CLOSE_REASON_LABELS: dict[str, str] = {
  "paid": "betald",
  "withdrawn": "återkallad",
  "credited": "krediterad",
  "insolvent": "kunden saknar betalningsförmåga",
  "bankrupt": "kunden har gått i konkurs",
  "deceased": "kunden har avlidit",
  "moved_abroad": "kunden har flyttat utomlands",
  "error": "ett fel",
  "other": "annan orsak",
}

DECISION_SOURCE_LABELS: dict[str, str] = {
  "assistant": "assistenten",
  "rule": "regel",
  "catalog": "mall",
  "counterparty_template": "motpartsmall",
  "recent": "tidigare bokning",
  "precedent": "samma som förra gången",
  "extraction": "dokumentläsning",
  "pending_operation": "agentförslag",
}

DECISION_OUTCOME_LABELS: dict[str, str] = {
  "accepted": "Förslag följt",
  "changed": "Förslag ändrat före bokföring",
  "manual": "Bokfört utan förslag",
}

INBOX_FIELD_LABELS: dict[str, str] = {
  "supplier_name": "leverantör",
  "supplier_org_number": "organisationsnummer",
  "invoice_number": "fakturanummer",
  "invoice_date": "fakturadatum",
  "due_date": "förfallodatum",
  "payment_reference": "betalningsreferens",
  "currency": "valuta",
  "total": "belopp",
  "vat_amount": "moms",
  "accounts": "konton",
}

DECISION_CHECK_LABELS: dict[str, str] = {
  "already_booked": "inte redan bokförd",
  "duplicate": "dubblettkontroll",
  "currency": "valuta",
  "reverse_charge_seller_vat": "säljarens moms vid omvänd skattskyldighet",
  "counter_legs": "motkonto",
  "bank_line_direction": "bankradens sida",
  "chart": "kontoplan",
  "dimension_policy": "dimensionskrav",
  "invoice_match": "öppen faktura",
  "period_lock": "periodlås",
  "document_reuse": "underlaget inte redan använt",
  "payee_alert": "betalningsmottagare",
  "representation_vat_cap": "representationsmoms",
}
"""The guards a booking door records, as the report names them."""

DECISION_BAND_LABELS: dict[str, str] = {
  "direct": "kunde bokföras direkt",
  "review": "krävde granskning",
}

DECISION_SUBJECT_LABELS: dict[str, dict[str, str]] = {
  "bank_line": {"one": "banktransaktion", "many": "banktransaktioner"},
  "inbox_item": {"one": "underlag", "many": "underlag"},
  "operation": {"one": "agentförslag", "many": "agentförslag"},
}

FACT_SOURCE_LABELS: dict[str, str] = {
  "extraction": "läst ur dokument",
  "ledger": "härlett ur bokföringen",
  "registry": "från register",
  "person": "angivet av person",
  "agent": "föreslaget av agent, godkänt av person",
}
