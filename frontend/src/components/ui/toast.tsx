import { Toaster as SonnerToaster, toast } from "sonner";
import { useTheme } from "../../providers/theme-provider";

export { toast };

export function Toaster() {
  const { resolved } = useTheme();
  return (
    <SonnerToaster
      theme={resolved}
      position="top-right"
      offset={16}
      closeButton
      richColors={false}
      toastOptions={{
        classNames: {
          toast: "rounded-control! border! border-line! bg-surface! text-fg! shadow-card!",
          description: "text-fg-muted!",
          actionButton: "bg-primary! text-primary-fg!",
          cancelButton: "bg-surface-2! text-fg-muted!",
        },
      }}
    />
  );
}
