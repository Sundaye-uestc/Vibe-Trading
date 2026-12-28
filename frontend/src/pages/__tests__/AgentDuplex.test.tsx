import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { Agent } from "@/pages/Agent";
import { useAgentStore } from "@/stores/agent";
import { ApiError, type PendingInput, type SessionActivity } from "@/lib/api";

const api = vi.hoisted(() => ({
  cancelSession: vi.fn(), cancelBackground: vi.fn(), listSessionActivity: vi.fn(),
  pendingInputs: vi.fn(), discardInput: vi.fn(), resumeInputs: vi.fn(), forkSession: vi.fn(),
  getRun: vi.fn(), getRunPine: vi.fn(async () => ({ exists: false })), getSession: vi.fn(), getSessionMessages: vi.fn(), sendMessage: vi.fn(),
  getLLMSettings: vi.fn(), getGoal: vi.fn(), autoTitleSession: vi.fn(),
  sseUrl: vi.fn((sid: string) => `/sessions/${sid}/events`),
}));
const stream = vi.hoisted(() => ({ connect: vi.fn(), disconnect: vi.fn(), onStatusChange: vi.fn() }));
vi.mock("@/lib/api", async () => ({ ...await vi.importActual("@/lib/api"), api }));
vi.mock("@/hooks/useSSE", () => ({ useSSE: () => stream }));

const sid = "current";
const queued = (id: string, text = "Check the date"): PendingInput => ({
  input_id: id, status: "queued", content: text, queued_at: 1000, queued_during: "turn",
});
const running = (id: string): SessionActivity => ({
  session_id: id, title: `Study ${id}`, attempt_id: `run-${id}`, started_at: 1000,
  running: true, pending_count: 0, background_tasks: [],
});
const reply = (id: string, status = "completed") => ({
  role: "assistant", message_id: "reply-" + id, linked_attempt_id: id,
  created_at: "2026-02-03T17:00:00Z", content: "Answer " + id, metadata: { status },
});
const user = (id: string, content: string) => ({
  role: "user", message_id: id, created_at: "2026-02-03T16:59:00Z", content,
});
const store = () => useAgentStore.getState();
let waiting: PendingInput[];
let work: SessionActivity[];
const emit = async (name: string, data: Record<string, unknown>) => {
  const handlers = stream.connect.mock.calls.at(-1)![1];
  await act(async () => { await handlers[name](data); });
};

async function showChat() {
  const router = createMemoryRouter([{ path: "/", element: <Agent /> }], {
    initialEntries: ["/?session=" + sid],
  });
  render(<RouterProvider router={router} />);
  await waitFor(() => expect(stream.connect).toHaveBeenCalled());
  await waitFor(() => expect(store().sessionLoading).toBe(false));
  return router;
}

function submit(text: string) {
  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: "Enter", code: "Enter" });
}

beforeEach(() => {
  vi.clearAllMocks();
  store().reset();
  waiting = [];
  work = [];
  api.pendingInputs.mockImplementation(async (id: string) => ({ items: id === sid ? waiting : [] }));
  api.listSessionActivity.mockImplementation(async () => ({ items: work }));
  api.getSession.mockResolvedValue({});
  api.getSessionMessages.mockResolvedValue([]);
  api.getGoal.mockResolvedValue(null);
  api.autoTitleSession.mockResolvedValue({});
  api.getLLMSettings.mockResolvedValue({ providers: [], provider: "test", model_name: "test", sse_timeout_seconds: 90 });
  Object.defineProperty(HTMLElement.prototype, "scrollTo", { configurable: true, value: vi.fn() });
});

afterEach(cleanup);

