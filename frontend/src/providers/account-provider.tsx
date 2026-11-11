import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import type { Account } from "../types";
import { useAccounts } from "../data/queries";

interface AccountContextValue {
  accounts: Account[];
  selectedId?: number;
  select: (id: number) => void;
  selected?: Account;
  loading: boolean;
}

const AccountContext = createContext<AccountContextValue>({
  accounts: [],
  select: () => undefined,
  loading: true,
});

const STORAGE_KEY = "tgcopy.account";

export function AccountProvider({ children }: { children: ReactNode }) {
  const { data, isLoading } = useAccounts();
  const [selectedId, setSelectedId] = useState<number | undefined>(() => {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? Number(raw) : undefined;
  });

  // A fresh [] on every render would invalidate every memo that depends on it.
  const accounts = useMemo(() => data ?? [], [data]);

  useEffect(() => {
    if (!accounts.length) return;
    if (!selectedId || !accounts.some((item) => item.id === selectedId)) {
      setSelectedId(accounts[0].id);
      localStorage.setItem(STORAGE_KEY, String(accounts[0].id));
    }
  }, [accounts, selectedId]);

  const value = useMemo<AccountContextValue>(
    () => ({
      accounts,
      selectedId,
      select: (id: number) => {
        setSelectedId(id);
        localStorage.setItem(STORAGE_KEY, String(id));
      },
      selected: accounts.find((item) => item.id === selectedId),
      loading: isLoading,
    }),
    [accounts, selectedId, isLoading]
  );

  return <AccountContext.Provider value={value}>{children}</AccountContext.Provider>;
}

export function useAccount() {
  return useContext(AccountContext);
}
