# Golden parity harness

Accounted's behavior is the oracle (PLAN §6.2). This harness runs a pure exported Accounted TS function over a
fixture of inputs, records what it returned, and lets a Python parity test check that the port returns exactly the
same for every case.

| File | What it does |
| --- | --- |
| `setup.sh` | Mirrors `~/.cache/fortknox/accounted-src` into `$XDG_CACHE_HOME/fortknox/accounted-parity` with rsync, without `.env` files or `.git`, and runs `npm ci --ignore-scripts` there when `package-lock.json` changed. |
| `run.mjs` | The recorder. Re-executes itself under the copy's `tsx`, with the copy as working directory so `@/` imports resolve, and writes `{module, export, source_rev, cases: [{args, result}]}`. |
| `idioms.ts` | Inline TS idioms with no Accounted export, such as `Math.round(x * 100) / 100` (`mathRound2`), recorded as their own oracle. |
| `record_money.py` | The worked example. It generates the seeded inputs for `js_round2`, `roundOre`, `oreSettlementResidual` and `oreRoundingLine`, and records all four. |
| `record_platform_formats.py` | The platform format outputs: `JSON.stringify` of numbers, strings and re-parsed documents, `decodeURIComponent`, `contentDisposition`, `contentDispositionFilename` and `truncateIp` (`platform/test_parity_formats.py`). |
| `record_platform_mail.py` | What the mail templates print with: `formatCurrency` and `Intl.NumberFormat` decimals, `formatDate` (date-fns `parseISO`), `url.domainToASCII` and `normalizeDomainName`, `Buffer.from(s, 'base64')`, `addDaysIso` and `daysBetweenIso` (`platform/test_parity_mail.py`). |
| `record_bookkeeping_counterparty.py` + `bookkeeping_counterparty_oracle.ts` | bookkeeping.api.04: lib/bookkeeping/charset-repair.ts over an edge corpus, the pure exports of counterparty-templates.ts (normalization, token set, confidence, source priority, directions), and buildMappingResultFromCounterpartyTemplate / buildMappingResultFromCategory over a grid of templates, categories, forms, currencies, treatments, overrides and VAT registrations, a throw recorded as `{error: message}` (`bookkeeping/test_parity_counterparty_templates.py`). |
| `record_bookkeeping_invoice_lines.py` + `bookkeeping_invoice_lines_oracle.ts` | bookkeeping.api.06: the customer-invoice verifikat builders (buildInvoiceRegistrationLines, buildCreditNoteLines, buildInvoiceCashLines) over seeded invoices, buildInvoicePaymentClearingLines / buildInvoiceMatchClearingLines over seeded bank/invoice pairs, ledger-line-amount.ts, and the owner values DEDUCTION_TYPE_LABELS and ACCOUNT_RUTA (`bookkeeping/test_parity_invoice_lines.py`). |
| `record_bookkeeping_propose_lines.py` + `bookkeeping_propose_lines_oracle.ts` | bookkeeping.api.06's early ports: proposeSendLines over seeded invoices and credit notes; proposePaymentLines over seeded invoices for both accounting methods, covering ROT/RUT deductions (reclaimed or not), prior partial payments, the öresavrundning settings and kursdiffar; and resolveInvoicePaymentSourceType (`bookkeeping/test_parity_propose_lines.py`). |
| `record_bookkeeping_rot_rut_entries.py` + `bookkeeping_rot_rut_entries_oracle.ts` | bookkeeping.api.06's early port of rot-rut-entries.ts: the CreateJournalEntryInput (and the fiscal-period date asked for) of createRotRutPayoutSetEntry, createRotRutPayoutEntry and createRotRutReclaimEntry, with `./engine` swapped for `bookkeeping_rot_rut_engine_stand_in.ts` by a `module.registerHooks` resolve hook. Seeded bundles of mixed kinds (the per-leg 1513 texts, 'ROT/RUT-avdrag' / 'skattereduktion'), 3740 öresavrundning legs around ORE_ROUNDING_SETTLEMENT_MAX * max(invoiceCount, 1), reclaim legs that round away and null invoice numbers; a refusal's message is compared too (`bookkeeping/test_parity_rot_rut_entries.py`). |
| `record_bookkeeping_api01.py` + `bookkeeping_api01_oracle.ts` | bookkeeping.api.01's early ports: opening-balance-split.ts' buildOpeningBalanceLines over 500 seeded trial balances (nets around the half-öre tolerance, double drift, 26xx accounts whose object parts are ignored, parts that over- or under-run the total, object balances on accounts the rows lack; the Map built from entries by the oracle), kontantmetod-cutoff.ts' distributeOre over 612 totals and weight sets (negative totals, zero and negative weights, ties; a zero part's JS sign is not compared) and invoice-accounts.ts' getRevenueAccount over every treatment, form and goods delivery country (`bookkeeping/test_parity_api01.py`). |
| `record_bookkeeping_api07.py` + `bookkeeping_api07_oracle.ts` | bookkeeping.api.07: computeProposalLines over seeded proposals of every kind (category, static template, legacy counterpart, line pattern; mismatched signs, SEK equivalents, underlag moms), proposalLinesToFormLines and staticTemplateToFormLines, generateSlpLines, computeSuggestedPeriod / suggestSeedDate / resolveCurrentPeriodId, buildSupplierPaymentClearingLines, buildSupplierBankMatchLines over seeded supplier invoices and both plan kinds (a refusal recorded as the throw), and the owner value RESIDUAL_KINDS (`bookkeeping/test_parity_api07.py`). |
| `record_bookkeeping_api08.py` + `bookkeeping_api08_oracle.ts` | bookkeeping.api.08: the supplier registration verifikat (buildSupplierInvoiceRegistrationEntryInput) and credit note (createSupplierCreditNoteEntry, `./engine` swapped for bookkeeping_rot_rut_engine_stand_in.ts) over seeded invoices of every supplier type, currency, treatment, reverse charge, SLP, accrual and bag; buildSupplierInvoicePrivatelyPaidLines, largestExpenseAccount, buildDomesticExpenseLines, prorateSupplierPaymentSek, supplierPaymentSekInputIssue, applyVatAmountOverride (refusals by message), the template library (applyTemplate, deriveTemplateLinesFromBooking, convertLibraryToBookingTemplate, getTemplateScope), the template families and sourceTypeForTemplateCategory (`bookkeeping/test_parity_api08.py`). |
| `record_bookkeeping_api09.py` + `bookkeeping_api09_oracle.ts` | bookkeeping.api.09: every export of vat-entries.ts (REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS, DEFAULT_REVERSE_CHARGE_KIND, RC_BASIS_OFFSET_ACCOUNT, the RC_BASIS_ACCOUNTS / REVERSE_CHARGE_VAT_ACCOUNTS / GENERATED_VAT_ACCOUNTS sets and their four predicates over a dense account corpus, isReverseChargeKind, reverseChargeKindRuta, reverseChargeKindForSupplierType, getVatRate with unknown treatments, resolveReverseChargeRate, costAccountReportsRcBasis with and without the chart row, and generateSalesVatLines, generateReverseChargePurchaseLines, generateReverseChargeBasisLines, generateInputVatLine, extractNetAmount, extractVatAmount over seeded awkward öre amounts and rates); vat-registration.ts' NO_VAT_TREATMENT, isNotVatRegistered, vatTreatmentForRegistration, sellerVatIsCost, foldSellerVatIntoCost over seeded line sets (awkward öre amounts, discounts, zero lines) and sellerVatAsCostNote; voucher-series-resolver.ts' VOUCHER_SERIES_PRESETS, voucherSeriesLabel, buildVoucherSeriesOptions, isStandardVoucherSeriesMap, resolveDefaultSeriesForSource, applyDefaultSeriesToMap, formatVoucher and parseVoucher (digit runs past the double range) (`bookkeeping/test_parity_api09.py`). |
| `record_bookkeeping_api10.py` + `bookkeeping_api10_oracle.ts` | bookkeeping.api.10: the kontantmetoden cut-off's buildCutoffNote (blank references, the 50-reference cap) and cutoffPreviewFingerprint over 300 seeded collections (every treatment, credit notes, omvänd betalningsskyldighet, the disclosure lists) with the lines buildCutoffLines builds from them (`bookkeeping/test_parity_api10.py`). |
| `record_bookkeeping_api11.py` | bookkeeping.api.11: result-appropriation-repair.ts' classifyHistoricalResultRepair over 600 seeded snapshots (every form, the skip and manual-review flags, profit and loss, double drift, nets around the half-öre tolerance, disposed and intervening 2099 activity, string and null amounts) and getHistoricalResultRepairScopeError over every flag combination (`bookkeeping/test_parity_api11.py`). |
| `record_bookkeeping_api11.py` (prior-result-guard) | bookkeeping.api.11: prior-result-guard.ts' six money exports, ported early by bookkeeping.api.01 to `api/bookkeeping/prior_result.py`: resultAccountLeftover and resultAccountResidual over 400 seeded trial balances each (2099/2069 against 2098/2091/2010 and the 899x hand-closing accounts, nets around the half-öre tolerance, double drift), remainingCarry and overMovedCarry over a 310-pair grid of carries and hand-booked nets (sign flips, exact and near cancellation, more than the carry moved), overDisposedAmount over every pair of 13 signals, and movedOffCarry over 400 seeded entry sets (the omföring, hand dispositions, the not-a-disposition opening_balance / year_end / storno, string amounts, profit and loss carries) (`bookkeeping/test_parity_api11.py`). |
| `record_platform_types.py` + `types_oracle.ts` | src/types/index.ts: its runtime values, and the TS compiler's view of every exported type (union values; object keys with optionality, nullability and kinds); the same view of src/types/skatteverket.ts (`skatteverket_types_shapes.expected.json.gz`) (`platform/test_parity_shared_types.py`). |
| `record_tenancy.py` | The byrå KPI report numbers (`sumBuckets`, `resultMargin`, `mergeMonthlySeries`, `resolvePeriodPreset`) and the brand color formats (`hexToHslTriplet`, `buildBrandVarsCss`, `hslToHex`, `deriveChromeColor`) (`tenancy/test_parity_kpi_and_brand.py`). |
| `record_tenancy_company.py` + `company_oracle.ts` | The company date, fiscal-period and format helpers: `getCurrentFiscalYearStart`, `getPreviousFiscalYearStart`, `daysBetween`, `deriveFirstYearDefaults`, `parseStartMonthDay`, `formatIbanGroups`, `uniqueConnectionIban`, and `computeFiscalPeriod` run under a frozen clock (`tenancy/test_parity_company_helpers.py`). |
| `record_events.py` + `events_oracle.ts` | The events module's pins (events.api.01): the owner values it copied as stubs (API_V1_VERSION, QVALIA_PROVIDER, QvaliaApiError, validateApiKey's success shape) and `new URL(u)`'s pathname + search, the pinned webhook transport's request target and WEBHOOK_VERIFICATION_RESPONSE_FIELDS (key order, enum options, each field over a probe set) (`events/test_parity_events.py`). |
| `record_ledger_revaluation.py` + `revaluation_oracle.ts` | The balansdagen currency revaluation (ledger.api.07): `fxExposureScope` over every settings shape, and `previewCurrencyRevaluation` over 400 seeded reskontras served by an in-memory Supabase double whose exchange_rates rows answer the closing-rate cache read (`ledger/test_parity_revaluation.py`). |
| `record_ledger_dimensions.py` + `dimensions_oracle.ts` | ledger.api.08: the dimension resolver (`normalizeLineDimensions`, `coerceDimensionsBag`, `mergeDimensionBags`, `dimensionsBagKey`), the year-boundary carry (`dimensionBagKey` with V8's sort order, `carriesObjectBalances`, `splitBalanceLines`), the Swedish dimension error messages and classes, `applyDimensionRules`/`assertMandatoryDimensions`, the SEK ladder of currency-utils.ts and `supplierInvoiceSekAmounts` (`ledger/test_parity_dimensions.py`). |
| `record_ledger_scripts.py` | ledger.script.01: runs `scripts/generate-taxonomy-registry.ts --check` in the parity copy and gzips the k2-ab-2024-09-12.json registry it guards, which `api.cli ledger generate-taxonomy-registry` reproduces byte for byte except `_meta.generator` (`ledger/test_ledger_scripts.py`). |
| `record_documents.py` + `documents_oracle.ts` | documents.api.01: core-receipt-matcher's normalizers, `calculateMerchantSimilarity`, `amountVarianceForMatch`, `calculateMatchConfidence` and the three chained over the matcher's 39 test pairs (`matchScore`); `renderChannelContextNotes`; `parseVoucherRefFromFileName`; classify.ts's `buildClassifySystem`, `buildClassifyPrompt` and `contentHash` (recorded with `--conditions react-server`); inbox-convert's inline priced-item arithmetic (`pricedInvoice`) (`documents/test_parity_documents.py`). |
| `record_banking_bulk_book.py` + `banking_bulk_book_oracle.ts` | banking.api.02's early port of bulk-book.ts: the samlingsverifikat lines bulkBookTransactions hands the RPC (manual_lines through roundOre with the merged bag; the template in both modes, the absolute-amount sum taken in doubles, parseFloat(...) or 0, the '<label>: <txTag>' line_description from slice(0, 40).trim() over surrogate cuts and JS-whitespace edges) and the dry-run preview's tx_sum / tx_sum_abs as wire JSON, over 1,500 seeded batches; the dimension policy is not run (`banking/test_parity_bulk_book.py`). |
| `record_banking_link_journal_entry.py` + `banking_link_journal_entry_oracle.ts` | banking.api.02's early port of link-journal-entry.ts: the invoice ledger update in doubles (newPaidAmount, the remaining_amount / total - paid fallback, newRemaining clamped at 0, isFullyPaid / newStatus, the invoice.paid paymentAmount) over 3,000 seeded amount / paid / remaining / total cases (`banking/test_parity_link_journal_entry.py`). |
| `record_banking_rate_limit_message.py` | banking.api.03's early port of rate-limit-message.ts: rateLimitMessages, the sv/en text of every 429 BANK_RATE_LIMITED with Node's Intl time in Europe/Stockholm (every month in sv-SE and en-GB, same-day and other-day, both DST switches, either side of Stockholm midnight and local 00:xx, the year rollover, :59.999), over 1,298 cases, and retryAfterSeconds over 314 (`banking/test_parity_rate_limit_message.py`). |
| `record_banking_api04.py` | banking.api.04: history-window.ts' historyWindowDays and dateFromDaysBefore over a V8 date-parsing corpus (day roll-over, month 13, day 00/32, expanded years) and 1,080 seeded pairs, api-client.ts' convertTransaction over 1,500 seeded transactions (parseFloat amounts, the id fallback, JS-trim blank remittance, every counterparty scheme, both code shapes) and pickAccountIdentifier, and transaction-label.ts' deriveTransactionLabel over a code corpus (`banking/test_parity_api04.py`). |
| `record_banking_api05.py` | banking.api.05: external-id.ts' amountToOre over 3,025 amounts (half-öre products such as 1.005 and 2.675, -0, numeric strings, seeded doubles and two-decimal strings) and buildStableExternalIds over 300 seeded batches of same-day, same-amount rows (`banking/test_parity_api05.py`). |
| `record_banking_api08.py` | banking.api.08: external-id.ts' reconcileStableExternalIds over 600 seeded batches (stable-id families with stored rows, the three pairing passes, longest-bridging ties, fresh-index allocation, ids outside the format) and shiftIsoDate over 550 cases (Date.UTC's 1900s years, month and day roll-over, NaN components that throw), and transaction-method.ts' classifyTransactionMethod (ported early from banking.api.09) over 1,688 phrase / code / MCC / explicit-method cases (`banking/test_parity_banking_api08.py`). |
| `record_reconciliation.py` + `reconciliation_oracle.ts` | reconciliation.api.01: bank-reconciliation.ts' `tryReconcileTransaction` over 3,016 transactions and candidate pools (each of the four passes, the direction gate, the currency gate on both sides, the 0.005 / 0.01 tolerances compared in doubles at magnitudes from 0.01 to 10^7, the 3- and 90-day windows, references of 3 and 4 UTF-16 units) and `bookResidualAndLink`'s dry run over in-memory tables (`residualDryRun`: would_book per kind and direction, the ZERO / TOO_LARGE / DIRECTION refusals, double sums rounded with roundOre) (`reconciliation/test_parity_reconciliation.py`). |
| `record_reconciliation_api02.py` + `reconciliation_oracle.ts` | reconciliation.api.02: covering-set.ts' `findExactCoveringSet` over 435 hand-built and seeded pools (the doubles' öre conversion, size and pool caps, the tie-breaks), and `linkedVoucherPick`: the bank row `autoReconcileTransactionForLinkedVoucher` hands manualLink for a one-cash-line voucher over in-memory tables, 646 cases on the 0.005 bound compared in doubles (3-decimal movements and amounts, both directions, foreign legs, two rows in the band); and the money figures over in-memory tables served by `memSupabase` (eq/in/range/order and the RPC): `reconciliationStatus` (getReconciliationStatus, 563 cases: the verifier's four-term sub-öre sums, IB floors, reversed IBs with their storno, corrections, ignored rows, junction links, foreign accounts with and without amount_in_currency), `linkSplitDryRun` (linkTransactionToVouchers with dryRun, 520 cases: multi-line sub-öre nets, given and omitted slices, every refusal message), `glAccountBalance` and `glOpeningBalanceFloor` (gl-balance.ts, 305 and 256 cases) (`reconciliation/test_parity_reconciliation.py`). |
| `record_reconciliation_api03.py` + `reconciliation_oracle.ts` | reconciliation.api.03: `skattekontoLedger`, the real getSkattekontoReconciliationStatus over in-memory tables (402 cases): each verifikat's net on 1630 as unmatched_ledger lists it (per-line roundOre in doubles over sub-öre multi-line verifikat) and ledger_balance_before_start (the balance before the history start less the 1630 lines of the verifikat a Skatteverket row links from before it) (`reconciliation/test_parity_reconciliation.py`). |
| `extract_match_batch_allocate_sql.py` | reconciliation.tests.01: DB-level parity (no TS to record). Copies Accounted's plpgsql match_batch_allocate and the SQL it calls verbatim from accounted_public_schema.sql into pg_temp twins (`services/api/src/api/tests/reconciliation/accounted_match_batch_allocate.sql`); `reconciliation/test_db_parity_match_batch_allocate.py` runs them and the port on 400 seeded cases and compares what each wrote. |
| `record_parties.py` + `parties_oracle.ts` | parties.api.01: the customer identifier display formats every customer read and export answers (`maskCustomerPersonalNumber`, `customerListIdentifier`, `looksLikeSwedishPersonalNumber`) over a seeded corpus of personnummer, org numbers, masks and junk, and GET /api/suppliers/[id]'s inline stats block (`supplierStats`, roundOre per currency) over seeded two-decimal invoice sets (`parties/test_parity_parties.py`). |
| `record_parties_scripts.py` | parties.script.01: runs `scripts/parties/eval-preclassifier.ts --no-llm` and `eval-selection.ts` (rules only; `--limit 0` and `-3` too) in the parity copy over seeded synthetic inputs and records each report file and stdout, which `api.parties.eval_preclassifier.run` / `eval_selection.run` reproduce byte for byte (`parties/test_parity_scripts.py`). |
| `record_invoicing.py` + `invoicing_oracle.ts` | invoicing.api.01: quote-status.ts' `formatQuoteNumber` (0..1099 and large values), `isQuoteExpired` and `effectiveQuoteStatus` over a grid of stored decisions, valid_until dates and absent keys plus 2,000 seeded quotes, and the refresh-exchange-rate route's SEK twin `roundOre(amount * rate.rate)` over 5,099 amounts and rates (`invoicing/test_parity_invoicing.py`). The F/PF numbering is SQL and is pinned by `invoicing/test_pg_invoice_numbering.py`. |
| `record_invoicing_peppol.py` | invoicing.api.01: peppol-bis-billing.ts' `generatePeppolBisBillingInvoice` over 660 seeded `{invoice, customer, items, company}` cases (400 built valid: every payee kind, line discounts, mixed rates, öresavrundning on and off, escaped notes and names; 260 breaking one rule each), recorded as the exact UBL string or the issue list (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_self_billed.py` + `invoicing_self_billed_oracle.ts` | invoicing.api.02's early port of self-billed-sale.ts: `resolveSelfBilledSaleDraft` over 3,000 seeded drafts (every customer type, sub-öre line totals, permitted and refused rates, absent per-line rates, mixed rates, SEK and foreign currencies, a missing rate or customer) with `@/lib/currency/riksbanken` swapped for `invoicing_self_billed_riksbanken_stand_in.ts` and a one-row Supabase double: the per-line roundOre VAT, subtotal, total, vat_rate and convertToSEK amounts, or the refusal (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_build_invoice_write.py` + `invoicing_build_invoice_write_oracle.ts` | invoicing.api.04: `buildInvoiceWriteData` over 4,000 seeded writes (every document type, customer type and per-invoice VAT override, momsregistrerad or not, mixed and refused rates, sub-öre lines and discounts, text rows, account and article overrides, periodisering, ROT / RUT / grön teknik with every personnummer source, SEK and foreign currencies) with `@/lib/currency/riksbanken` swapped for `invoicing_self_billed_riksbanken_stand_in.ts` and a Supabase double over the case's settings, accounts and articles: the invoice row, item rows and warnings, or the refusal; a freshly encrypted personnummer is recorded as `ENC(<plaintext>)` (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_editor.py` + `invoicing_editor_oracle.ts` | invoicing.api.05: voucher-preview.ts' `proposeDraftSendLines` over 1,500 seeded editor forms (cleared, absent and string numbers, text rows, sub-öre lines and discounts, customer-default rates, every treatment, momsregistrerad or not, ROT / RUT / grön teknik, foreign currencies) and `proposeCreditNoteSendLines` over 800 seeded originals, and payment-summary.ts through `paymentSummary` (buildEditorPaymentSummary projected to plain data, describeEditorPaymentSummary, paymentReason under every {lang, showOcr}, paymentTermsTexts) over 1,500 seeded payees, show flags, QR modes, customers and payment links (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_rot_rut_file.py` | invoicing.api.02's early ports of the ROT/RUT begäran: rot-rut-file.ts' `buildRotRutFile` over 1,500 seeded files (the exact HUS XML, the ärenden amounts, every blocker incl. mixed payment years and the 100-ärende cap, the deadline warnings), gron-teknik-claim.ts' `evaluateGronTeknikClaim` over 1,500 seeded invoices, and customer-share.ts' `invoiceCustomerOutstanding` over 3,000 totals, deductions, reclaims and paid amounts; plaintext or undecryptable personnummer, so no key is involved (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_api03.py` | invoicing.api.03: apply-supplier-payment.ts' `planSupplierBankMatch` over 4,000 seeded bank rows and supplier invoices (öre, one-krona and fee bands up to and past RESIDUAL_MAX_AMOUNT, part-paid, foreign with and without a rate or amount_sek, booked and never-booked under both methods), batch-allocation-preview.ts' `buildBatchAllocationPreview` over 2,000 seeded batches (id order, 3740 and 7960/3960 legs, unusable rates, missing rows, the throws), and backfill-invoice-payment-rows.ts' `planInvoicePaymentBackfill` (2,000) and `settlementSekFromLines` (1,500) (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_api07.py` | invoicing.api.07: late-payment-interest.ts' `calculateLatePaymentInterest` (dröjsmålsränta) over 3,004 seeded amounts, due and as-of dates (every referensränta period and switch date, before the table, leap days, unparsable dates) and overrides (0, fractions, none); a negative amount is recorded as the throw (`invoicing/test_parity_invoicing.py`). |
| `record_invoicing_api09.py` + `invoicing_peppol_inbound_oracle.ts` | invoicing.api.09: peppol-inbound-ubl.ts' `parseUblJsonDocument` with peppol-inbox-delivery.ts' `peppolDocumentToExtraction` on what it read (`readAndExtract`), over the Qvalia sandbox invoice, 2,500 seeded messages in the xml2js and OASIS renderings (envelopes, lists and bare roots; number texts StringToNumber reads every way, numeric `_` values, sub-öre prices times fractional quantities, fractional VAT percents, payable rounding, giro lengths, IBAN/BIC, ICD and non-ICD endpoint schemes, billing references, attachments) and 40 non-UBL inputs; and peppol-registration.ts' `preparePeppolParticipant` over 1,500 seeded org numbers, personnummer, entity types, names and cities (`invoicing/test_parity_peppol_inbound.py`). Recorded against the pinned copy (b0b481b9d); do not re-run setup.sh before the re-pin in FOLLOWUPS. |
| `record_invoicing_api12.py` + `invoicing_supplier_matching_oracle.ts` | invoicing.api.12: supplier-invoice-matching.ts' `findSupplierInvoiceMatch` (the matched invoice reduced to its id) over 5,000 seeded bank rows and pools of zero to four supplier invoices: every status, remaining amounts of 0, -1, null and part-paid, payment references with separators and non-ASCII digits, amounts on either side of the 0.005 and 5.00 bounds as doubles, SEK/EUR/NOK with and without amount_sek, total_sek (pro-rated) and rates, window edges, missing and unparsable dates, empty windows, giro numbers and names with short words, punctuation and non-ASCII letters, and same-amount twins (ambiguous) (`invoicing/test_parity_invoicing.py`). Recorded against the pinned copy (b0b481b9d); do not re-run setup.sh before the re-pin in FOLLOWUPS. |
| `services/api/src/api/tests/parity/conftest.py` | The Python side: the `parity_fixture` loader and the `assert_parity` exact compare. |

## Recording

```bash
docs/port/tools/parity/setup.sh        # once, and again whenever accounted-src moves; --force reruns npm ci

node docs/port/tools/parity/run.mjs <module> <export> <fixture.json> --out <expected.json.gz>
```

- `<module>` can take three forms:
  - a path inside the Accounted copy, such as `src/lib/bookkeeping/ore-rounding.ts`;
  - an absolute path;
  - `parity:<file>`, which names a file in this directory, such as `parity:idioms.ts`.
- `<export>` names the function to call. `default` calls the default export, and `a.b` calls a member of an exported object. Async functions are awaited.
- The fixture has the form `{"cases": [{"args": [...]}, ...]}`. Each case's `args` are spread into one call.
- Without `--out`, the recording goes to stdout. A `.gz` suffix writes gzip with mtime 0, so a re-record against the same Accounted commit is byte-identical. Commit the `.gz`.
- `--conditions react-server` is passed through to tsx. Some Accounted modules need it, as Accounted's own `apiskill` scripts do.
- `--dir <copy>` or `PARITY_DIR` points the runner at a different copy.
- `TZ` defaults to UTC in the child, so Date results do not depend on the machine.
- Only pure functions can be recorded. Functions that need the database get DB-level parity instead (PLAN §6.2, third bullet).

### Encoding

The encoding is the same in both directions: fixture args are revived with it, and results are written with it. Object keys are sorted, and each case goes on its own line.

| JS value | JSON |
| --- | --- |
| finite non-zero number | a plain JSON number, in shortest round-trip digits (the same digits Python `repr` prints) |
| `-0`, `NaN`, `±Infinity` | `{"$num": "-0"}`, `{"$num": "NaN"}`, `{"$num": "Infinity"}` |
| `Date` | `{"$date": "<toISOString()>"}`, or `"Invalid Date"` for an invalid date |
| `bigint` | `{"$bigint": "123"}` |
| decimal.js, big.js or BigNumber | `{"$decimal": "<toString()>"}` (results only) |
| `undefined` | `{"$undefined": true}` |
| `Map` / `Set` | `{"$map": [[k, v], ...]}` / `{"$set": [...]}` |
| a thrown error | the result is `{"$throws": {"name", "message"}}` |

A Python generator writes inputs with `json.dumps` of floats, which gives shortest digits too, and tags `-0.0`, `nan` and `inf` itself. `record_money.py` has an `encode()` helper for this.

## Testing a port against a recording

Store recordings under `services/api/src/api/tests/parity/<module>/`, where `<module>` is the manifest module that owns the TS, and name the test files `test_parity_<name>.py`:

```python
from api.bookkeeping.ore_rounding import ore_settlement_residual

def test_ore_settlement_residual_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(ore_settlement_residual, parity_fixture("bookkeeping/ore_settlement_residual.expected.json.gz"))
```

- `parity_fixture(path)` decodes the tags above.
  - Numbers come back as `Decimal`. Integers come back as `int`.
  - Dates come back as aware UTC `datetime`, `undefined` as `UNDEFINED`, and a throw as `Throws`.
- `assert_parity(fn, fixture, args=None, signed_zero=True, max_report=20)` calls `fn(*case.args)` for every case. It fails with the first differences and the total count.
  - `args` maps the recorded args onto the Python signature when the two differ, for example an options object that becomes kwargs.
- The comparison is exact.
  - Numbers compare by `Decimal` value, so `0.5` equals `0.50`. Nothing is tolerated.
  - A `float` from the port is a mismatch.
  - The sign of zero is compared unless `signed_zero=False`.
  - Objects must have the same keys. A key recorded as `undefined` may be missing or `None`.
  - Pydantic models and dataclasses are compared as dicts.
  - A recorded `$throws` requires the port to raise.
- Loop over all the cases inside one test. Do not parametrize 100k cases.
- Parity tests are pure functions, so `tests/parity/conftest.py` replaces the session database fixture with a no-op.

`parity_diff(actual, expected)` returns the list of differences. Use it in scratch scripts, for example to check that a broken port really fails.

## Porting money math so it passes

Accounted computes in IEEE-754 doubles. Where the TS rounds, the port must land on the same double:

- `api.money.js_round2(x)` reproduces `Math.round(x * 100) / 100`, including its flaws: `js_round2(1.005) == 1`.
- `api.money.round_ore(x)` reproduces `roundOre`.
- `round_ore_double` is the float-in, float-out form, for ports that keep the TS's arithmetic, as `ore_settlement_residual` does.
- Convert at the boundaries only, with `to_double` and `from_double`. The Decimal you return carries the shortest round-trip digits, the digits JS `String(n)` prints. Never call `Decimal(some_float)`.
- `js_math_round` is JS `Math.round`. Do not use `math.floor(v + 0.5)`: it is wrong at 0.49999999999999994, at odd integers past 2^52, and for `-0`.

Before calling a port done, break it once and watch the parity test fail. For example:
- the literal `floor(v + 0.5)` fails 96 cases of `js_round2.expected.json.gz`;
- a Decimal `quantize(ROUND_HALF_UP)` fails 2,511 cases of `round_ore`.

## The worked example

```bash
docs/port/tools/parity/setup.sh
python3 -I docs/port/tools/parity/record_money.py
cd services/api && FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/parity -q
```

The example records these fixtures:

| Fixture | TS | Python | Cases |
| --- | --- | --- | --- |
| `platform/js_round2.expected.json.gz` | `parity:idioms.ts#mathRound2` | `api.money.js_round2` | 100,000 |
| `platform/round_ore.expected.json.gz` | `src/lib/money.ts#roundOre` | `api.money.round_ore` | 100,000 |
| `bookkeeping/ore_settlement_residual.expected.json.gz` | `src/lib/bookkeeping/ore-rounding.ts#oreSettlementResidual` | `api.bookkeeping.ore_rounding.ore_settlement_residual` | 30,000 |
| `bookkeeping/ore_rounding_line.expected.json.gz` | `src/lib/bookkeeping/ore-rounding.ts#oreRoundingLine` | `api.bookkeeping.ore_rounding.ore_rounding_line` | 408 |

The value set mixes several kinds of input:
- seeded random amounts: öre, three and four decimals, log-uniform doubles from 1e-6 to 1e15, products, VAT shares and sums of lines;
- every `.xx5` tie at magnitudes from 0 to 10^13, with both signs;
- the 40 doubles either side of the ties at 0.005, 0.015, 1.005, 2.675 and 10.075;
- `x * 100` landing on 2^52 ± 6 and 2^53 ± 6;
- signed zero, subnormals, `MAX_VALUE`, `±Infinity` and `NaN`.

The settlement pairs pay the owed amount rounded, floored, ceiled, exact, ±1 krona, ±0.99, with drift, and in quarters.
