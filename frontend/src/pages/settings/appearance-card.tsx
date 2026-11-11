import { Monitor, Moon, Palette, Sun } from "lucide-react";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Tabs } from "../../components/ui/tabs";
import { useTheme, type ThemeMode } from "../../providers/theme-provider";

export function AppearanceCard() {
  const { mode, setMode } = useTheme();
  return (
    <Card>
      <CardHeader icon={Palette} title="外观" description="主题会记住在这台设备上" />
      <CardBody className="space-y-3">
        <Tabs
          variant="segmented"
          value={mode}
          onChange={(value) => setMode(value as ThemeMode)}
          items={[
            { value: "system", label: "跟随系统", icon: Monitor },
            { value: "light", label: "浅色", icon: Sun },
            { value: "dark", label: "深色", icon: Moon },
          ]}
        />
        <p className="text-xs text-fg-subtle">深色主题适合长时间盯着投递日志。</p>
      </CardBody>
    </Card>
  );
}
