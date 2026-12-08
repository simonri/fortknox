/**
 * Stub of DIALOG_WIDTH from Accounted's src/components/ui/dialog.tsx (web_shell.web.02, whose port is
 * packages/ui/src/components/dialog.tsx), with its head values. Head's DialogContent takes `size` and adds
 * DIALOG_WIDTH[size]; the Fortknox DialogContent has no size prop until web_shell brings dialog.tsx to the pin, so
 * call sites pass the same width as a className (`size="document"` becomes `className={DIALOG_WIDTH.document}`).
 * web_shell then exports the prop, the call sites go back to `size`, and this file is deleted.
 */
export const DIALOG_WIDTH = {
  confirm: "sm:max-w-[440px]",
  form: "sm:max-w-[560px]",
  wide: "sm:max-w-[720px]",
  document: "sm:max-w-[min(1120px,calc(100vw-4rem))]",
} as const;

export type DialogSize = keyof typeof DIALOG_WIDTH;
