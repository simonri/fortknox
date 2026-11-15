import { createFileRoute } from "@tanstack/react-router";

export const Route = createFileRoute("/_app/")({
  component: Dashboard,
});

function Dashboard() {
  return (
    <div className="flex h-full items-center justify-center p-6">
      <p className="text-13 text-muted-foreground">Nothing here yet.</p>
    </div>
  );
}
