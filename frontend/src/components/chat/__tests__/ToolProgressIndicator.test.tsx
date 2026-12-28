import { render, screen } from "@testing-library/react";
import { ToolProgressIndicator } from "../ToolProgressIndicator";
import type { ToolCallEntry } from "@/types/agent";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, string | number>) => {
      if (key === "toolProgress.step") return `Step ${values?.step} · ${values?.tool}`;
      if (key === "toolProgress.toolsRunning") return `${values?.count} tools running`;
      if (key === "toolProgress.toolsCompleted") return `${values?.count} tools completed`;
      if (key === "toolProgress.earlier") return `+${values?.count} earlier`;
      if (key === "toolProgress.etaSeconds") return `~${values?.seconds}s left`;
      return key;
    },
  }),
}));

function makeTc(overrides: Partial<ToolCallEntry> = {}): ToolCallEntry {
  return {
    id: "tc-1",
    tool: "backtest",
    arguments: {},
    status: "running",
    timestamp: Date.now(),
    ...overrides,
  };
}

describe("ToolProgressIndicator", () => {
  const failure = {
    market_issue: "network_failure",
    sources: ["yahoo", "yfinance"],
    missing: ["AA.US", "^IXIC", "GC=F"],
  };

  it("shows the market failure reason and attempted fallback chain without repeating the source argument", () => {
    const { container } = render(<ToolProgressIndicator toolCalls={[
      makeTc({ tool: "get_market_data", status: "error", arguments: { source: "yahoo" }, preview: JSON.stringify(failure) }),
    ]} />);
    expect(screen.getByText("toolProgress.market.network_failure")).toBeInTheDocument();
    expect(screen.getByText("yahoo → yfinance")).toBeInTheDocument();
    expect(screen.getByText("AA.US, ^IXIC, GC=F")).toBeInTheDocument();
    expect(screen.queryByText("yahoo")).not.toBeInTheDocument();
    expect(container.querySelector("svg.text-danger")).toBeInTheDocument();
    expect(container).not.toHaveTextContent("market_issue");
  });

  it("keeps partial market results distinct between groups of successful calls", () => {
    const marketCall = makeTc({ tool: "get_market_data", status: "ok" });
    const { container } = render(<ToolProgressIndicator toolCalls={[
      { ...marketCall, id: "ok-1" },
      { ...marketCall, id: "ok-2" },
      { ...marketCall, id: "partial", preview: JSON.stringify(failure) },
      { ...marketCall, id: "ok-3" },
    ]} />);
    expect(screen.getByText("×2")).toBeInTheDocument();
    expect(screen.getByText("toolProgress.market.partial")).toBeInTheDocument();
    expect(screen.getByText("toolProgress.market.network_failure")).toBeInTheDocument();
    expect(container.querySelectorAll("svg.text-success")).toHaveLength(3);
    expect(container.querySelector("svg.text-danger")).not.toBeInTheDocument();
  });

  it("can identify a new provider without requiring a UI registry update", () => {
    const preview = JSON.stringify({ ...failure, sources: ["new_source_2026"], missing: [] });
    render(<ToolProgressIndicator toolCalls={[makeTc({ tool: "get_market_data", status: "error", preview })]} />);
    expect(screen.getByText("new_source_2026")).toBeInTheDocument();
    expect(screen.queryByText("toolProgress.market.missing")).not.toBeInTheDocument();
  });

  it.each(["fetch_failed", "source_unavailable", "no_data", "invalid_data", "unsupported_interval", "unknown_symbol"])(
    "maps %s to a translation and omits empty fields", (reason) => {
      const preview = JSON.stringify({ market_issue: reason, sources: [], missing: ["600522.SH"] });
      render(<ToolProgressIndicator toolCalls={[
        makeTc({ tool: "get_market_data", status: "no_data", preview }),
      ]} />);
      expect(screen.getByText(`toolProgress.market.${reason}`)).toBeInTheDocument();
      expect(screen.getByText("600522.SH")).toBeInTheDocument();
      expect(screen.queryByText("toolProgress.market.sources")).not.toBeInTheDocument();
      expect(screen.queryByText("toolProgress.market.partial")).not.toBeInTheDocument();
    },
  );

  it("leaves other tools and pending calls alone, even for a valid market preview", () => {
    const preview = JSON.stringify(failure);
    const { container } = render(<ToolProgressIndicator toolCalls={[
      makeTc({ tool: "get_stock_news", status: "error", preview }),
      makeTc({ id: "live", tool: "get_market_data", status: "running", preview }),
      makeTc({ id: "held", tool: "get_market_data", status: "needs_resolution", preview }),
    ]} />);
    expect(container).not.toHaveTextContent("toolProgress.market");
    expect(container).not.toHaveTextContent("yahoo");
    expect(screen.getByText("toolProgress.needsResolution")).toBeInTheDocument();
  });

  it("never exposes raw, truncated, malformed or untrusted preview data", () => {
    const previews = [
      undefined, "", "null", "provider: secret", '{"_unresolved":["OLD.US"]}',
      JSON.stringify(failure).slice(0, -1),
      JSON.stringify({ ...failure, market_issue: "secret" }),
      JSON.stringify({ ...failure, error: "secret" }),
      JSON.stringify({ ...failure, missing: "secret" }),
      JSON.stringify({ ...failure, missing: ["sk-secret"] }),
      JSON.stringify({ ...failure, missing: ["https://secret"] }),
      JSON.stringify({ ...failure, missing: ["A", "B", "C", "D"] }),
      JSON.stringify({ ...failure, sources: ["Bearer secret"] }),
      JSON.stringify({ ...failure, sources: [{}] }),
    ];
    const { container } = render(<ToolProgressIndicator toolCalls={previews.map((preview, i) =>
      makeTc({ id: String(i), tool: "get_market_data", status: "ok", preview, arguments: { symbol: "SPY" } })
    )} />);
    expect(container).not.toHaveTextContent("toolProgress.market");
    expect(container).not.toHaveTextContent(/secret|OLD.US|yahoo/);
    expect(screen.getByText("SPY")).toBeInTheDocument();
    expect(screen.getByText(`×${previews.length}`)).toBeInTheDocument();
  });

  it("labels the held instrument and keeps a separate red icon for actual source failures", () => {
    const { container } = render(<ToolProgressIndicator toolCalls={[
      makeTc({ tool: "get_market_data", status: "needs_resolution", arguments: { codes: "MSFT.US", source: "yahoo" } }),
      makeTc({ id: "real", tool: "get_market_data", status: "error", arguments: { codes: "AAPL.US" } }),
      makeTc({ id: "empty", tool: "get_stock_news", status: "no_data" }),
    ]} />);
    expect(screen.getByText("toolProgress.needsResolution")).toBeInTheDocument();
    expect(screen.getByText("toolProgress.noData")).toBeInTheDocument();
    expect(screen.getByText("MSFT.US")).toBeInTheDocument();
    expect(container.querySelectorAll("svg.text-danger")).toHaveLength(1);
    expect(container.querySelector("svg.text-success")).not.toBeInTheDocument();
    expect(container.querySelector("svg.animate-spin")).not.toBeInTheDocument();
  });

  it("keeps completed tools visible for the remainder of the attempt", () => {
    const tcs = [makeTc({ status: "ok" }), makeTc({ id: "tc-2", status: "error" })];
    render(<ToolProgressIndicator toolCalls={tcs} />);
    expect(screen.getAllByText(/Run the backtest/)).toHaveLength(2);
  });

  it("renders nothing for empty array", () => {
    const { container } = render(<ToolProgressIndicator toolCalls={[]} />);
    expect(container.innerHTML).toBe("");
  });

  it("renders single running tool", () => {
    const tcs = [makeTc({ elapsed_s: 5 })];
    render(<ToolProgressIndicator toolCalls={tcs} />);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByText(/Run the backtest/)).toBeInTheDocument();
    expect(screen.getByText("5s")).toBeInTheDocument();
  });

  it("uses the shared elapsed format for persisted completed steps", () => {
    render(<ToolProgressIndicator toolCalls={[
      makeTc({ status: "ok", elapsed_s: undefined, elapsed_ms: 65_000 }),
    ]} />);

    expect(screen.getByText("1m 5s")).toHaveAttribute("aria-hidden", "true");
  });

  it("renders multiple running tools without a second status header", () => {
    const tcs = [
      makeTc({ id: "tc-1", tool: "bash" }),
      makeTc({ id: "tc-2", tool: "write_file" }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);
    expect(screen.queryByText("2 tools running")).not.toBeInTheDocument();
    expect(screen.getByText(/Run command/)).toBeInTheDocument();
    expect(screen.getByText(/Generate code/)).toBeInTheDocument();
  });

  it("renders repeated tool names as distinct rows keyed by unique ids", () => {
    const tcs = [
      makeTc({ id: "backtest#1", status: "ok" }),
      makeTc({ id: "backtest#2", status: "running" }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);
    expect(screen.getAllByText(/Run the backtest/)).toHaveLength(2);
  });

  it("shows every row when ActivityLine is expanded", () => {
    const tcs = [
      makeTc({ id: "tc-1", tool: "bash" }),
      makeTc({ id: "tc-2", tool: "write_file" }),
      makeTc({ id: "tc-3", tool: "backtest" }),
      makeTc({ id: "tc-4", tool: "read_file" }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);

    expect(screen.getByText(/Run command/)).toBeInTheDocument();
    expect(screen.getByText(/Generate code/)).toBeInTheDocument();
    expect(screen.getByText(/Run the backtest/)).toBeInTheDocument();
    expect(screen.getByText(/Read file/)).toBeInTheDocument();
  });

  it("renders rows chronologically with the running call last", () => {
    const tcs = [
      makeTc({ id: "tc-1", tool: "bash", status: "ok" }),
      makeTc({ id: "tc-2", tool: "write_file", status: "error" }),
      makeTc({ id: "tc-3", tool: "backtest", status: "ok" }),
      makeTc({ id: "tc-4", tool: "read_file", status: "running" }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);

    const labels = screen
      .getAllByText(/Run command|Generate code|Run the backtest|Read file/)
      .map((node) => node.textContent);
    expect(labels).toEqual([
      "Run command",
      "Generate code",
      "Run the backtest",
      "Read file",
    ]);
  });

  it("coalesces consecutive successful calls of the same tool into one ×N row", () => {
    const tcs = [
      makeTc({ id: "bt-1", status: "ok", arguments: { symbol: "AAPL" }, elapsed_ms: 300 }),
      makeTc({ id: "bt-2", status: "ok", arguments: { symbol: "MSFT" }, elapsed_ms: 400 }),
      makeTc({ id: "sh-1", tool: "bash", status: "running" }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);

    expect(screen.getAllByText(/Run the backtest/)).toHaveLength(1);
    expect(screen.getByText("×2")).toBeInTheDocument();
    expect(screen.getByText("AAPL, MSFT")).toBeInTheDocument();
    expect(screen.getByText("0.7s")).toBeInTheDocument();
  });

  it("shows determinate progress bar when progress data exists", () => {
    const tcs = [
      makeTc({
        progress: { current: 5, total: 10, stage: "Processing" },
      }),
    ];
    render(<ToolProgressIndicator toolCalls={tcs} />);
    expect(screen.getByText("Processing")).toBeInTheDocument();
    expect(screen.getByText("5/10")).toBeInTheDocument();
    // Should have a progressbar element
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
  });

  it("leaves announcements to ActivityLine and hides ticking elapsed numerals", () => {
    render(<ToolProgressIndicator toolCalls={[makeTc({ elapsed_s: 5 })]} />);

    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByText("5s")).toHaveAttribute("aria-hidden", "true");
  });
});
