/**
 * What jsdom lacks and a browser has, for every jsdom test (vite.config.ts test.setupFiles). The kit's top bar
 * (PageHeaderActions, web_shell.delta.02) reads window.matchMedia and watches the bar with a ResizeObserver while a
 * page lays out, so every page-mount test needs both. matchMedia answers "no match", the desktop bar; a test that
 * needs another answer stubs it itself. The observer never fires: jsdom lays nothing out. In the node environment
 * there is no window and nothing is installed.
 */
if (
  typeof window !== "undefined" &&
  typeof window.ResizeObserver !== "function"
) {
  window.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

if (typeof window !== "undefined" && typeof window.matchMedia !== "function") {
  window.matchMedia = (query: string) =>
    ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList;
}
