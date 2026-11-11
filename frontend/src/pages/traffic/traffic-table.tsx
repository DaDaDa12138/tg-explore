import { fmtBytes, fmtPercent } from "../../lib/format";
import { ProgressBar } from "../../components/ui/progress";
import { Table, TableEmpty, Td, Th, Tr } from "../../components/ui/table";
import type { TrafficRow } from "../../types";

export function TrafficTable({ rows, empty }: { rows: TrafficRow[]; empty: string }) {
  return (
    <Table>
      <thead>
        <tr>
          <Th>名称</Th>
          <Th className="text-right">下载</Th>
          <Th className="text-right">上传</Th>
          <Th className="text-right">合计</Th>
          <Th className="w-32">占比</Th>
        </tr>
      </thead>
      <tbody>
        {rows.length === 0 ? (
          <TableEmpty colSpan={5}>{empty}</TableEmpty>
        ) : (
          rows.map((row) => (
            <Tr key={row.id}>
              <Td>
                <span className="block max-w-88 truncate" title={row.name}>
                  {row.name}
                </span>
              </Td>
              <Td className="whitespace-nowrap text-right tabular-nums text-fg-muted">{fmtBytes(row.down)}</Td>
              <Td className="whitespace-nowrap text-right tabular-nums text-fg-muted">{fmtBytes(row.up)}</Td>
              <Td className="whitespace-nowrap text-right font-medium tabular-nums">{fmtBytes(row.total)}</Td>
              <Td>
                <div className="flex items-center gap-2">
                  <ProgressBar value={row.share * 100} height={4} className="flex-1" />
                  <span className="w-10 text-right text-xs tabular-nums text-fg-subtle">
                    {fmtPercent(row.share * 100, 1)}
                  </span>
                </div>
              </Td>
            </Tr>
          ))
        )}
      </tbody>
    </Table>
  );
}
