import { lazy } from "react";
import { Navigate, Route, Routes } from "react-router";
import { AlertTriangle, RotateCw } from "lucide-react";
import { ApiError, errorMessage } from "./api";
import { useAuthState } from "./data/queries";
import { AccountProvider } from "./providers/account-provider";
import { AppLayout } from "./components/layout/app-layout";
import { Button } from "./components/ui/button";
import { Spinner } from "./components/ui/feedback";
import LoginPage from "./pages/Login";

// Login stays in the entry chunk: it is the fallback whenever the session is
// gone, so it must not depend on a page chunk that a half-finished deploy may
// have removed. Every other page is loaded on first navigation; AppLayout owns
// the Suspense boundary so the sidebar and status bar stay put while a page
// chunk arrives.
const Dashboard = lazy(() => import("./pages/Dashboard"));
const AccountsPage = lazy(() => import("./pages/Accounts"));
const SourcesPage = lazy(() => import("./pages/Sources"));
const DestinationsPage = lazy(() => import("./pages/Destinations"));
const RoutesPage = lazy(() => import("./pages/Routes"));
const RouteDetailPage = lazy(() => import("./pages/RouteDetail"));
const RssPage = lazy(() => import("./pages/Rss"));
const LibraryPage = lazy(() => import("./pages/Library"));
const DeliveriesPage = lazy(() => import("./pages/Deliveries"));
const TrafficPage = lazy(() => import("./pages/Traffic"));
const SettingsPage = lazy(() => import("./pages/Settings"));
const DiagnosticsPage = lazy(() => import("./pages/Diagnostics"));

function BootScreen({ label }: { label: string }) {
  return (
    <div className="flex min-h-full flex-col items-center justify-center gap-3 bg-bg text-fg-muted">
      <Spinner className="h-5 w-5" />
      <p className="text-sm">{label}</p>
    </div>
  );
}

export default function App() {
  const { data, isLoading, error, refetch, isFetching } = useAuthState();

  if (isLoading) return <BootScreen label="正在加载控制台…" />;

  // A 401 here is not a connectivity problem: the backend answered and said the
  // session is gone. Say so, instead of sending the operator hunting for a
  // network fault while the login screen is one reload away.
  if (error instanceof ApiError && error.status === 401) {
    return <LoginPage mode="login" publicApi={data?.public_api ?? false} />;
  }

  if (error) {
    return (
      <div className="flex min-h-full items-center justify-center bg-bg px-4">
        <div className="w-full max-w-md rounded-card border border-line bg-surface p-6 text-center shadow-card">
          <span className="mx-auto grid h-10 w-10 place-items-center rounded-full bg-danger/10 text-danger">
            <AlertTriangle className="h-5 w-5" aria-hidden />
          </span>
          <h1 className="mt-3 text-sm font-semibold text-fg">无法连接后端服务</h1>
          <p className="mt-1.5 wrap-break-word text-xs text-fg-muted">{errorMessage(error)}</p>
          <Button className="mt-4" variant="secondary" icon={RotateCw} loading={isFetching} onClick={() => void refetch()}>
            重试
          </Button>
        </div>
      </div>
    );
  }

  if (!data) return <BootScreen label="正在读取状态…" />;
  if (data.needs_setup) return <LoginPage mode="setup" publicApi={data.public_api} />;
  if (!data.authenticated) return <LoginPage mode="login" publicApi={data.public_api} />;

  return (
    <AccountProvider>
      <Routes>
        <Route path="/" element={<AppLayout publicApi={data.public_api} apiId={data.api_id} />}>
          <Route index element={<Dashboard />} />
          <Route path="deliveries" element={<DeliveriesPage />} />
          <Route path="traffic" element={<TrafficPage />} />
          <Route path="accounts" element={<AccountsPage />} />
          <Route path="sources" element={<SourcesPage />} />
          <Route path="destinations" element={<DestinationsPage />} />
          <Route path="routes" element={<RoutesPage />} />
          <Route path="routes/:id" element={<RouteDetailPage />} />
          <Route path="rss" element={<RssPage />} />
          <Route path="library" element={<LibraryPage />} />
          <Route path="settings" element={<SettingsPage publicApi={data.public_api} apiId={data.api_id} />} />
          <Route path="diagnostics" element={<DiagnosticsPage />} />
        </Route>
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </AccountProvider>
  );
}
