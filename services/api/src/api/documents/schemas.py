"""Request schemas of the documents routes (the zod schemas declared in each src/app/api/documents route)."""

from typing import Annotated, Literal

from api.common.api_schemas._shared import Uuid
from api.common.zod import OMIT, ZCoerceInt, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, refine, trim
from api.documents.classify.taxonomy import DocType


class AdmissionBody(ZodModel):
  """POST /documents/{id}/admission: `{ decision: 'admit' | 'discard', reason? }`."""

  decision: Literal["admit", "discard"]
  reason: Annotated[ZString, trim(), max_len(500)] = OMIT


class ClassificationBody(ZodModel):
  """POST /documents/{id}/classification: `{ doc_type }`, one of DOC_TYPES."""

  doc_type: DocType


type FieldName = Annotated[ZString, min_len(1), max_len(64)]
type FieldValue = Annotated[ZString, max_len(2000)] | ZNumber | None


class ExtractionFieldsBody(ZodModel):
  """POST /documents/{id}/extraction/fields: `{ fields: { name: value } }`, not empty."""

  fields: Annotated[dict[FieldName, FieldValue], refine(lambda fields: len(fields) > 0, "fields must not be empty")]


class LinksBody(ZodModel):
  """POST /documents/{id}/links: `{ target_kind, target_id }`."""

  target_kind: Literal["party", "agreement", "asset"]
  target_id: Uuid


class PipelineQuery(ZodModel):
  advance: Literal["1", "0"] = OMIT


class SearchQuery(ZodModel):
  """GET /documents/search: q trimmed, 2-200 chars; limit coerced to an int 1-50, default 20."""

  q: Annotated[ZString, trim(), min_len(2), max_len(200)]
  limit: Annotated[ZCoerceInt, gte(1), lte(50)] = 20
