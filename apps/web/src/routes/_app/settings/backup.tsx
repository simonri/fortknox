import { createFileRoute, redirect } from "@tanstack/react-router";
import { backupRedirectHref } from "@/lib/settings/backup-redirect";

// Säkerhetskopia + Google Drive-molnsynkronisering ligger numera under
// /import (Importera/Exportera). Den här sidan finns kvar endast som en
// permanent omdirigering så att gamla bokmärken och cloud-backup-extensionens
// `settingsPanel.path` fortfarande tar användaren till rätt plats.
//
// Query-parametrar följer med: Googles OAuth-callback landar här med
// `?cloud_backup=connected_first` (m.fl.) och kortet på /import läser dem
// för att visa rätt toast och börja polla efter första synken.
export const Route = createFileRoute("/_app/settings/backup")({
  beforeLoad: ({ location }) => {
    throw redirect({
      href: backupRedirectHref(location.searchStr),
      replace: true,
    });
  },
});
