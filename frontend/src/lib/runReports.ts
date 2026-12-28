import { useTranslation } from "react-i18next";
import i18n from "@/i18n";
import type { RunData } from "@/lib/api";

const statusLabels = {
  success: "notices.completed", complete: "notices.completed", completed: "notices.completed",
  done: "notices.completed", partial: "notices.partial", failed: "notices.failed",
  interrupted: "notices.interrupted", unknown: "reports.unknown", running: "deskRun.status.running",
  cancelled: "deskRun.status.cancelled", pending: "deskRun.status.pending", blocked: "deskRun.status.blocked",
} as const;

export function useReportStatus() {
  const { t } = useTranslation();
  return (status: string) => Object.prototype.hasOwnProperty.call(statusLabels, status)
    ? t(statusLabels[status as keyof typeof statusLabels]) : status;
}

// trade_log is capped at the first 500 rows server-side, which drops the most
// recent trades of a long run; the full trades.csv rows come alongside it.
export function runTrades(
  run: Pick<RunData, "artifacts_trades_csv" | "trade_log">,
): Array<Record<string, string>> {
  return run.artifacts_trades_csv?.length ? run.artifacts_trades_csv : run.trade_log || [];
}


export function personalMarketLabel(run: RunData): string {
  const market = run.run_card?.backtest?.market;
  return market === "hk" || market === "us" || market === "cn_a" ? i18n.t(`paper.${market}`) : "";
}

function hasItems(value: unknown): boolean {
  return Array.isArray(value) && value.length > 0;
}

function hasObjectKeys(value: unknown): boolean {
  return !!value && typeof value === "object" && Object.keys(value).length > 0;
}

export function isReportWorthyRun(run: Pick<
  RunData,
  "metrics" | "run_card" | "equity_curve" | "trade_log" | "price_series" | "trade_markers" | "validation" | "artifacts"
> | null | undefined): boolean {
  if (!run) return false;
  if (hasObjectKeys(run.metrics)) return true;
  if (hasObjectKeys(run.run_card)) return true;
  if (hasItems(run.equity_curve)) return true;
  if (hasItems(run.trade_log)) return true;
  if (hasItems(run.trade_markers)) return true;
  if (hasObjectKeys(run.validation)) return true;
  if (run.price_series && Object.values(run.price_series).some(hasItems)) return true;
  return (run.artifacts || []).some((artifact) =>
    /(?:metrics|equity|trades|positions|ohlcv|validation|strategy)\.(?:csv|json|pine|py)$/i.test(artifact.name),
  );
}
