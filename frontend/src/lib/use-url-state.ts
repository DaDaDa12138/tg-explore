import { useCallback } from "react";
import { useSearchParams } from "react-router";

/**
 * One string in the URL query string, so filters survive reload and can be shared.
 * The default value is deleted from the URL instead of serialised, which keeps
 * links short and lets the page decide what "no filter" means.
 */
export function useUrlState(key: string, fallback = "") {
  const [params, setParams] = useSearchParams();
  const value = params.get(key) ?? fallback;

  const setValue = useCallback(
    (next: string | ((prev: string) => string), options?: { replace?: boolean }) => {
      setParams(
        (prev) => {
          const current = prev.get(key) ?? fallback;
          const resolved = typeof next === "function" ? next(current) : next;
          const out = new URLSearchParams(prev);
          if (!resolved || resolved === fallback) out.delete(key);
          else out.set(key, resolved);
          return out;
        },
        { replace: options?.replace ?? true }
      );
    },
    [key, fallback, setParams]
  );

  return [value, setValue] as const;
}

/** Delete several keys in one navigation (a "clear filters" button). */
export function useClearUrlState(keys: string[]) {
  const [, setParams] = useSearchParams();
  const signature = keys.join("\u0000");
  return useCallback(() => {
    setParams(
      (prev) => {
        const out = new URLSearchParams(prev);
        for (const key of signature.split("\u0000")) out.delete(key);
        return out;
      },
      { replace: true }
    );
  }, [signature, setParams]);
}
