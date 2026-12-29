// @vitest-environment jsdom

import { createRouter } from "@tanstack/react-router";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { routeTree } from "@/routeTree.gen";

vi.mock("@/components/settings/sections/MailSettingsContent", () => ({
  MailSettingsContent: () => <p>mail section</p>,
}));
vi.mock("@/components/settings/sections/SendingSettingsContent", () => ({
  SendingSettingsContent: () => <p>sending section</p>,
}));
vi.mock("@/components/settings/sections/WhatsAppSettingsContent", () => ({
  WhatsAppSettingsContent: () => <p>whatsapp section</p>,
}));

const router = createRouter({ routeTree });

afterEach(cleanup);

// channels.web.01's pages.csv rows. /settings/mail is also where the Gmail consent lands (?mail=<code>).
describe("the channels settings pages", () => {
  it.each([
    ["/settings/mail", "mail section"],
    ["/settings/sending", "sending section"],
    ["/settings/whatsapp", "whatsapp section"],
  ] as const)("%s renders its section", async (path, section) => {
    const Page = router.routesByPath[path].options.component;
    if (!Page) throw new Error(`${path} has no component`);
    await Page.preload?.();
    render(<Page />);
    expect(screen.getByText(section)).toBeTruthy();
  });
});
