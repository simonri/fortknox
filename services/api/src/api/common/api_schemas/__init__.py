"""Request schemas of lib/api/schemas.ts (PLAN 4.9: Zod schemas become pydantic, on api.common.zod).

The TS export names are kept, one submodule per section of the TS file, so later modules import a schema by the
name their TS route used: `from api.common.api_schemas.invoices import CreateInvoiceSchema`. AuditTrailQuerySchema
lives in api.audit.schemas (ported early by platform.api.01).
"""
