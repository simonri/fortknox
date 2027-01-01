/**
 * Oracle for the pure parts of staging that agent.api.11 part 1 ported with the v1 stage mode: risk tiers, the unattended ceiling's prices,
 * the preview token, a proposal's task state, number and v1 view, and the staging refusals. Recorded by record_agent_api11_staging.py.
 */

import {
  isPreviewToken,
  MALFORMED_PREVIEW_TOKEN_MESSAGE,
  operationPreviewToken,
  PREVIEW_TOKEN_HEADER,
} from "@/lib/operations/preview-token";
import { operationNumberField } from "@/lib/pending-operations/operation-number";
import {
  getRiskLevel,
  OPERATION_RISK_TIERS,
  PENDING_OPERATION_TYPES,
  requiresWebApproval,
  WEB_ONLY_APPROVAL_TYPES,
  webOnlyRefusalCode,
} from "@/lib/pending-operations/risk-tiers";
import { assertNoPlaintextPersonnummer } from "@/lib/pending-operations/staging-pii-guard";
import {
  PENDING_OPERATION_TASK_STATES,
  pendingOperationTaskState,
  TERMINAL_TASK_STATES,
} from "@/lib/pending-operations/task-state";
import {
  type TransactionClaim,
  transactionAlreadyStagedRefusal,
} from "@/lib/pending-operations/transaction-claims";
import { exceedsUnattendedLimit } from "@/lib/pending-operations/unattended-limit";
import {
  PENDING_OPERATION_STATUSES,
  PENDING_OPERATION_VIEW_COLUMNS,
  PENDING_OPERATION_VIEW_EXAMPLE,
  PendingOperationView,
  type PendingOperationViewRow,
  toPendingOperationView,
} from "@/lib/pending-operations/view";

export const tables = () => ({
  tiers: OPERATION_RISK_TIERS,
  types: PENDING_OPERATION_TYPES,
  webOnly: [...WEB_ONLY_APPROVAL_TYPES].sort(),
  statuses: PENDING_OPERATION_STATUSES,
  taskStates: PENDING_OPERATION_TASK_STATES,
  terminal: [...TERMINAL_TASK_STATES].sort(),
  viewColumns: PENDING_OPERATION_VIEW_COLUMNS,
  viewExample: PENDING_OPERATION_VIEW_EXAMPLE,
  viewFields: Object.fromEntries(
    Object.entries(PendingOperationView.shape).map(([key, field]) => [
      key,
      field.description ?? null,
    ]),
  ),
  tokenHeader: PREVIEW_TOKEN_HEADER,
  malformedToken: MALFORMED_PREVIEW_TOKEN_MESSAGE,
});

export const approval = (
  type: string,
  params: Record<string, unknown> | null,
) => ({
  risk: getRiskLevel(type, params ?? undefined),
  web: requiresWebApproval(type, params),
  refusal: webOnlyRefusalCode(type),
});

export const ceiling = (
  actorType: string,
  limit: number | null,
  operationType: string,
  previewData: unknown,
) => exceedsUnattendedLimit({ actorType, limit, operationType, previewData });

export const token = (
  id: string,
  volatilePreviewKeys: string[] | null,
  companyId: string,
  input: unknown,
  preview: Record<string, unknown>,
) => {
  const operation = {
    id,
    volatilePreviewKeys: volatilePreviewKeys ?? undefined,
  };
  return operationPreviewToken(operation, companyId, input, preview);
};

export const tokenShape = (value: string) => isPreviewToken(value);

export const view = (row: PendingOperationViewRow) => ({
  view: toPendingOperationView(row),
  taskState: pendingOperationTaskState(row),
  number: operationNumberField(row),
});

export const personnummer = (payload: Record<string, unknown>) => {
  try {
    assertNoPlaintextPersonnummer(payload, "params");
    return null;
  } catch (error) {
    return (error as Error).message;
  }
};

export const claimed = (claims: TransactionClaim[]) => {
  const error = transactionAlreadyStagedRefusal(claims) as Error &
    Record<string, unknown>;
  return {
    message: error.message,
    code: error.code,
    remediation: error.remediation,
    details: error.details,
  };
};
