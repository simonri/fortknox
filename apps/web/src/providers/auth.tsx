import {
  type AppState,
  Auth0Provider,
  type GetTokenSilentlyOptions,
  useAuth0,
} from "@auth0/auth0-react";
import { useNavigate } from "@tanstack/react-router";
import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
} from "react";
import { isSessionEndedError, setAccessTokenRefresher } from "@/lib/auth-token";
import { setBrowserRequestToken } from "@/lib/browser/api-auth";
import { client } from "@/lib/client";

export type AuthUser = { sub: string; email: string | null };

export type Auth = {
  isLoading: boolean;
  isAuthenticated: boolean;
  user: AuthUser | null;
  error: Error | null;
  login: () => Promise<void>;
  logout: () => void;
};

/** `dev` signs in without Auth0 as FORTKNOX_DEV_USER_EMAIL, sending `Bearer dev:<email>`; the API accepts that
 *  only when its own FORTKNOX_AUTH_MODE is dev, which it refuses outside development and testing. */
export const AUTH_MODE: "auth0" | "dev" =
  import.meta.env.FORTKNOX_AUTH_MODE === "dev" ? "dev" : "auth0";

export const DEV_USER_EMAIL =
  import.meta.env.FORTKNOX_DEV_USER_EMAIL || "dev@fortknox.local";

const AuthContext = createContext<Auth | null>(null);

export function useAuth(): Auth {
  const auth = useContext(AuthContext);
  if (!auth) throw new Error("useAuth must be used inside <AuthProvider>");
  return auth;
}

/** Sets the bearer header on every API request while `token` gives one. */
function useBearer(token: (() => Promise<string | undefined>) | null) {
  useEffect(() => {
    if (!token) return;
    const id = client.interceptors.request.use(async (request) => {
      const value = await token();
      if (value) request.headers.set("Authorization", `Bearer ${value}`);
      return request;
    });
    // The plain-fetch browser helpers (lib/browser) send the same token.
    setBrowserRequestToken(token);
    return () => {
      client.interceptors.request.eject(id);
      setBrowserRequestToken(null);
    };
  }, [token]);
}

function DevAuthProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
  const token = useMemo(
    () => () => Promise.resolve(`dev:${DEV_USER_EMAIL}`),
    [],
  );
  useBearer(token);

  const auth = useMemo<Auth>(
    () => ({
      isLoading: false,
      isAuthenticated: true,
      user: { sub: `dev|${DEV_USER_EMAIL}`, email: DEV_USER_EMAIL },
      error: null,
      login: () => navigate({ to: "/" }),
      logout: () => void navigate({ to: "/" }),
    }),
    [navigate],
  );

  return <AuthContext.Provider value={auth}>{children}</AuthContext.Provider>;
}

function Auth0Bridge({ children }: { children: ReactNode }) {
  const {
    isLoading,
    isAuthenticated,
    user,
    error,
    getAccessTokenSilently,
    loginWithRedirect,
    logout,
  } = useAuth0();

  const token = useMemo(() => {
    if (!isAuthenticated) return null;
    return async (options?: GetTokenSilentlyOptions) => {
      try {
        return await getAccessTokenSilently(options);
      } catch (err) {
        if (isSessionEndedError(err)) {
          void logout({ logoutParams: { returnTo: window.location.origin } });
        }
        throw err;
      }
    };
  }, [isAuthenticated, getAccessTokenSilently, logout]);
  useBearer(token);

  useEffect(() => {
    if (!token) return;
    setAccessTokenRefresher(() => token({ cacheMode: "off" }));
    return () => setAccessTokenRefresher(null);
  }, [token]);

  const auth = useMemo<Auth>(
    () => ({
      isLoading,
      isAuthenticated,
      user: user?.sub ? { sub: user.sub, email: user.email ?? null } : null,
      error: error ?? null,
      login: () => loginWithRedirect(),
      logout: () =>
        void logout({ logoutParams: { returnTo: window.location.origin } }),
    }),
    [isLoading, isAuthenticated, user, error, loginWithRedirect, logout],
  );

  return <AuthContext.Provider value={auth}>{children}</AuthContext.Provider>;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();

  if (AUTH_MODE === "dev") {
    return <DevAuthProvider>{children}</DevAuthProvider>;
  }

  return (
    <Auth0Provider
      domain={import.meta.env.FORTKNOX_AUTH0_DOMAIN ?? ""}
      clientId={import.meta.env.FORTKNOX_AUTH0_CLIENT_ID ?? ""}
      cacheLocation="localstorage"
      useRefreshTokens={true}
      useRefreshTokensFallback={true}
      onRedirectCallback={(appState?: AppState) => {
        navigate({ href: (appState?.returnTo as string) ?? "/" });
      }}
      authorizationParams={{
        redirect_uri: import.meta.env.FORTKNOX_FRONTEND_URL,
        audience: import.meta.env.FORTKNOX_AUTH0_AUDIENCE,
        scope: "openid profile email offline_access",
      }}
    >
      <Auth0Bridge>{children}</Auth0Bridge>
    </Auth0Provider>
  );
}
