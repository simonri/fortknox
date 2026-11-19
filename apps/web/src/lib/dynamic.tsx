import { type ComponentProps, type ComponentType, lazy, Suspense } from "react";

/**
 * next/dynamic for the ported pages: the component loads on first render, and its `loading` component stands in
 * until it has (React.lazy behind a Suspense whose fallback is that component, or nothing). The loader may resolve
 * the module (its default export) or the component itself (`.then((m) => m.Named)`), as with next/dynamic.
 */
export function dynamic<C extends ComponentType<any>>(
  loader: () => Promise<C | { default: C }>,
  options: { loading?: ComponentType } = {},
): ComponentType<ComponentProps<C>> {
  const Lazy = lazy(async () => {
    const loaded = await loader();
    return {
      default: (typeof loaded === "object" && "default" in loaded
        ? loaded.default
        : loaded) as C,
    };
  });
  const Loading = options.loading;
  // biome-ignore lint/correctness/noComponentHookFactories: next/dynamic is a module-scope component factory by design.
  function Dynamic(props: ComponentProps<C>) {
    return (
      <Suspense fallback={Loading ? <Loading /> : null}>
        <Lazy {...props} />
      </Suspense>
    );
  }
  return Dynamic;
}
