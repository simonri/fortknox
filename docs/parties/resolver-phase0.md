# Parties, phase 0: measure before building

Carried over from Accounted's `scripts/parties/README.md` (parties.script.01). The measurements below are
Accounted's, taken on its production data in September 2026; Fortknox has not re-measured them. The tools that
produced them are ported as `api.cli parties` commands (run from `services/api`):

```sh
uv run python -m api.cli parties draw-golden-set --out dev_docs/parties/golden/golden-<date>.jsonl
uv run python -m api.cli parties draw-selection-gold --out dev_docs/parties/golden/selection-<date>.jsonl
uv run python -m api.cli parties eval-preclassifier --golden dev_docs/parties/golden/golden-<date>.jsonl [--no-llm] [--batch 25]
uv run python -m api.cli parties eval-selection --gold dev_docs/parties/golden/selection-<date>.jsonl [--llm] [--limit 300]
```

The phase made the resolver measurable, so that the model steps in later phases can be judged against labelled data
instead of opinions. It changed no product behaviour. It needs `pg_trgm` for the trigram blocking of counterparty
keys, which is in Fortknox's baseline (`extensions.similarity`).

## The golden set (never in git)

The draws return customer voucher text, which can contain person names. The drawn rows, the labels and the reports
live in `dev_docs/parties/golden/`, which is gitignored. Only aggregates and this vocabulary are versioned.

The draws read the database the API's settings point at, in a transaction that is rolled back. Accounted keyed the
descriptions with SQL `normalize_counterparty_key()`. Fortknox has no SQL copy of that function, so the draws key the
descriptions with its Python mirror, `normalize_counterparty_name`, which is what the resolver keys with. The rest of
the SQL is Accounted's, unchanged.

The labeller adds an `id` and a `label` to each drawn key. `eval-preclassifier` reads those two fields.

Label vocabulary for the pre-classifier, one per key:

| label | meaning | example |
|---|---|---|
| `party` | a real counterpart the company pays or invoices | `Levfakt Beijer Byggmaterial AB (2089)`, `Loopia` |
| `category` | an expense description with no counterpart in it | `Inköp av varor`, `Banktjänster`, `Fika` |
| `payroll` | salary, benefits, expense claims to a person | `Löneutbetalning: 2024.M.01 - anställd: 5` |
| `adjustment` | periodisering, kostnadsföring, omföring, lagerförändring | `Periodisering av leverantörsfaktura 1311` |
| `authority` | Skatteverket, Bolagsverket, Transportstyrelsen, kommun | `Bolagsverket ändra bolagsordning` |
| `bank` | bank fees and bank products | `Baspaket Bank`, `Avgift Amex` |
| `intermediary` | payment rail or marketplace, not the counterpart | `Klarna`, `Stripe`, `Zettle`, `AmazonMktplc` |
| `unsure` | cannot tell from the text alone | |

A key whose text names a vendor but is booked as a category still gets `party`. The resolver decides identity; the
account comes from the ledger.

Edge rules settled with Accounted's founder on 2026-09-02, after the first labelling round:

- State fees and taxes where the counterpart is fixed are `authority`. That covers Bolagsverket registration fees,
  Skatteverket and Transportstyrelsen vehicle tax. A kommun or a state company that invoices for a service is a
  `party` like any supplier.
- A marketplace or payment processor that the company actually pays is a `party`. Examples are Amazon Marketplace
  purchases and Stripe or Amex fees. `intermediary` is reserved for a rail that only carries someone else's money:
  Klarna, Swish and Zettle payouts, and "försäljning via" lines.
- A card-platform line that carries an employee's name is a `party`, for example Pleo or Google Ads with the
  cardholder appended. The name is the cardholder, not the counterpart.
- Insurance and pension premiums are `party`. The insurer is the counterpart, whatever the 74xx account says.

## Measured on Accounted's production, 2026-09-02

- **Keys:** 113,032 imported expense vouchers across 385 real companies. 99.5% yield a key, and 71% belong to a key
  that repeats within the company.
- **Payee identity:** 365 suppliers have an established bankgiro on two or more documents. 13 of them (3.6%) carry
  two established bankgiro numbers, on average 29 days apart. That looks like parallel accounts or OCR variance, not
  changes over time. 8.4% have any second value at all.
- **Consequence:** a new bankgiro is rare enough to warrant a "verify" sentence, never a block. A value must be seen
  on two documents before it counts as known.

