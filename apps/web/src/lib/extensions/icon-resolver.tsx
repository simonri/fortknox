// Head imports these glyphs from Accounted's icon set (@/components/icons, web_shell, Heroicons); until it lands they
// come from lucide, each aliased to its head name (DECISIONS 2026-12-02), so landing the set is a one-import change.
import {
  ArrowRightLeft as ArrowsRightLeftIcon,
  Bell as BellIcon,
  Briefcase as BriefcaseIcon,
  Landmark as BuildingLibraryIcon,
  Calendar as CalendarIcon,
  MessageCircle as ChatBubbleOvalLeftIcon,
  Cloud as CloudIcon,
  Terminal as CommandLineIcon,
  CreditCard as CreditCardIcon,
  FileCheck as DocumentCheckIcon,
  Mail as EnvelopeIcon,
  type LucideIcon as Icon,
  Inbox as InboxIcon,
  Puzzle as PuzzlePieceIcon,
  ShoppingBag as ShoppingBagIcon,
  ShoppingCart as ShoppingCartIcon,
} from "lucide-react";

// Keys are the names extension manifests carry. They date from the lucide set
// and stay as they are, so no manifest changes; each resolves to a Heroicon.
const ICON_MAP: Record<string, Icon> = {
  Bell: BellIcon,
  Inbox: InboxIcon,
  Landmark: BuildingLibraryIcon,
  ShoppingCart: ShoppingCartIcon,
  Puzzle: PuzzlePieceIcon,
  Briefcase: BriefcaseIcon,
  ArrowRightLeft: ArrowsRightLeftIcon,
  Mail: EnvelopeIcon,
  MessageCircle: ChatBubbleOvalLeftIcon,
  Calendar: CalendarIcon,
  Cloud: CloudIcon,
  CreditCard: CreditCardIcon,
  FileCheck: DocumentCheckIcon,
  ShoppingBag: ShoppingBagIcon,
  Terminal: CommandLineIcon,
};

export function resolveIcon(name: string): Icon {
  return ICON_MAP[name] ?? PuzzlePieceIcon;
}
