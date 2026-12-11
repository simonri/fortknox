"""How a Swedish invoice prints its payment due date, for the extraction prompts that read one (port of
src/lib/documents/due-date-labels.ts, ported early by documents.delta.02): the Inkorg's invoice reader and the Arkiv
schemas in extract/schemas. An invoice that said only "Oss tillhanda: 25-11-2026" came back with no due date, so the
supplier's terms were used in its place. One wording for both readers.
"""

DUE_DATE_LABELS = (
  "Förfallodatum",
  "Förfaller",
  "Oss tillhanda",
  "Oss tillhanda senast",
  "Betalas senast",
  "Att betala senast",
  "Sista betalningsdag",
)

_QUOTED_LABELS = ", ".join(f'"{label}"' for label in DUE_DATE_LABELS)

# The rule text: what the label means and how a day-first date is written out.
DUE_DATE_RULE = (
  f'the date the payment must reach the seller, however it is labelled: {_QUOTED_LABELS} or "Due date". '
  + "On a Swedish or European document a numeric date is day first: 25-11-2026, 25.11.2026 and 25/11/2026 are all 2026-11-25."
)

__all__ = ["DUE_DATE_LABELS", "DUE_DATE_RULE"]
