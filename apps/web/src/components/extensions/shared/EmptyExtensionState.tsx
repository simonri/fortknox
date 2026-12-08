"use client";

// Head imports PuzzlePieceIcon and the Icon type from Accounted's icon set (@/components/icons, web_shell); until it
// lands they come from lucide under the head names (DECISIONS 2026-12-02).
import {
  type LucideIcon as Icon,
  Puzzle as PuzzlePieceIcon,
} from "lucide-react";
import { EmptyState } from "@/components/ui/empty-state";

interface EmptyExtensionStateProps {
  title?: string;
  description?: string;
  icon?: Icon;
}

/** An extension with nothing to show: the shared state block (Stil v3), in place of the first row. */
export default function EmptyExtensionState({
  title = "Ingen data ännu",
  description = "Data kommer att visas här när det finns tillgängligt.",
  icon = PuzzlePieceIcon,
}: EmptyExtensionStateProps) {
  return <EmptyState icon={icon} title={title} description={description} />;
}
