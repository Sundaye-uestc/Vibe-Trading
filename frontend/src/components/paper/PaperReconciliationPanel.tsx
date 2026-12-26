import { useState } from "react";
import { useTranslation } from "react-i18next";
import { paperApi, type PaperReconciliation } from "@/lib/api";

export function PaperReconciliationPanel({ accountId }: { accountId: string }) {
  const { t } = useTranslation();
  const [checking, setChecking] = useState(false);
  const [report, setReport] = useState<PaperReconciliation | null>(null);
  const [error, setError] = useState("");

  async function check() {
    setChecking(true);
    setError("");
    setReport(null);
    try {
      setReport(await paperApi.reconcile(accountId));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setChecking(false);
    }
  }
  return (
    <section className="studio-paper-panel">
      <button className="studio-paper-button" type="button" onClick={check} disabled={checking}>
        {t(checking ? "paper.checkingLedger" : "paper.checkLedger")}
      </button>
      {error && <p role="alert" className="studio-paper-alert">{error}</p>}
      {report && <>
        <p role="status" className="mt-3 font-medium">
          {t(!report.reconciled ? "paper.ledgerMismatches" : report.summary.steps_checked
            ? "paper.ledgerMatches" : "paper.ledgerEmpty", { count: report.summary.issue_count })}
        </p>
        <p className="mt-1 text-sm">{t("paper.ledgerChecked", { revision: report.revision,
          steps: report.summary.steps_checked, fills: report.summary.fills_checked, nav: report.summary.nav_rows_checked })}</p>
        {report.issues.length > 0 && <ul className="mt-2 max-h-52 space-y-2 overflow-auto text-sm">
          {report.issues.map((issue, i) => <li key={`${issue.path}-${i}`} className="break-words">
            <code>{issue.path}</code>{" · "}
            {t("paper.ledgerDifference", { expected: JSON.stringify(issue.expected), actual: JSON.stringify(issue.actual) })}
          </li>)}
        </ul>}
        <p className="mt-2 text-xs text-muted-foreground">{t("paper.ledgerLimits")}</p>
      </>}
    </section>
  );
}
