"""Request schemas of the documents routes (the zod schemas declared in each src/app/api/documents route)."""

from typing import Annotated, Literal

from api.common.zod import OMIT, ZNumber, ZodModel, ZString, max_len, min_len, refine, trim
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


class PipelineQuery(ZodModel):
  advance: Literal["1", "0"] = OMIT
