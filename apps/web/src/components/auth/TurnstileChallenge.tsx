import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react";
import { useTranslations } from "use-intl";
import {
  getTurnstileRolloutState,
  resolveTurnstileSiteKey,
} from "@/lib/auth/turnstile";

/*
 * Accounted's src/components/auth/TurnstileChallenge.tsx (auth.web.02, ported early by auth.web.01 for the login
 * reset form and the signup form). next/script becomes one shared <script> element (loadTurnstileScript) with the
 * same id and URL; its onReady (every mount once loaded) and onError map to the effect below. The SPA document has no
 * per-request CSP nonce, so the script carries none.
 */

const TURNSTILE_SCRIPT_URL =
  "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";

export type TurnstileAction =
  | "accounted_login"
  | "accounted_password_reset"
  | "accounted_signup"
  | "accounted_sandbox";

type TurnstileWidgetState = "loading" | "ready" | "verified" | "error";

type TurnstileRenderOptions = {
  sitekey: string;
  action: TurnstileAction;
  appearance: "interaction-only";
  execution: "render";
  size: "compact";
  theme: "auto";
  callback: (token: string) => void;
  "error-callback": () => void;
  "expired-callback": () => void;
  "timeout-callback": () => void;
};

type TurnstileApi = {
  render: (
    container: HTMLElement,
    options: TurnstileRenderOptions,
  ) => string | undefined;
  remove: (widgetId: string) => void;
  reset: (widgetId: string) => void;
};

declare global {
  interface Window {
    turnstile?: TurnstileApi;
  }
}

let scriptPromise: Promise<void> | null = null;

/** Loads the Turnstile API once per document (next/script's dedupe by id); a failed load can be retried. */
function loadTurnstileScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  if (scriptPromise) return scriptPromise;
  scriptPromise = new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.id = "cloudflare-turnstile";
    script.src = TURNSTILE_SCRIPT_URL;
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () => {
      script.remove();
      scriptPromise = null;
      reject(new Error("turnstile script failed to load"));
    };
    document.head.appendChild(script);
  });
  return scriptPromise;
}

export type TurnstileChallengeHandle = {
  reset: () => void;
};

type TurnstileChallengeProps = {
  action: TurnstileAction;
  onTokenChange: (token: string | null) => void;
};

export const TurnstileChallenge = forwardRef<
  TurnstileChallengeHandle,
  TurnstileChallengeProps
>(function TurnstileChallenge({ action, onTokenChange }, ref) {
  const t = useTranslations("auth");
  const siteKey = resolveTurnstileSiteKey();
  const rolloutState = getTurnstileRolloutState();
  const containerRef = useRef<HTMLDivElement>(null);
  const widgetIdRef = useRef<string | null>(null);
  const onTokenChangeRef = useRef(onTokenChange);
  const [widgetState, setWidgetState] =
    useState<TurnstileWidgetState>("loading");

  useEffect(() => {
    onTokenChangeRef.current = onTokenChange;
  }, [onTokenChange]);

  const clearToken = useCallback((state: TurnstileWidgetState) => {
    onTokenChangeRef.current(null);
    setWidgetState(state);
  }, []);

  const reset = useCallback(() => {
    clearToken("ready");
    const widgetId = widgetIdRef.current;
    if (!widgetId || !window.turnstile) return;

    try {
      window.turnstile.reset(widgetId);
    } catch {
      clearToken("error");
    }
  }, [clearToken]);

  useImperativeHandle(ref, () => ({ reset }), [reset]);

  const renderWidget = useCallback(() => {
    if (!siteKey || !containerRef.current || !window.turnstile) return;
    if (widgetIdRef.current) return;

    try {
      setWidgetState("ready");
      const widgetId = window.turnstile.render(containerRef.current, {
        sitekey: siteKey,
        action,
        appearance: "interaction-only",
        execution: "render",
        size: "compact",
        theme: "auto",
        callback: (token) => {
          onTokenChangeRef.current(token);
          setWidgetState("verified");
        },
        "error-callback": () => clearToken("error"),
        "expired-callback": reset,
        "timeout-callback": reset,
      });
      if (!widgetId) {
        clearToken("error");
        return;
      }
      widgetIdRef.current = widgetId;
    } catch {
      clearToken("error");
    }
  }, [action, clearToken, reset, siteKey]);

  useEffect(() => {
    if (!siteKey) return;
    let cancelled = false;
    loadTurnstileScript().then(
      () => {
        if (!cancelled) renderWidget();
      },
      () => {
        if (!cancelled) clearToken("error");
      },
    );
    return () => {
      cancelled = true;
    };
  }, [siteKey, renderWidget, clearToken]);

  useEffect(() => {
    return () => {
      const widgetId = widgetIdRef.current;
      if (!widgetId || !window.turnstile) return;
      try {
        window.turnstile.remove(widgetId);
      } catch {
        // The provider may already have removed an expired widget.
      }
      widgetIdRef.current = null;
    };
  }, []);

  if (!siteKey) {
    return (
      <span
        aria-hidden="true"
        className="hidden"
        data-turnstile-rollout-state={rolloutState}
      />
    );
  }

  return (
    <div
      className="flex flex-col items-center gap-2"
      data-turnstile-rollout-state={rolloutState}
      data-turnstile-widget-state={widgetState}
    >
      <div ref={containerRef} />
      {(widgetState === "loading" || widgetState === "ready") && (
        <p className="sr-only" role="status">
          {t("turnstile_checking")}
        </p>
      )}
      {widgetState === "error" && (
        <p className="text-center text-xs text-destructive" role="alert">
          {t("turnstile_error")}
        </p>
      )}
    </div>
  );
});
