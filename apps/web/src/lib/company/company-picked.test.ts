// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import {
  COMPANY_PICKED_COOKIE,
  isCompanyPicked,
  markCompanyPicked,
} from "./company-picked";

describe("the explicit company choice of this session", () => {
  afterEach(() => {
    // biome-ignore lint/suspicious/noDocumentCookie: clears the cookie under test
    document.cookie = `${COMPANY_PICKED_COOKIE}=; path=/; max-age=0`;
  });

  it("is absent until the person enters a company", () => {
    expect(isCompanyPicked()).toBe(false);
    markCompanyPicked();
    expect(isCompanyPicked()).toBe(true);
  });

  it("reads the cookie by its whole name", () => {
    expect(isCompanyPicked("a=1; gnubok-company-picked=1")).toBe(true);
    expect(isCompanyPicked("x-gnubok-company-picked=1")).toBe(false);
  });
});
