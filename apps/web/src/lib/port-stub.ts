/**
 * Placeholder for browser code another module has not ported yet (docs/port/PLAN.md section 4.10), the web twin of
 * services/api's api.common.port_stub.PortStub. A stub keeps the original signature and throws
 * `new PortStub("<ts file>:<export>")`; its row in docs/port/manifest/stubs/<needing module>.csv says who needs it,
 * and the owning module replaces the body with the real port.
 */
export class PortStub extends Error {
  readonly source: string;

  constructor(source: string) {
    super(`Not ported yet: ${source}`);
    this.name = "PortStub";
    this.source = source;
  }
}

/** Sources of the non-throwing stubs that have rendered (see markPortStub); for a debugging session's console. */
export const RENDERED_PORT_STUBS = new Set<string>();

/**
 * The marker of a stub that must NOT throw: a component or hook the dashboard shell mounts on every page (a thrown
 * PortStub there would blank every route). Such a stub renders its children or nothing, or returns a neutral value,
 * and calls this with the same "<ts file>:<export>" source a throwing stub would name. Like PortStub, every call is
 * a row in docs/port/manifest/stubs/<needing module>.csv, and the owning module deletes the call when it ports the
 * real code (wave 7 fails while either name occurs in apps/web).
 */
export function markPortStub(source: string): void {
  RENDERED_PORT_STUBS.add(source);
}
