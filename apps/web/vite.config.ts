import tailwindcss from "@tailwindcss/vite";
import { tanstackStart } from "@tanstack/react-start/plugin/vite";
import viteReact from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vite-plus";
import { renderServiceWorker } from "./scripts/write-service-worker.mjs";

// The browser bundle gets exactly these variables (typed in src/env.d.ts). Vite matches envPrefix entries as
// prefixes of every variable in .env and the build's environment, so they are full names rather than
// "FORTKNOX_": a server secret such as FORTKNOX_POSTGRES_PASSWORD in the environment must never be inlined.
const PUBLIC_ENV = [
  "FORTKNOX_API_BASE_URL",
  "FORTKNOX_FRONTEND_URL",
  "FORTKNOX_AUTH_MODE",
  "FORTKNOX_DEV_USER_EMAIL",
  "FORTKNOX_AUTH0_DOMAIN",
  "FORTKNOX_AUTH0_CLIENT_ID",
  "FORTKNOX_AUTH0_AUDIENCE",
  "FORTKNOX_AUTH0_CLAIMS_NAMESPACE",
  "FORTKNOX_AUTH0_RECOVERY_TICKET_PATH",
  "FORTKNOX_AUTH0_VERIFY_TICKET_PATH",
  "FORTKNOX_SELF_HOSTED",
  "FORTKNOX_REQUIRE_MFA",
  "FORTKNOX_BANKID_ENABLED",
  "FORTKNOX_WEBAUTHN_MFA_ENABLED",
  "FORTKNOX_POSTHOG_PROJECT_TOKEN",
  "FORTKNOX_TURNSTILE_SITE_KEY",
  "FORTKNOX_SKV_OAUTH_BASE_URL",
  "FORTKNOX_BUILD_ID",
  "FORTKNOX_SYSTEM_NOTICE_UNTIL",
  "FORTKNOX_INTEGRATIONS_ENABLED",
  "FORTKNOX_CONTRACT_REVENUE_ENABLED",
  "FORTKNOX_FINANCE_LEASE_ENABLED",
  "FORTKNOX_FX_MONTHLY_REVALUATION_ENABLED",
  "FORTKNOX_REMINDERS_SENDING_ENABLED",
  "FORTKNOX_K3_ARSREDOVISNING_ENABLED",
  "FORTKNOX_BOLAGSVERKET_FILING_ENABLED",
];

// The dev server's /sw.js, stamped from public/sw.template.js like the build's (scripts/write-service-worker.mjs).
function serviceWorker(): Plugin {
  return {
    name: "fortknox-service-worker",
    configureServer(server) {
      server.middlewares.use("/sw.js", (_req, res) => {
        res.setHeader("Content-Type", "text/javascript; charset=utf-8");
        res.end(renderServiceWorker());
      });
    },
  };
}

const config = defineConfig({
  envPrefix: PUBLIC_ENV,
  resolve: {
    tsconfigPaths: true,
  },
  test: {
    setupFiles: ["./src/test-setup.ts"],
    // One worker per CPU, several port agents at once, ran a 32 GB machine out of memory (services/api/conftest.py).
    maxWorkers: process.env.CI ? undefined : 3,
    // The page mount tests pass the default 5 s when other test runs load the machine.
    testTimeout: process.env.CI ? undefined : 20_000,
  },
  // PostHog's same-origin path (posthog api_host '/rl', lib/analytics/instrumentation-client.ts), Accounted's
  // next.config rewrites: assets first, then everything else. Production serves the same three from the edge
  // (docs/port/FOLLOWUPS.md).
  server: {
    proxy: {
      "/rl/static": {
        target: "https://eu-assets.i.posthog.com",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/rl/, ""),
      },
      "/rl/array": {
        target: "https://eu-assets.i.posthog.com",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/rl/, ""),
      },
      "^/rl(/.*)?$": {
        target: "https://eu.i.posthog.com",
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/rl/, ""),
      },
      // The PWA manifest is host-aware (Accounted's app/manifest.ts), so the API serves it; the Host header is kept
      // so the API resolves the brand of the host the browser asked.
      "/manifest.webmanifest": {
        target: process.env.FORTKNOX_API_BASE_URL || "http://127.0.0.1:8100",
      },
    },
  },
  build: {
    ssr: false,
    rolldownOptions: {
      output: {
        // React and the login library load on every page and rarely change;
        // in their own chunks they stay cached across app releases.
        codeSplitting: {
          groups: [
            {
              name: "react",
              test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/,
            },
            { name: "auth0", test: /node_modules[\\/]@auth0[\\/]/ },
          ],
        },
      },
    },
  },
  plugins: [
    serviceWorker(),
    tailwindcss(),
    tanstackStart({
      spa: {
        enabled: true,
        prerender: {
          outputPath: "/index.html",
          crawlLinks: true,
        },
      },
    }),
    viteReact(),
  ],
});

export default config;
