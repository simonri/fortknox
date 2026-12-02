"use client";

import { type RefObject, useEffect, useRef } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/hooks/use-oauth-popup.ts (web_shell.web.06) with its TS body: the migration wizard
 * (ArcimMigrationWorkspace) listens for its OAuth popup through it on every render, so a throw would blank the page.
 * It marks itself (markPortStub); web_shell ports the file with its test and deletes the marks.
 */

/**
 * OAuth popups and tabs report their outcome with window.postMessage from the
 * callback page. A message is trusted only when its origin is allowed and
 * event.source is the very window this component opened.
 */
export function isTrustedPopupMessage(
  event: Pick<MessageEvent, "origin" | "source">,
  popup: Window | null,
  isAllowedOrigin: (origin: string) => boolean,
): boolean {
  markPortStub("src/lib/hooks/use-oauth-popup.ts:isTrustedPopupMessage");
  return (
    popup !== null && event.source === popup && isAllowedOrigin(event.origin)
  );
}

function isOwnOrigin(origin: string): boolean {
  return origin === window.location.origin;
}

/**
 * Listen for the OAuth window's postMessage. Put the window you open in the
 * returned ref (`popupRef.current = window.open(...)`) and leave it there
 * after the window closes: the callback posts and then closes itself, so its
 * message can arrive after the close is observed.
 */
export function useOAuthPopup<T = unknown>(
  onMessage: (data: T | null) => void,
  isAllowedOrigin: (origin: string) => boolean = isOwnOrigin,
): RefObject<Window | null> {
  markPortStub("src/lib/hooks/use-oauth-popup.ts:useOAuthPopup");
  const popupRef = useRef<Window | null>(null);
  const onMessageRef = useRef(onMessage);
  const isAllowedOriginRef = useRef(isAllowedOrigin);
  useEffect(() => {
    onMessageRef.current = onMessage;
    isAllowedOriginRef.current = isAllowedOrigin;
  });
  useEffect(() => {
    function listener(event: MessageEvent) {
      if (
        !isTrustedPopupMessage(
          event,
          popupRef.current,
          isAllowedOriginRef.current,
        )
      )
        return;
      onMessageRef.current(event.data as T | null);
    }
    window.addEventListener("message", listener);
    return () => window.removeEventListener("message", listener);
  }, []);
  return popupRef;
}
