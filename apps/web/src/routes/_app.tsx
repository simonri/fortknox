import { getMeOptions } from "@fortknox/client";
import { Button } from "@fortknox/ui/components/button";
import { Spinner } from "@fortknox/ui/components/spinner";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Outlet, useNavigate } from "@tanstack/react-router";
import { useEffect } from "react";
import { client } from "@/lib/client";
import { useAuth } from "@/providers/auth";

export const Route = createFileRoute("/_app")({
  component: AppLayout,
});

function AppLayout() {
  const { isLoading, isAuthenticated, user, logout } = useAuth();
  const navigate = useNavigate();

  const { data: me, isLoading: isUserLoading } = useQuery({
    ...getMeOptions({ client }),
    enabled: isAuthenticated,
  });

  useEffect(() => {
    if (!isLoading && !isAuthenticated) {
      navigate({ to: "/login" });
    }
  }, [isLoading, isAuthenticated, navigate]);

  if (isLoading || isUserLoading || !isAuthenticated || !user) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-background">
        <Spinner className="size-6" />
      </div>
    );
  }

  return (
    <div className="flex h-screen flex-col bg-background text-foreground">
      <header className="flex h-12 shrink-0 items-center justify-between border-b px-4">
        <span className="text-13 font-semibold">Fortknox</span>
        <div className="flex items-center gap-3">
          <span className="text-12 text-muted-foreground">
            {me?.email ?? user.email}
          </span>
          <Button variant="ghost" size="sm" onClick={logout}>
            Log out
          </Button>
        </div>
      </header>
      <main className="min-h-0 flex-1 overflow-auto">
        <Outlet />
      </main>
    </div>
  );
}
