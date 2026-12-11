/**
 * Oracle for tenancy.api.08 (part 1): src/lib/permissions/doors.ts, preset-exceptions.ts, mandate.ts and shadow.ts's
 * pure exports. Recorded by docs/port/tools/parity/record_tenancy_permission_doors.py into
 * services/api/src/api/tests/parity/tenancy/:
 *
 *   permission_doors_values.expected.json.gz    doorsValues(): every door table as ordered entries (the session rules'
 *                                               order decides ties), the door classes and the preset exception lists
 *   permission_session_doors.expected.json.gz   sessionDoors(key): sessionRuleForKey, sessionRouteDoor and
 *                                               sessionRequestDoor over a route key and its concrete path
 *   permission_other_doors.expected.json.gz     otherDoors(op, endpoint, pendingType): operationDoor, v1EndpointDoor,
 *                                               pendingTypeDoor and scopeDoorSpec over synthetic doors
 *   permission_preset_exception.expected.json.gz presetExceptionFor(method, pathname, role)
 *   permission_mandate.expected.json.gz         deriveMandate(key)
 *   permission_tool_failure.expected.json.gz    todayFromToolFailure(err, staging) over error codes
 */

import type { ApiKeyScope } from "@/lib/auth/scope-catalog";
import {
  DOOR_SPECS,
  OPERATION_DOORS,
  type OperationLike,
  OUTSIDE,
  operationDoor,
  PENDING_APPROVAL_DOORS,
  PENDING_TYPE_DOORS,
  pendingTypeDoor,
  SCOPE_DOORS,
  SESSION_DOOR_RULES,
  scopeDoorSpec,
  sessionRequestDoor,
  sessionRouteDoor,
  sessionRuleForKey,
  V1_DOORS,
  type V1EndpointLike,
  v1EndpointDoor,
} from "@/lib/permissions/doors";
import { deriveMandate, type MandateKey } from "@/lib/permissions/mandate";
import {
  PRESET_EXCEPTIONS,
  presetExceptionFor,
} from "@/lib/permissions/preset-exceptions";
import { todayFromToolFailure } from "@/lib/permissions/shadow";

export function doorsValues(): Record<string, unknown> {
  return {
    DOOR_SPECS: Object.entries(DOOR_SPECS),
    OUTSIDE: Object.entries(OUTSIDE),
    SCOPE_DOORS: Object.entries(SCOPE_DOORS),
    OPERATION_DOORS: Object.entries(OPERATION_DOORS),
    V1_DOORS: Object.entries(V1_DOORS),
    PENDING_TYPE_DOORS: Object.entries(PENDING_TYPE_DOORS),
    PENDING_APPROVAL_DOORS: Object.entries(PENDING_APPROVAL_DOORS),
    SESSION_DOOR_RULES: Object.entries(SESSION_DOOR_RULES),
    PRESET_EXCEPTIONS: PRESET_EXCEPTIONS.map((e) => [
      e.id,
      [...e.routes],
      [...e.roles],
    ]),
  };
}

function attempt<T>(fn: () => T): T | { throws: string } {
  try {
    return fn();
  } catch (err) {
    return { throws: (err as Error).name };
  }
}

export function sessionDoors(
  key: string,
  method: string,
  pathname: string,
): Record<string, unknown> {
  return {
    rule: attempt(() => sessionRuleForKey(key)),
    route: attempt(() => sessionRouteDoor(key)),
    request: sessionRequestDoor(method, pathname),
  };
}

export function otherDoors(
  op: {
    id: string;
    kind: "read" | "write";
    scope: string;
    stage: string | null;
    hasMcp: boolean;
  } | null,
  endpoint: {
    method: string;
    path: string;
    scope: string | null;
    stageSupported: boolean | null;
  },
  pendingType: string,
): Record<string, unknown> {
  const operation: OperationLike | undefined = op
    ? {
        id: op.id,
        kind: op.kind,
        scope: op.scope as ApiKeyScope,
        mcp: op.hasMcp
          ? op.stage === null
            ? {}
            : { stage: op.stage }
          : undefined,
      }
    : undefined;
  const v1: V1EndpointLike = {
    method: endpoint.method,
    path: endpoint.path,
    scope: endpoint.scope,
    ...(endpoint.stageSupported === null
      ? {}
      : { stageSupported: endpoint.stageSupported }),
  };
  return {
    operation: operation ? operationDoor(operation) : null,
    v1: v1EndpointDoor(v1, operation),
    pending: pendingTypeDoor(pendingType, operation),
    scopeRead: scopeDoorSpec(endpoint.scope as ApiKeyScope, true),
    scopeWrite: scopeDoorSpec(endpoint.scope as ApiKeyScope, false),
  };
}

export function presetException(
  method: string,
  pathname: string,
  role: string,
): string | null {
  return presetExceptionFor(method, pathname, role);
}

export function mandate(key: MandateKey): Record<string, unknown> {
  const derived = deriveMandate(key);
  return {
    levels: Object.entries(derived.levels),
    highRiskToo: Object.entries(derived.highRiskToo),
  };
}

export function toolFailure(
  code: string | null,
  nested: boolean,
  staging: boolean,
): Record<string, unknown> {
  const err =
    code === null
      ? new Error("plain")
      : nested
        ? { error: { code } }
        : Object.assign(new Error("x"), { code });
  return { ...todayFromToolFailure(err, staging) };
}
