import * as RadixDialog from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";
import { Button } from "./button";

const SIZES = {
  sm: "w-[min(420px,calc(100vw-2rem))]",
  md: "w-[min(560px,calc(100vw-2rem))]",
  lg: "w-[min(760px,calc(100vw-2rem))]",
  xl: "w-[min(960px,calc(100vw-2rem))]",
} as const;

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title?: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  size?: keyof typeof SIZES;
  className?: string;
  /** Keep the dialog open when the overlay is clicked (for destructive flows). */
  dismissible?: boolean;
}

function DialogFrame({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  size = "md",
  className,
  dismissible = true,
}: DialogProps) {
  const heading = title ?? "对话框";
  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => (!next ? onClose() : undefined)}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-50 bg-black/50 backdrop-blur-[2px] data-[state=open]:animate-fade-in" />
        <RadixDialog.Content
          onPointerDownOutside={(event) => {
            if (!dismissible) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (!dismissible) event.preventDefault();
          }}
          className={cn(
            "fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-3rem)] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-card border border-line bg-surface text-fg shadow-pop focus:outline-hidden data-[state=open]:animate-pop",
            // Phones get a full-screen sheet: 100dvh is the height without the
            // collapsing browser chrome, so the footer stays tappable.
            "max-sm:left-0! max-sm:top-0! max-sm:h-dvh! max-sm:max-h-dvh! max-sm:w-full! max-sm:max-w-none! max-sm:translate-x-0! max-sm:translate-y-0! max-sm:rounded-none! max-sm:border-0!",
            SIZES[size],
            className
          )}
        >
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-4 py-3">
            <div className="min-w-0">
              <RadixDialog.Title className="text-sm font-semibold text-fg">{heading}</RadixDialog.Title>
              {description ? (
                <RadixDialog.Description className="mt-0.5 text-xs leading-relaxed text-fg-muted">
                  {description}
                </RadixDialog.Description>
              ) : (
                <RadixDialog.Description className="sr-only">{heading}</RadixDialog.Description>
              )}
            </div>
            <RadixDialog.Close asChild>
              <Button size="icon-sm" className="h-11 w-11 sm:h-8 sm:w-8" variant="ghost" aria-label="关闭">
                <X className="h-4 w-4" />
              </Button>
            </RadixDialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-4 scrollbar-thin">{children}</div>
          {footer ? (
            <div className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-line bg-surface px-4 py-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
              {footer}
            </div>
          ) : null}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

export function Dialog(props: DialogProps) {
  return <DialogFrame {...props} />;
}

export interface DrawerProps {
  open: boolean;
  onClose: () => void;
  title?: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  className?: string;
  /** Width on desktop. */
  width?: "md" | "lg";
}

/**
 * Side sheet built on Radix Dialog so focus trapping, Escape and the scroll
 * lock are handled by the primitive instead of hand-written listeners.
 */
export function Drawer({ open, onClose, title, description, children, footer, className, width = "md" }: DrawerProps) {
  const heading = title ?? "详情";
  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => (!next ? onClose() : undefined)}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-50 bg-black/50 backdrop-blur-[2px] data-[state=open]:animate-fade-in" />
        <RadixDialog.Content
          className={cn(
            "fixed inset-y-0 right-0 z-50 flex h-dvh w-full flex-col overflow-hidden border-l border-line bg-surface text-fg shadow-pop focus:outline-hidden data-[state=open]:animate-slide-in-right",
            "max-sm:border-0",
            width === "lg" ? "sm:max-w-2xl" : "sm:max-w-xl",
            className
          )}
        >
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-4 py-3">
            <div className="min-w-0">
              <RadixDialog.Title className="text-sm font-semibold text-fg">{heading}</RadixDialog.Title>
              {description ? (
                <RadixDialog.Description className="mt-0.5 text-xs leading-relaxed text-fg-muted">
                  {description}
                </RadixDialog.Description>
              ) : (
                <RadixDialog.Description className="sr-only">{heading}</RadixDialog.Description>
              )}
            </div>
            <RadixDialog.Close asChild>
              <Button size="icon-sm" variant="ghost" aria-label="关闭">
                <X className="h-4 w-4" />
              </Button>
            </RadixDialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-4 scrollbar-thin">{children}</div>
          {footer ? (
            <div className="flex shrink-0 items-center justify-end gap-2 border-t border-line px-4 py-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
              {footer}
            </div>
          ) : null}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

export interface ConfirmDialogProps {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: ReactNode;
  description?: ReactNode;
  confirmText?: string;
  cancelText?: string;
  tone?: "danger" | "primary";
  loading?: boolean;
}

export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  description,
  confirmText = "确认",
  cancelText = "取消",
  tone = "danger",
  loading = false,
}: ConfirmDialogProps) {
  return (
    <Dialog
      open={open}
      onClose={onClose}
      title={title}
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={loading}>
            {cancelText}
          </Button>
          <Button variant={tone === "danger" ? "danger" : "primary"} onClick={onConfirm} loading={loading}>
            {confirmText}
          </Button>
        </>
      }
    >
      {description ? <p className="text-sm leading-relaxed text-fg-muted">{description}</p> : null}
    </Dialog>
  );
}
