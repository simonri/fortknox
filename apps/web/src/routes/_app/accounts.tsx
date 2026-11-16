import { PageHeader } from "@fortknox/ui/components/page-header";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import AccountsOverview from "@/components/accounts/AccountsOverview";
import AddAccountMenu from "@/components/accounts/AddAccountMenu";
import { HelpPopover } from "@/components/ui/help-popover";

/**
 * Konton (UI v2 PR 8): bank accounts and the skattekonto on one page, with
 * last read, sign-off date and rows to review. Reachable from the v2 sidebar
 * (Konton › Översikt); the reconciliation workspace does the work.
 */
export const Route = createFileRoute("/_app/accounts")({
  component: AccountsPage,
});

function AccountsPage() {
  const t = useTranslations("accounts_v2");
  return (
    <>
      <PageHeader
        title={t("title")}
        help={<HelpPopover>{t("help")}</HelpPopover>}
        action={<AddAccountMenu />}
      />
      <AccountsOverview />
    </>
  );
}
