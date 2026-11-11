import * as RadixSwitch from "@radix-ui/react-switch";
import { useId, type ReactNode } from "react";
import { cn } from "../../lib/cn";

export interface SwitchProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  label?: ReactNode;
  description?: ReactNode;
  className?: string;
  id?: string;
}

/**
 * Radix switch: real button semantics, keyboard toggling and aria-checked for
 * free. The visual layer is ours so it matches the rest of the controls.
 */
export function Switch({ checked, onChange, disabled, label, description, className, id }: SwitchProps) {
  const autoId = useId();
  const switchId = id ?? autoId;
  return (
    <div className={cn("flex items-start justify-between gap-3", className)}>
      {label || description ? (
        <label htmlFor={switchId} className="min-w-0 cursor-pointer">
          {label ? <div className="text-sm font-medium text-fg">{label}</div> : null}
          {description ? <div className="mt-0.5 text-xs leading-relaxed text-fg-muted">{description}</div> : null}
        </label>
      ) : null}
      <RadixSwitch.Root
        id={switchId}
        checked={checked}
        onCheckedChange={onChange}
        disabled={disabled}
        aria-label={typeof label === "string" ? label : undefined}
        className={cn(
          "relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full border transition-colors duration-200 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-primary/40 focus-visible:ring-offset-2 focus-visible:ring-offset-surface disabled:cursor-not-allowed disabled:opacity-50",
          checked ? "border-primary bg-primary" : "border-line-strong bg-surface-3"
        )}
      >
        <RadixSwitch.Thumb
          className={cn(
            "pointer-events-none block h-4 w-4 rounded-full bg-white shadow-xs transition-transform duration-200 ease-spring",
            checked ? "translate-x-[18px]" : "translate-x-0.5"
          )}
        />
      </RadixSwitch.Root>
    </div>
  );
}
