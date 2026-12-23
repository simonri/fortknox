/**
 * The request config of Accounted's src/i18n/request.ts (next-intl's getRequestConfig), for the SPA: the locale
 * comes from the same `gnubok-locale` cookie (the API's session gate keeps it in step with
 * user_preferences.locale), falling back to the default, and the catalog is loaded for that locale. The root layout
 * hands the result to use-intl's IntlProvider.
 */
import type { AbstractIntlMessages } from "use-intl";
import { APP_TIME_ZONE, type Locale, localeFromCookieHeader } from "./config";

export interface RequestConfig {
  locale: Locale;
  messages: AbstractIntlMessages;
  timeZone: typeof APP_TIME_ZONE;
}

// The catalogs (src/messages/{sv,en}.json, web_shell.web.04/.05), each in its own chunk so a visitor downloads only
// the locale they read.
const CATALOGS = import.meta.glob<{ default: AbstractIntlMessages }>(
  "../messages/*.json",
);

/** One language's catalog, for a page worded in a reader's language rather than the visitor's locale. */
export async function loadMessages(
  locale: string,
): Promise<AbstractIntlMessages> {
  const load = CATALOGS[`../messages/${locale}.json`];
  return load ? (await load()).default : {};
}

export async function getRequestConfig(
  cookieHeader: string = typeof document !== "undefined" ? document.cookie : "",
): Promise<RequestConfig> {
  const locale = localeFromCookieHeader(cookieHeader);
  return {
    locale,
    messages: await loadMessages(locale),
    timeZone: APP_TIME_ZONE,
  };
}
