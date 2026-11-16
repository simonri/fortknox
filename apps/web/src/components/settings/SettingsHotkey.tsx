"use client";

import { useRouter } from "@tanstack/react-router";
import { useEffect } from "react";

/**
 * Global ⌘, / Ctrl+, shortcut to open settings (mirrors CommandPalette's ⌘K).
 * Navigates to /settings, the full settings page.
 */
export function SettingsHotkey() {
  // router.push in Accounted; the router's history, as CommandPalette navigates
  // (the shell mounts both, and neither needs useAppRouter's refresh).
  const router = useRouter();

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key === ",") {
        e.preventDefault();
        router.history.push("/settings");
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [router]);

  return null;
}
