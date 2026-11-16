/**
 * Minimal document.cookie stand-in for node-env tests (Accounted's installCookieJar, shared by the invite-cookie
 * tests). Models the one behaviour the helpers depend on: assigning `name=; max-age=0` removes the entry.
 */
export function installCookieJar(
  initial: Record<string, string> = {},
): Map<string, string> {
  const jar = new Map(Object.entries(initial));

  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      get cookie() {
        return [...jar.entries()].map(([k, v]) => `${k}=${v}`).join("; ");
      },
      set cookie(raw: string) {
        const [pair, ...attrs] = raw.split(";").map((s) => s.trim());
        const eq = pair.indexOf("=");
        const name = pair.slice(0, eq);
        const value = pair.slice(eq + 1);
        const expiring = attrs.some((a) => /^max-age=0$/i.test(a));
        if (expiring || value === "") {
          jar.delete(name);
        } else {
          jar.set(name, value);
        }
      },
    },
  });

  return jar;
}
