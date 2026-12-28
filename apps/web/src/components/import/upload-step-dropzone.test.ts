import { describe, expect, it } from "vitest";

/*
 * The import steps take their file through the one FileDropzone: drag tint,
 * click, Enter or Space, and the picker reset. A step with its own onDrop or
 * a page-global file input id is the copy coming back; two of those copies
 * put the picker behind a label a keyboard could not reach.
 *
 * A step is checked once it is ported (import_export.web.02 to web.04); until then its file is a throwing stub.
 */
const sources = import.meta.glob<string>(
  ["./*UploadStep.tsx", "../settings/LogoUpload.tsx"],
  { query: "?raw", import: "default", eager: true },
);

const waiting = (step: string) =>
  sources[step]?.includes("new PortStub(") ?? true;

describe("import steps on the shared dropzone", () => {
  for (const step of [
    "./SIEUploadStep.tsx",
    "./BankFileUploadStep.tsx",
    "./SkattekontoFileUploadStep.tsx",
    "./OpeningBalanceUploadStep.tsx",
    "./RegisterUploadStep.tsx",
  ]) {
    it.skipIf(waiting(step))(step, () => {
      const src = sources[step];
      expect(src).toContain("<FileDropzone");
      expect(src).not.toContain("onDrop=");
      expect(src).not.toContain("document.getElementById(");
      expect(src).not.toContain('type="file"');
    });
  }

  it.skipIf(waiting("./SIEUploadStep.tsx"))(
    "the SIE step leaves the accept attribute off (Safari greys out .sie files)",
    () => {
      const src = sources["./SIEUploadStep.tsx"];
      const start = src.indexOf("<FileDropzone");
      expect(src.slice(start, src.indexOf(">", start))).not.toContain(
        "accept=",
      );
    },
  );
});

describe("the logo upload on the shared dropzone", () => {
  it("takes the logo through FileDropzone, empty or filled", () => {
    const src = sources["../settings/LogoUpload.tsx"];
    expect(src.match(/<FileDropzone/g)).toHaveLength(2);
    expect(src).not.toContain("onDrop=");
    expect(src).not.toContain('type="file"');
  });
});
