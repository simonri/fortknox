"use client";

import { Button } from "@fortknox/ui/components/button";
import { LogOut } from "lucide-react";
import { useTranslations } from "use-intl";
import { AccountDangerZone } from "@/components/settings/AccountDangerZone";
import { SecuritySettings } from "@/components/settings/SecuritySettings";
import {
  SettingsGroup,
  SettingsRow,
  SettingsRowEnd,
  SettingsSectionHeader,
} from "@/components/settings/SettingsRows";
import { useSettings } from "@/components/settings/useSettings";
import { resetAnalyticsIdentity } from "@/lib/analytics/reset";
import { useAuth } from "@/providers/auth";

/**
 * Du → Säkerhet: how the user signs in (password, 2FA, BankID, automatic
 * sign-out), signing out, and deleting the account. Split out of Konto on
 * 2026-09-24 so the profile page is only about the person.
 */
export function SecuritySettingsContent() {
  const { logout } = useAuth();
  const { settings } = useSettings();
  const tCommon = useTranslations("common");
  const tNav = useTranslations("settings_nav");
  const tIntro = useTranslations("settings_intro");

  // Fortknox: Accounted ended the Supabase session and pushed /login. The
  // auth provider's logout ends the Auth0 session and returns to the app's
  // origin, which sends a signed-out visitor to the login page.
  function handleLogout() {
    resetAnalyticsIdentity();
    logout();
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
            <Button variant="outline" size="sm" onClick={handleLogout}>
              <LogOut className="mr-2 h-3.5 w-3.5" />
              {tCommon("logout")}
            </Button>
          </SettingsRowEnd>
        </SettingsRow>
      </SettingsGroup>

      {/* Delete account: only for non-sandbox */}
      {!settings?.is_sandbox && <AccountDangerZone />}
    </div>
  );
}
