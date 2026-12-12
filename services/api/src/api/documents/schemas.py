"""Request schemas of the documents routes (the zod schemas declared in each src/app/api/documents route)."""

from typing import Annotated, Literal

from api.common.zod import OMIT, ZInt, ZNumber, ZodModel, ZString, gte, max_len, min_len, refine, trim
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


class CreateUploadBody(ZodModel):
  """POST /documents/uploads. size_bytes is the browser's own report: the route that takes the upload re-measures the
  bytes, so this only refuses the obviously oversized or unsupported before a URL is handed out. file_name must be
  sent identically here and to that route: it is part of the reserved storage key."""

  file_name: Annotated[ZString, trim(), min_len(1), max_len(255)]
  mime_type: Annotated[ZString, trim(), max_len(120)]
  size_bytes: Annotated[ZInt, gte(1)]
