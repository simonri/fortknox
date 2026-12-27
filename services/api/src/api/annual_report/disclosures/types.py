"""The disclosure matrix (src/lib/bokslut/arsredovisning/disclosures/types.ts): every requirement the årsredovisning must meet,
as data. A requirement names its source (ÅRL paragraph, K3 point), when it applies (framework, size class, a fact in the books,
or the user's answer) and how it is met:
  - generated: from the books, nothing to answer;
  - typed: the user writes the text (or picks one of the given choices);
  - confirmed: the user confirms a statement the product prints or relies on.

A phase adds to the matrix with a requirement list per scope, concatenated in evaluation.py (DISCLOSURE_REQUIREMENTS), and with
one optional field per fact in DisclosureFacts (facts.py); a missing field means "not known from the books".
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, TypedDict

from api.annual_report.disclosures.facts import DisclosureFacts

type DisclosureFramework = Literal["k2", "k3"]
type DisclosureSize = Literal["smaller", "larger"]
# Where the requirement is met in the document.
type DisclosurePlacement = Literal["management_report", "principles", "note"]
type DisclosureProducer = Literal["generated", "typed", "confirmed"]
# applies: from the books, the form or the profile; ask: the user must say whether it applies (answer.applies);
# not_applicable: nothing to disclose.
type DisclosureApplicability = Literal["applies", "ask", "not_applicable"]
type DisclosureStatus = Literal["met", "missing", "not_applicable", "unsupported"]
# Whether this is the first year the company applies K3 (K3 35.3), from the per-year framework record and the profile:
#   - not_first: the previous year was prepared under K3;
#   - new_company: the company's first financial report (no earlier year under any framework);
#   - after_k2: the previous year was prepared under K2 (not supported yet: AR-K3-FIRST-YEAR-UNSUPPORTED);
#   - unknown: neither the records nor the profile say.
type K3FirstYearStatus = Literal["not_first", "new_company", "after_k2", "unknown"]


class DisclosureAnswer(TypedDict, total=False):
  """The user's answer for one requirement (arsredovisning_narratives.disclosure_answers)."""

  # The answer to the requirement's question, for 'ask' requirements.
  applies: bool | None
  # Typed text.
  text: str | None
  # One of the requirement's choices.
  choice: str | None
  # The user confirmed the statement.
  confirmed: bool


type DisclosureAnswers = Mapping[str, DisclosureAnswer]


@dataclass(frozen=True)
class DisclosureChoice:
  value: str
  label: str
  # What the document prints for this choice. None asks for typed text as well; an empty string prints nothing (an answer,
  # not a disclosure).
  text: str | None


@dataclass(frozen=True)
class DisclosureContext:
  framework: DisclosureFramework
  size: DisclosureSize
  facts: DisclosureFacts
  answers: DisclosureAnswers = field(default_factory=dict)
  # K3 only; None means not known (a requirement reading it treats it as unknown).
  first_year: K3FirstYearStatus | None = None


@dataclass(frozen=True)
class Unsupported:
  """Not supported yet: when `when` holds the requirement blocks the version with this code, whatever the answer (fail
  closed)."""

  code: str
  message: str
  when: Callable[[DisclosureContext, DisclosureAnswer], bool]


@dataclass(frozen=True, kw_only=True)
class DisclosureRequirement:
  # Stable id: the key of the answer, never renamed once shipped.
  id: str
  # Completeness code when the requirement is not met (stable).
  code: str
  # The heading (förvaltningsberättelse), note title or principle label, as printed.
  title: str
  # The K3 taxonomy (fdr) concept the printed text is tagged with in iXBRL, where one exists.
  concept: str | None = None
  # The law and the K3 points behind it.
  sources: tuple[str, ...]
  frameworks: tuple[DisclosureFramework, ...] = ("k3",)
  sizes: tuple[DisclosureSize, ...] = ("smaller", "larger")
  placement: DisclosurePlacement
  producer: DisclosureProducer
  # Met by a field or a check that already exists (named here); the matrix lists it for completeness.
  existing: str | None = None
  # The question the user answers when applicability is 'ask'.
  question: str | None = None
  # What the user types (typed requirements).
  text_label: str | None = None
  # The statement the user confirms (confirmed requirements).
  confirmation: str | None = None
  choices: tuple[DisclosureChoice, ...] = ()
  applicability: Callable[[DisclosureContext], DisclosureApplicability]
  # A fact-based hint shown with the question.
  hint: Callable[[DisclosureContext], str | None] | None = None
  # Typed or confirmed: the books already answer it (a fact another phase feeds), nothing to ask. Generated: whether the
  # generator could produce it from the books; False leaves the requirement missing.
  satisfied_by_facts: Callable[[DisclosureContext], bool] | None = None
  # The document text when met; None prints nothing.
  render: Callable[[DisclosureContext, DisclosureAnswer], str | None] | None = None
  # The text printed when the user answered that it does not apply (None: nothing).
  render_none: str | None = None
  unsupported: Unsupported | None = None
  # Why the requirement cannot be met yet, in the user's words (unmet).
  missing_message: str


class DisclosureChoiceData(TypedDict):
  value: str
  label: str
  text: str | None


class DisclosureEvaluation(TypedDict):
  id: str
  code: str
  title: str
  # The K3 taxonomy concept of the printed text (None: none).
  concept: str | None
  sources: list[str]
  placement: DisclosurePlacement
  producer: DisclosureProducer
  applicability: DisclosureApplicability
  status: DisclosureStatus
  # What the document prints for this requirement (None: nothing of its own).
  content: str | None
  # The message when missing or unsupported.
  message: str | None
  # For the editor: what the user is asked.
  question: str | None
  text_label: str | None
  confirmation: str | None
  choices: list[DisclosureChoiceData]
  hint: str | None
  # Met by an existing field or check (the matrix lists it, the editor does not ask).
  existing: str | None
