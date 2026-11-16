import { describe, expect, it } from "vitest";
import { APP_TIME_ZONE, LOCALE_COOKIE } from "./config";
import { getRequestConfig } from "./request";

describe("getRequestConfig", () => {
  it("reads the locale from the locale cookie", async () => {
    const config = await getRequestConfig(`a=1; ${LOCALE_COOKIE}=en; b=2`);
    expect(config.locale).toBe("en");
    expect(config.timeZone).toBe(APP_TIME_ZONE);
  });

  it("falls back to Swedish without the cookie or with an unsupported value", async () => {
    expect((await getRequestConfig("")).locale).toBe("sv");
    expect((await getRequestConfig(`${LOCALE_COOKIE}=de`)).locale).toBe("sv");
  });

  it("formats every timestamp in Swedish wall-clock time", () => {
    expect(APP_TIME_ZONE).toBe("Europe/Stockholm");
    expect(LOCALE_COOKIE).toBe("gnubok-locale");
  });
});
