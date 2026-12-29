"""The formation package's catalogue without the builders (port of src/lib/formation/documents/catalog.ts): which
documents exist, in which formats, and when each applies. The builders stay in the package's `service.py`."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal, TypeGuard, get_args

from api.corporate.formation.answers import Answers, founders

type FormationDocumentSlug = Literal["verksamt", "bolagsordning", "stiftelseurkund", "styrelseprotokoll", "aktiebok", "skatteverket", "bank", "aktieagaravtal"]
FORMATION_DOCUMENT_SLUGS: Final[tuple[FormationDocumentSlug, ...]] = get_args(FormationDocumentSlug.__value__)
type FormationDocumentFormat = Literal["pdf", "docx"]


def _always(_answers: Answers) -> bool:
  return True


def _two_founders(answers: Answers) -> bool:
  return len(founders(answers)) >= 2


@dataclass(frozen=True, slots=True)
class FormationCatalogEntry:
  slug: FormationDocumentSlug
  formats: tuple[FormationDocumentFormat, ...]
  available: Callable[[Answers], bool] = _always

  @property
  def title_key(self) -> str:
    """i18n key for the document's name in the UI."""
    return f"formation.documents.{self.slug}"


FORMATION_CATALOG: Final[tuple[FormationCatalogEntry, ...]] = (
  FormationCatalogEntry("verksamt", ("pdf",)),
  FormationCatalogEntry("bolagsordning", ("pdf", "docx")),
  FormationCatalogEntry("stiftelseurkund", ("pdf", "docx")),
  FormationCatalogEntry("styrelseprotokoll", ("pdf", "docx")),
  FormationCatalogEntry("aktiebok", ("pdf", "docx")),
  FormationCatalogEntry("skatteverket", ("pdf",)),
  FormationCatalogEntry("bank", ("pdf",)),
  # Only meaningful between two or more founders.
  FormationCatalogEntry("aktieagaravtal", ("pdf", "docx"), _two_founders),
)


def is_formation_document_slug(value: str) -> TypeGuard[FormationDocumentSlug]:
  return value in FORMATION_DOCUMENT_SLUGS
