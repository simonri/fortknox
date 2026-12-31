"""Request schemas of the Arkiv routes (the zod schemas declared in each src/app/api/arkiv route)."""

from typing import Annotated, Literal

from api.arkiv.search import SEARCH_LIMIT_DEFAULT, SEARCH_LIMIT_MAX, SEARCH_QUERY_MAX, SEARCH_QUERY_MIN
from api.common.zod import OMIT, ZCoerceInt, ZodModel, ZString, gte, lte, max_len, min_len, trim, uuid

type Year = Annotated[ZCoerceInt, gte(2000), lte(2100)]


class DocumentsQuery(ZodModel):
  q: Annotated[ZString, trim(), max_len(200)] = OMIT
  year: Year = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(500)] = 200
  folder: Annotated[ZString, max_len(32)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0), lte(1_000_000)] = 0


class FoldersQuery(ZodModel):
  year: Year = OMIT


class FactsQuery(ZodModel):
  subject_kind: Literal["company", "agreement", "party"] = "company"
  subject_id: Annotated[ZString, uuid()] = OMIT


class RevertFactBody(ZodModel):
  reason: Annotated[ZString, trim(), min_len(1), max_len(500)]


class CloseFindingBody(ZodModel):
  resolution: Literal["applied", "dismissed"]
  # Why a document_expected finding was dismissed; remembered so it is never asked again.
  note: Literal["not_exists", "not_applicable"] = OMIT


class SearchQuery(ZodModel):
  q: Annotated[ZString, trim(), min_len(SEARCH_QUERY_MIN), max_len(SEARCH_QUERY_MAX)]
  kinds: Annotated[ZString, max_len(40)] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(SEARCH_LIMIT_MAX)] = SEARCH_LIMIT_DEFAULT
