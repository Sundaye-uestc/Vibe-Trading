import { useCallback, useEffect, useRef, useState } from "react";
import { api, type PendingInput, type QueuedTurn } from "@/lib/api";
import { useAgentStore } from "@/stores/agent";

/** The server owns both lists. SSE keeps the visible session live, polling
 * reconciles missed events and sessions whose stream isn't open in this tab. */
export function useSessionWork(sessionId: string | null) {
  const [queue, setQueue] = useState<{ sid: string; items: PendingInput[] }>();
  const activities = useAgentStore(s => s.sessionActivities);
  const [unavailable, setUnavailable] = useState(false);
  const queueRevision = useRef(0);
  const activityRevision = useRef(0);
  const settled = useRef(new Set<string>());

  const refreshQueue = useCallback(async (sid: string) => {
    if (useAgentStore.getState().sessionId !== sid) return;
    const revision = ++queueRevision.current;
    try {
      const { items } = await api.pendingInputs(sid);
      if (revision !== queueRevision.current || useAgentStore.getState().sessionId !== sid) return;
      setQueue({ sid, items: items.filter(item => !settled.current.has(item.input_id)) });
    } catch {
      // A transient read error must not erase controls for known pending items.
    }
  }, []);

  const refreshActivity = useCallback(async () => {
    const revision = ++activityRevision.current;
    try {
      const { items } = await api.listSessionActivity();
      if (revision !== activityRevision.current) return;
      setUnavailable(false);
      const state = useAgentStore.getState();
      useAgentStore.setState({ sessionActivities: items });
      if (state.streamingSessionId && state.streamingSessionId !== state.sessionId
          && !items.some(item => item.session_id === state.streamingSessionId && item.running)) {
        state.clearStreamingSession(state.streamingSessionId);
      }
    } catch {
      if (revision === activityRevision.current) setUnavailable(true);
    }
  }, []);

  const refresh = useCallback(() => {
    const sid = useAgentStore.getState().sessionId;
    if (sid) void refreshQueue(sid);
    void refreshActivity();
  }, [refreshActivity, refreshQueue]);

  useEffect(() => {
    settled.current.clear();
    setQueue(undefined);
    if (sessionId) void refreshQueue(sessionId);
    void refreshActivity();
    const timer = window.setInterval(() => {
      if (!document.hidden) refresh();
    }, 15_000);
    window.addEventListener("focus", refresh);
    return () => {
      queueRevision.current += 1;
      activityRevision.current += 1;
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
    };
  }, [sessionId, refresh, refreshActivity, refreshQueue]);

  const removeInput = useCallback((sid: string, inputId: string) => {
    if (sid !== useAgentStore.getState().sessionId || !inputId) return;
    // The delivery notification can beat the HTTP 202 acknowledgement.
    settled.current.add(inputId);
    queueRevision.current += 1;
    setQueue(prev => prev?.sid === sid
      ? { sid, items: prev.items.filter(row => row.input_id !== inputId) } : prev);
    refresh();
  }, [refresh]);

  const queueInput = useCallback((sid: string, receipt: QueuedTurn, content: string) => {
    if (sid !== useAgentStore.getState().sessionId || settled.current.has(receipt.input_id)) return;
    setQueue(prev => {
      const items = prev?.sid === sid ? [...prev.items] : [];
      if (items.some(row => row.input_id === receipt.input_id)) return prev;
      items.splice(receipt.position - 1, 0, {
        input_id: receipt.input_id,
        content,
        queued_at: Date.now() / 1000,
        queued_during: receipt.attempt_id,
        status: "queued",
      });
      return { sid, items };
    });
    refresh();
  }, [refresh]);

  return {
    activities, unavailable, refresh, refreshActivity, queueInput, removeInput,
    inputs: queue?.sid === sessionId ? queue.items : [],
  };
}
