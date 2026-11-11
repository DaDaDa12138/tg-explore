import { Component, type ErrorInfo, type ReactNode } from "react";
import { AlertTriangle, RotateCw } from "lucide-react";
import { Button } from "./ui/button";

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

/**
 * Last line of defence for a render crash. Without it React unmounts the whole
 * tree and the operator gets a blank page while the delivery workers keep
 * running — the screen is empty, so it reads as "everything died".
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("[ui] render failed", error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="flex min-h-full items-center justify-center bg-bg px-4 py-10">
        <div className="w-full max-w-lg rounded-card border border-line bg-surface p-6 shadow-card">
          <span className="grid h-10 w-10 place-items-center rounded-full bg-danger/10 text-danger">
            <AlertTriangle className="h-5 w-5" aria-hidden />
          </span>
          <h1 className="mt-3 text-sm font-semibold text-fg">界面渲染出错</h1>
          <p className="mt-1.5 text-xs leading-relaxed text-fg-muted">
            这一屏的数据让页面崩溃了，后端和转发任务不受影响。刷新后可以继续使用；如果每次都出现，请把下面的报错信息反馈给维护者。
          </p>
          <pre className="mt-3 max-h-40 overflow-auto whitespace-pre-wrap wrap-break-word rounded-control bg-surface-2 p-3 text-[11px] leading-relaxed text-fg-muted">
            {error.message}
          </pre>
          <div className="mt-4 flex flex-wrap gap-2">
            <Button variant="primary" icon={RotateCw} onClick={() => window.location.reload()}>
              刷新页面
            </Button>
            <Button variant="ghost" onClick={() => this.setState({ error: null })}>
              重试渲染
            </Button>
          </div>
        </div>
      </div>
    );
  }
}
