"use client";

import type { CatalogAccount } from "@/lib/bookkeeping/bas-catalog-client";
import { PortStub } from "@/lib/port-stub";
import type { BASAccount } from "@/lib/reference-data/hooks";

/**
 * Stub of Accounted's src/components/bookkeeping/AccountCombobox.tsx (bookkeeping.web.03), with its props, for the
 * konteringsrader of BookDirectlyDialog (integrations_core.web.03). Rendering it throws until bookkeeping ports it.
 * SearchableAccount (src/lib/bookkeeping/account-search.ts) is typed as the catalogue row.
 */
interface AccountComboboxProps {
  value: string;
  accounts: BASAccount[];
  onChange: (accountNumber: string) => void;
  onCommit?: (accountNumber: string) => void;
  onCreateAccount?: (prefill: string) => void;
  catalog?: CatalogAccount[];
  notActivatedLabel?: string;
  className?: string;
  inputRef?: React.RefCallback<HTMLInputElement>;
  disabled?: boolean;
  selectedName?: string;
  flat?: boolean;
}

export default function AccountCombobox(_props: AccountComboboxProps): never {
  throw new PortStub("src/components/bookkeeping/AccountCombobox.tsx:default");
}
