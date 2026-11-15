import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { useAuth } from "@/providers/auth";

export const Route = createFileRoute("/login")({
  component: LoginPage,
});

function LoginPage() {
  const { login, isAuthenticated, isLoading, error } = useAuth();
  const navigate = useNavigate();
  const loginStarted = useRef(false);

  useEffect(() => {
    if (isLoading) return;
    if (isAuthenticated) {
      navigate({ to: "/" });
    } else if (!error && !loginStarted.current) {
      loginStarted.current = true;
      void login();
    }
  }, [isLoading, isAuthenticated, error, login, navigate]);

  if (error) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-background">
        <div className="flex max-w-md flex-col items-center gap-4 text-center">
          <p className="text-13 text-foreground/70">Authentication error</p>
          <p className="text-12 text-muted-foreground">{error.message}</p>
          <button
            type="button"
            onClick={() => void login()}
            className="text-12 text-foreground/60 underline"
          >
            Try again
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-screen w-screen items-center justify-center bg-background">
      <div className="flex flex-col items-center gap-4">
        <div className="h-6 w-6 animate-spin rounded-full border-2 border-foreground/20 border-t-foreground" />
        <p className="text-13 text-muted-foreground">Signing in…</p>
      </div>
    </div>
  );
}
