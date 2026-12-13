import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import AccountsOverview from "@/components/accounts/AccountsOverview";
import AddAccountMenu from "@/components/accounts/AddAccountMenu";
import { HelpPopover } from "@/components/ui/help-popover";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * Konton: every account with an outside truth on one list, and the way into
 * each account's reconciliation (product decision 2026-10-18: the Avstämning
 * list merged into this one; /reconciliation without an account redirects
 * here, next.config.ts). ?autorun=1 is the old bankavstämning deep link from
 * the transactions inbox, carried on to the bank account a row opens.
 */
export const Route = createFileRoute("/_app/accounts")({
  component: AccountsPage,
});

function AccountsPage() {
  const t = useTranslations("accounts_v2");
  const searchParams = useSearchParams();
  return (
    <>
      <PageHeader
        title={t("title")}
        help={<HelpPopover>{t("help")}</HelpPopover>}
        action={<AddAccountMenu />}
      />
      <AccountsOverview autorun={searchParams.get("autorun") === "1"} />
    </>
  );
}
