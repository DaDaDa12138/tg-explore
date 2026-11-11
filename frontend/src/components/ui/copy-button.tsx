import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { Button, type ButtonProps } from "./button";
import { toast } from "./toast";

export interface CopyButtonProps extends Omit<ButtonProps, "onClick" | "children"> {
  value: string;
  label?: string;
}

export function CopyButton({ value, label = "复制", size = "sm", ...props }: CopyButtonProps) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      size={size}
      variant="ghost"
      icon={copied ? Check : Copy}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value);
          setCopied(true);
          toast.success("已复制");
          window.setTimeout(() => setCopied(false), 1500);
        } catch {
          toast.error("复制失败，请手动选择文本");
        }
      }}
      {...props}
    >
      {label}
    </Button>
  );
}
