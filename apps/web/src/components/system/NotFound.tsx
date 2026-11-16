import type { CSSProperties } from "react";

/**
 * Next's built-in 404 (next/dist/client/components/builtin/not-found.js -> HTTPAccessErrorFallback, Next 16.3.4).
 * Accounted shipped no not-found.tsx, so every unmatched URL and every notFound() rendered this markup inside the
 * root layout: the document, the stylesheets and the providers stay, the layouts below the root give way to it.
 * Markup, wording and inline styles are Next's (styles/access-error-styles.js).
 */
const STATUS = 404;
const MESSAGE = "This page could not be found.";

const styles = {
  error: {
    fontFamily:
      'system-ui,"Segoe UI",Roboto,Helvetica,Arial,sans-serif,"Apple Color Emoji","Segoe UI Emoji"',
    height: "100vh",
    textAlign: "center",
    display: "flex",
    flexDirection: "column",
    alignItems: "center",
    justifyContent: "center",
  },
  desc: { display: "inline-block" },
  h1: {
    display: "inline-block",
    margin: "0 20px 0 0",
    padding: "0 23px 0 0",
    fontSize: 24,
    fontWeight: 500,
    verticalAlign: "top",
    lineHeight: "49px",
  },
  h2: { fontSize: 14, fontWeight: 400, lineHeight: "49px", margin: 0 },
} satisfies Record<string, CSSProperties>;

const CSS =
  "body{color:#000;background:#fff;margin:0}.next-error-h1{border-right:1px solid rgba(0,0,0,.3)}@media (prefers-color-scheme:dark){body{color:#fff;background:#000}.next-error-h1{border-right:1px solid rgba(255,255,255,.3)}}";

export function NotFound() {
  return (
    <>
      <title>{`${STATUS}: ${MESSAGE}`}</title>
      <div style={styles.error}>
        <div>
          {/* biome-ignore lint/security/noDangerouslySetInnerHtml: Next's own static stylesheet, no input */}
          <style dangerouslySetInnerHTML={{ __html: CSS }} />
          <h1 className="next-error-h1" style={styles.h1}>
            {STATUS}
          </h1>
          <div style={styles.desc}>
            <h2 style={styles.h2}>{MESSAGE}</h2>
          </div>
        </div>
      </div>
    </>
  );
}
