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
