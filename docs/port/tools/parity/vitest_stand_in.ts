/**
 * Accounted's in-memory test doubles import `vi` from vitest, which refuses to load outside a test run. An oracle that
 * reads such a double imports this file first: `vi.fn(f)` is then `f`.
 */
import Module from "node:module";

const loader = Module as unknown as {
  _load: (request: string, ...rest: unknown[]) => unknown;
};
const load = loader._load;
loader._load = (request, ...rest) =>
  request === "vitest"
    ? { vi: { fn: (f: unknown) => f ?? (() => undefined) } }
    : load.call(Module, request, ...rest);