## Pre-classifier shadow evaluation, 2026-09-02

`eval-preclassifier` scores three routers on the same 180 held-out keys. 20 rows, chosen by md5 of the key, serve as
few-shot examples and are never scored. Rows the founder marked `unsure` always receive a label, so the honest number
is the one that excludes them.

| Router | Strict agreement | Excluding founder-unsure | Party TPR | Party TNR |
|---|---|---|---|---|
| Rules v0, lexicon from BAS account names | 0.917 | 0.965 | 0.992 | 0.930 |
| Rules v0, lexicon incl. BAS descriptions | 0.911 | 0.959 | 0.984 | 0.930 |
| Sonnet 5 on Bedrock EU, zero-shot | 0.861 | 0.906 | 0.906 | 0.977 |
| Sonnet 5 on Bedrock EU, 20 founder examples | 0.878 | 0.924 | 0.930 | 0.977 |

Two caveats:

- The rules were written after the labels were seen, so their score is optimistic. The model scores are honest.
- Most of the remaining disagreements are definitions, not errors:
  - whether a Bolagsverket fee is `authority` or `intermediary`;
  - whether a marketplace or payment processor (Amazon Marketplace, Stripe, Amex fees) is `party` or `intermediary`;
  - whether a card-platform line with a person's name (Pleo, Google Ads) is `party` or `payroll`;
  - whether a pension insurance premium is `party` or `payroll`.

  Settle those in the vocabulary above, relabel the handful of rows, and re-run.

The rules use the account-name lexicon by default (`api.parties.classify`). BAS description tokens would make Google
and Facebook look generic, because the descriptions name them as examples. The model's remaining party misses are
text with a person's name or a card descriptor. Those are exactly the cases where a hard key from a document would
decide instead.

## Selection-step evaluation against document-anchored truth, 2026-09-02

`eval-selection` scores the selection step without human labels. The selection step decides which similar keys in
the same company are the same party. Every key in the set has an org number that OCR read from an invoice linked to
its voucher, so two keys are the same party exactly when their org numbers agree. Keys mapping to several org numbers
are excluded. The draw (`draw-selection-gold`) had 225 anchors and 1,038 candidate pairs (747 same, 291 different).
44 anchors had no true match.

The model selector is opt-in (`--llm`). It sends the same voucher text that the production categorizer already
sends to the configured AI provider. Run it only with an AI configuration you have checked.

| Selector | Pair precision | Pair recall | Non-match recall | Anchors fully right | "None" precision / recall |
|---|---|---|---|---|---|
| Rules (same core name) | 0.909 | 0.776 | 0.801 | 0.547 | 0.40 / 0.86 |
| Sonnet 5 on Bedrock EU, zero-shot | 0.910 | 0.904 | 0.770 | 0.756 | 0.68 / 0.77 |

**False merges.** Both selectors merge these pairs:

- "Levfakt Fortnox (325)" with "Levfakt Fortnox (154)";
- "Vattenfall Kundservice" with "Vattenfall Eldistribution";
- "Jämtkraft" with "Jämtkraft" under another org number.

They are different legal entities that share a trade name, or OCR variance in the org number. Text cannot separate
them and should not try. The hard key from the document is the referee, which is exactly the resolver's precedence
order.

**What the model catches that the rules miss:** "lån themax" versus "lån från themax", and paraphrases with a changed
word order.

One caveat: sales-side vouchers ("kundbet ...") contribute noisy truth, because the org number on the linked document
can be the customer's. The next draw should restrict to expense-side vouchers.

Cost: about 1,300 input tokens per anchor, 298k tokens for the run.

## Still open at the end of the phase (Accounted, September 2026)

- **SCB access.** The free Företagsregistret API carries F-skattstatus, Momsstatus and Arbetsgivarstatus. Access was
  requested by email and credentials were pending. Fortknox's SCB client is `api.parties.scb`.
- **Agreement bars.** The pre-classifier and selection bars (0.85 on the labelled set) are for the phase-1 shadow
  harness to enforce.

Accounted's observed-party timeout benchmark (`scripts/parties/benchmark-observed.ts`,
`seed-observed-benchmark.ts`, `observed-benchmark.md`) is not carried over. It measured Supabase PostgREST's
eight-second limit and RLS cost on Accounted's staging project. See `docs/port/DECISIONS.md`, 2026-11-17,
parties.script.01.
