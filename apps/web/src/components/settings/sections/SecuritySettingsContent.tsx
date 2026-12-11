"use client";

import { Button } from "@fortknox/ui/components/button";
import { LogOut } from "lucide-react";
import { useState } from "react";
import { useTranslations } from "use-intl";
import { AccountDangerZone } from "@/components/settings/AccountDangerZone";
import { DeletedCompaniesExport } from "@/components/settings/DeletedCompaniesExport";
import { SecuritySettings } from "@/components/settings/SecuritySettings";
import {
  SettingsGroup,
  SettingsRow,
  SettingsRowEnd,
  SettingsSectionHeader,
} from "@/components/settings/SettingsRows";
import { useSettings } from "@/components/settings/useSettings";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { resetAnalyticsIdentity } from "@/lib/analytics/reset";
import { signOutEverywhereAndLeave } from "@/lib/auth/session-client";
import { useAuth } from "@/providers/auth";

/**
 * Du → Säkerhet: how the user signs in (password, 2FA, BankID, automatic
 * sign-out), signing out, and deleting the account. Split out of Konto on
 * 2026-09-24 so the profile page is only about the person.
 *
 * Two ways out: "Logga ut" ends this browser's session, like every other
 * sign-out button; "Logga ut från alla enheter" ends every session of the
 * user, this one included, after a confirm that says so.
 */
export function SecuritySettingsContent() {
  const { getAccessToken, logout } = useAuth();
  const { settings } = useSettings();
  const tCommon = useTranslations("common");
  const tNav = useTranslations("settings_nav");
  const tIntro = useTranslations("settings_intro");
  const [confirmEverywhere, setConfirmEverywhere] = useState(false);

  // Fortknox: Accounted ended the Supabase session and pushed /login. The
  // auth provider's logout ends the Auth0 session and returns to the app's
  // origin, which sends a signed-out visitor to the login page.
  function handleLogout() {
    resetAnalyticsIdentity();
    logout();
  }

  async function handleLogoutEverywhere() {
    // Every session of the user at the auth server, this one included; /login
    // says so when the auth server did not confirm the other devices. The
    // same exit a password change that could not confirm them sends to.
    await signOutEverywhereAndLeave(getAccessToken, logout);
  }

  return (
    <div>
      <SettingsSectionHeader
        title={tNav("security")}
        intro={tIntro("security")}
      />

      {/* BankID, password, 2FA, automatic sign-out (renders its own group) */}
      <SecuritySettings />

      <SettingsGroup label={tNav("group_session")}>
        <SettingsRow
          label={tCommon("logout")}
          help={tCommon("logout_description")}
        >
          <SettingsRowEnd>
            <Button variant="outline" onClick={handleLogout}>
              <LogOut className="h-3.5 w-3.5" />
              {tCommon("logout")}
            </Button>
          </SettingsRowEnd>
        </SettingsRow>
        <SettingsRow
          label={tCommon("logout_everywhere")}
          help={tCommon("logout_everywhere_description")}
        >
          <SettingsRowEnd>
            <Button
              variant="outline"
              onClick={() => setConfirmEverywhere(true)}
            >
              {tCommon("logout_everywhere")}
            </Button>
          </SettingsRowEnd>
        </SettingsRow>
      </SettingsGroup>

      <ConfirmDialog
        open={confirmEverywhere}
        onOpenChange={setConfirmEverywhere}
        title={tCommon("logout_everywhere_confirm_title")}
        description={tCommon("logout_everywhere_confirm_body")}
        confirmLabel={tCommon("logout_everywhere_confirm")}
        onConfirm={handleLogoutEverywhere}
      />

      {/* Deleted companies still in their 18-month export window (terms
          9.3): here, above the account deletion that ends access to them. */}
      <DeletedCompaniesExport />

      {/* Delete account: only for non-sandbox */}
      {!settings?.is_sandbox && <AccountDangerZone />}
    </div>
  );
}