it("accepts a correction without interrupting the stream and delivers each ID only once", async () => {
  api.getSessionMessages.mockResolvedValue([user("before", "Check the date")]);
  await showChat();
  await emit("attempt.started", { attempt_id: "turn" });
  await emit("text_delta", { attempt_id: "turn", delta: "Draft" });
  expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
  expect(screen.getByTitle("Stop generation")).toBeEnabled();
  expect(screen.getByRole("button", { name: "Add instruction" })).toBeDisabled();
  api.sendMessage.mockImplementationOnce(async () => {
    waiting = [queued("q1")];
    return { status: "queued", input_id: "q1", position: 1, attempt_id: "turn" };
  });
  submit("Check the date");
  const list = await screen.findByRole("list", { name: "Waiting messages" });
  expect(within(list).getByText("Check the date")).toBeInTheDocument();
  expect(store().messages.filter(m => m.type === "user")).toHaveLength(1);
  expect(await screen.findByText("Draft")).toBeInTheDocument();
  waiting = [];
  const data = { input_id: "q1", message_id: "msg1", content: "Check the date", attempt_id: "turn" };
  await emit("input.delivered", data);
  await emit("input.delivered", data);
  await emit("message.received", { ...data, role: "user" });
  expect(screen.queryByRole("list", { name: "Waiting messages" })).toBeNull();
  expect(store().messages.map(m => m.id)).toEqual(["before", "msg1"]);
  expect(store().activity?.attemptId).toBe("turn");
  expect(store().status).toBe("streaming");
  expect(api.cancelSession).not.toHaveBeenCalled();
});

it("does not requeue an input delivered before the HTTP 202 arrives", async () => {
  await showChat();
  await emit("attempt.started", { attempt_id: "turn" });
  let acknowledge!: (value: unknown) => void;
  api.sendMessage.mockReturnValueOnce(new Promise(resolve => { acknowledge = resolve; }));
  submit("Check the date");
  submit("Check the date");
  expect(api.sendMessage).toHaveBeenCalledTimes(1);
  await emit("input.delivered", { input_id: "q1", message_id: "q1", content: "Check the date", attempt_id: "turn" });
  await act(async () => { acknowledge({ status: "queued", input_id: "q1", position: 1, attempt_id: "turn" }); });
  expect(screen.queryByRole("list", { name: "Waiting messages" })).toBeNull();
  expect(store().messages.filter(m => m.content === "Check the date")).toHaveLength(1);
});

