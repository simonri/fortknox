import { useEffect } from "react";

/**
 * Attaches a `beforeunload` event listener when the form has unsaved changes.
 * This guards against browser close, tab close, and page refresh.
 *
 * Does NOT guard in-app navigation (Accounted's Next App Router had no supported mechanism; the port keeps the same
 * scope).
 */
export function useUnsavedChanges(isDirty: boolean) {
  useEffect(() => {
    if (!isDirty) return;

    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };

    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [isDirty]);
}
