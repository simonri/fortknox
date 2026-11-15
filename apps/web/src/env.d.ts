/// <reference types="vite/client" />

// Only these variables reach the browser bundle (envPrefix in vite.config.ts), so a server secret named
// FORTKNOX_* in the build's environment never does. Documented in apps/web/.env.example.
interface ImportMetaEnv {
  readonly FORTKNOX_API_BASE_URL?: string;
  readonly FORTKNOX_FRONTEND_URL?: string;
  readonly FORTKNOX_AUTH_MODE?: "auth0" | "dev";
  readonly FORTKNOX_DEV_USER_EMAIL?: string;
  readonly FORTKNOX_AUTH0_DOMAIN?: string;
  readonly FORTKNOX_AUTH0_CLIENT_ID?: string;
  readonly FORTKNOX_AUTH0_AUDIENCE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