it("keeps the draft on queue overflow and preserves the original stop target", async () => {
  await showChat();
  await emit("attempt.started", { attempt_id: "turn" });
  api.sendMessage.mockRejectedValueOnce(new ApiError("Queue full", 409));
  submit("not lost");
  await waitFor(() => expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly"));
  expect(screen.getByRole("textbox")).toHaveValue("not lost");
  expect(store().messages).toHaveLength(0);
  api.cancelSession.mockResolvedValue({ status: "cancelled" });
  await act(async () => { fireEvent.click(screen.getByTitle("Stop generation")); });
  expect(api.cancelSession).toHaveBeenCalledWith(sid, "turn");
});

it("removes optimistic bubbles when a turn started in a different client", async () => {
  await showChat();
  api.sendMessage.mockImplementationOnce(async () => {
    waiting = [queued("q1")];
    return { status: "queued", input_id: "q1", position: 1, attempt_id: "external" };
  });
  submit("Check the date");
  await screen.findByRole("list", { name: "Waiting messages" });
  expect(store().activity?.attemptId).toBe("external");
  expect(store().messages).toHaveLength(0);
});

it("restores a paused FIFO after navigation, discards only the chosen input and resumes explicitly", async () => {
  waiting = [queued("first", "one"), queued("second", "two")];
  const router = await showChat();
  expect(screen.getAllByRole("listitem").map(row => row.textContent)).toEqual(["1one", "2two"]);
  expect(api.resumeInputs).not.toHaveBeenCalled();
  await act(async () => { await router.navigate("/?session=other"); });
  expect(screen.queryByText("two")).toBeNull();
  await act(async () => { await router.navigate("/?session=current"); });
  api.discardInput.mockImplementationOnce(async () => { waiting = [waiting[1]]; });
  fireEvent.click(await screen.findByRole("button", { name: "Remove message 1" }));
  await waitFor(() => expect(screen.queryByText("one")).toBeNull());
  expect(api.discardInput).toHaveBeenCalledWith(sid, "first");
  expect(screen.getByText("two")).toBeInTheDocument();
  api.resumeInputs.mockResolvedValueOnce({ attempt_id: "second-turn", message_id: "second" });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Resume queue" })); });
  expect(api.resumeInputs).toHaveBeenCalledWith(sid);
  expect(store().activity?.attemptId).toBe("second-turn");
  expect(api.sendMessage).not.toHaveBeenCalled();
});

it("shows a fork action for completed turns only and switches to the independent conversation", async () => {
  api.getSessionMessages.mockImplementation(async id => id === sid
    ? [reply("passed"), reply("stopped", "cancelled"), reply("error", "failed")]
    : [reply("copied")]);
  api.forkSession.mockResolvedValueOnce({ session_id: "branch" });
  const router = await showChat();
  const fork = screen.getByRole("button", { name: "Fork from here" });
  fireEvent.click(fork);
  await screen.findByText("Answer copied");
  expect(api.forkSession).toHaveBeenCalledWith(sid, "passed");
  expect(router.state.location.search).toBe("?session=branch");
  expect(api.sendMessage).not.toHaveBeenCalled();
});

it("drops a delayed old queue snapshot after switching sessions", async () => {
  let late!: (value: unknown) => void;
  api.pendingInputs.mockImplementation(id => id === sid
    ? new Promise(resolve => { late = resolve; }) : Promise.resolve({ items: [queued("other", "new message")] }));
  const router = await showChat();
  await act(async () => { await router.navigate("/?session=other"); });
  await screen.findByText("new message");
  await act(async () => { late({ items: [queued("first", "old message")] }); });
  expect(screen.queryByText("old message")).toBeNull();
  expect(screen.getByText("new message")).toBeInTheDocument();
});

it("reattaches a running session, stops only its named background tool, and closes without cancelling", async () => {
  work = [running(sid), { ...running("other"), background_tasks: [
    { task_id: "slow", tool: "backtest", status: "running", started_at: 1001 },
  ] }];
  await showChat();
  await waitFor(() => expect(store().activity?.attemptId).toBe("run-current"));
  expect(store().activity?.startedAt).toBe(1_000_000);
  fireEvent.click(screen.getByRole("button", { name: "Background tasks" }));
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).getByText("Study other")).toBeInTheDocument();
  fireEvent.click(within(dialog).getByRole("button", { name: /Stop .*backtest/i }));
  await waitFor(() => expect(api.cancelBackground).toHaveBeenCalledWith("other", "slow"));
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(api.cancelSession).not.toHaveBeenCalled();
});

