import { fireEvent, render, screen } from "@testing-library/react";
import { paperApi } from "@/lib/api";
import { PaperReconciliationPanel } from "../PaperReconciliationPanel";

vi.mock("@/lib/api", () => ({ paperApi: { reconcile: vi.fn() } }));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

test("reads a selected ledger on demand and exposes the precise mismatching field", async () => {
  vi.mocked(paperApi.reconcile).mockResolvedValue({
    account_id: "ledger-1", revision: 2, reconciled: false,
    summary: { steps_checked: 2, fills_checked: 1, nav_rows_checked: 2, issue_count: 1 },
    issues: [{ code: "fee_mismatch", path: "steps[1].fills[0].fee", expected: 5.01, actual: 0 }],
    not_verified: [],
  });
  render(<PaperReconciliationPanel accountId="ledger-1" />);
  expect(paperApi.reconcile).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "paper.checkLedger" }));
  expect(await screen.findByRole("status")).toHaveTextContent("paper.ledgerMismatches");
  expect(screen.getByText("steps[1].fills[0].fee")).toBeVisible();
  expect(paperApi.reconcile).toHaveBeenCalledWith("ledger-1");
});
