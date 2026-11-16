import { createFileRoute } from "@tanstack/react-router";
import { Suspense } from "react";
import { SkatteverketSettingsContent } from "@/components/settings/sections/SkatteverketSettingsContent";

export const Route = createFileRoute("/_app/settings/skatteverket")({
  component: SkatteverketSettingsPage,
});

// Reads the search params for the OAuth-callback ?skv_connected / ?skv_error
// params; the Suspense boundary keeps the rest of the route rendered.
function SkatteverketSettingsPage() {
  return (
    <Suspense>
      <SkatteverketSettingsContent />
    </Suspense>
  );
}