it.each(["attempt.created", "attempt.started"])("displays background results after %s without manufacturing a user message", async (event) => {
  await showChat();
  await emit(event, { attempt_id: "bg", origin: "background", replayed: event === "attempt.started" });
  await emit("attempt.completed", { attempt_id: "bg", summary: "The backtest finished." });
  expect(screen.getByText("Background result")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Fork from here" })).toBeEnabled();
  expect(store().messages.filter(m => m.type === "user")).toHaveLength(0);
  expect(api.autoTitleSession).not.toHaveBeenCalled();
});

it("restores the persisted answer when completion was missed during disconnection", async () => {
  work = [running(sid)];
  await showChat();
  await waitFor(() => expect(store().activity?.attemptId).toBe("run-current"));
  work = [];
  api.getSessionMessages.mockResolvedValue([reply("run-current")]);
  fireEvent.focus(window);
  await screen.findByText("Answer run-current");
  expect(store().status).toBe("idle");
  expect(store().activity).toBeNull();
});

it("a completed background task can be summarized without resubmitting the request", async () => {
  work = [{
    ...running(sid), running: false, attempt_id: null,
    background_tasks: [{ task_id: "done", status: "ready", started_at: 1000, tool: "get_market_data" }],
  }];
  api.resumeInputs.mockResolvedValueOnce({ attempt_id: "summary", message_id: null });
  await showChat();
  fireEvent.click(screen.getByRole("button", { name: "Background tasks" }));
  await act(async () => { fireEvent.click(await screen.findByRole("button", { name: "Summarize results" })); });
  expect(store().activity?.attemptId).toBe("summary");
  expect(api.resumeInputs).toHaveBeenCalledWith(sid);
  expect(api.sendMessage).not.toHaveBeenCalled();
});

it("keeps a queued follow-up below the first answer even when the server clock lags the browser", async () => {
  await showChat();
  await emit("message.received", { role: "user", message_id: "one", content: "Initial question" });
  await emit("attempt.started", { attempt_id: "first", started_at: 100 });
  await emit("attempt.completed", { attempt_id: "first", started_at: 100, ended_at: 101, summary: "Initial answer" });
  await emit("input.delivered", { input_id: "two", message_id: "two", content: "Queued follow-up", attempt_id: "second" });
  await emit("attempt.started", { attempt_id: "second", started_at: 101 });
  await emit("attempt.completed", { attempt_id: "second", started_at: 101, ended_at: 102, summary: "Next answer" });
  const rows = Array.from(document.querySelectorAll("[data-msg-idx]"), node => node.textContent);
  expect(rows).toEqual(["Initial question", "Done", "Initial answer", "Queued follow-up", "Done", "Next answer"]
    .map(label => expect.stringContaining(label)));
  expect(store().messages[4].meta?.activity?.startedAt).toBe(101_000);
});

it("keeps transcript order after reload when an activity started before a correction or the previous reply", async () => {
  const first = { ...reply("first"), metadata: { status: "completed", started_at: 101 } };
  const second = { ...reply("second"), metadata: { status: "completed", started_at: 102 } };
  api.getSessionMessages.mockResolvedValue([
    user("a", "Question"), user("b", "Correction"), first, user("c", "Next question"), second,
  ]);
  await showChat();
  expect(store().messages.map(msg => msg.meta?.activity?.attemptId || msg.content)).toEqual([
    "Question", "Correction", "first", "Answer first", "Next question", "second", "Answer second",
  ]);
  expect(Array.from(document.querySelectorAll("[data-msg-idx]"), el => el.getAttribute("data-msg-idx")))
    .toEqual(["0", "1", "2", "3", "4", "5", "6"]);
});

it("retains the team card between its completed timeline and its answer across a follow-up", async () => {
  await showChat();
  await emit("message.received", { role: "user", message_id: "first", content: "ask the committee" });
  await emit("attempt.started", { attempt_id: "team", started_at: 100 });
  await emit("swarm.started", { attempt_id: "team", run_id: "team-id", preset: "committee", status: "running" });
  await emit("attempt.completed", { attempt_id: "team", summary: "Committee answer" });
  await emit("input.delivered", { input_id: "next", message_id: "next", content: "Follow-up", attempt_id: "second" });
  await emit("attempt.started", { attempt_id: "second", started_at: 101 });
  await emit("attempt.completed", { attempt_id: "second", summary: "Next answer" });
  expect(store().messages.map(msg => msg.type)).toEqual([
    "user", "thinking", "swarm_status", "answer", "user", "thinking", "answer",
  ]);
  expect(store().messages[2].swarmRunId).toBe("team-id");
});

it("attaches a late report card to its own answer after the queued next turn has started", async () => {
  await showChat();
  let resolve!: (value: unknown) => void;
  api.getRun.mockReturnValueOnce(new Promise(done => { resolve = done; }));
  await emit("attempt.started", { attempt_id: "first", started_at: 100 });
  let fetched!: Promise<void>;
  act(() => {
    fetched = stream.connect.mock.calls.at(-1)![1]["attempt.completed"]({
      attempt_id: "first", summary: "First result", run_dir: "/runs/backtest",
    });
  });
  await emit("input.delivered", { input_id: "q", message_id: "q", content: "Next", attempt_id: "second" });
  await emit("attempt.started", { attempt_id: "second", started_at: 101 });
  await act(async () => {
    resolve({ metrics: { total_return: 0.03, trade_count: 12 }, equity_curve: [] });
    await fetched;
  });
  expect(store().messages.map(m => m.type)).toEqual(["thinking", "answer", "run_complete", "user"]);
  expect(store().activity?.attemptId).toBe("second");
});
