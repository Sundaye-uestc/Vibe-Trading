import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Clock3, Loader2, Play, X } from "lucide-react";
import { toast } from "sonner";
import { api, type PendingInput } from "@/lib/api";
import type { AgentMessageMeta } from "@/stores/agent";

interface Props {
  sid: string;
  inputs: PendingInput[];
  streaming: boolean;
  display: (text: string) => { content: string; meta?: AgentMessageMeta };
  onRemove: (sid: string, inputId: string) => void;
  onResume: (sid: string) => Promise<void>;
  refresh: () => void;
}

/** Pending corrections remain outside the transcript until delivery. */
export function QueuedInputs({ sid, inputs, streaming, display, onRemove, onResume, refresh }: Props) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState("");
  async function discard(id: string) {
    setBusy(id);
    try {
      await api.discardInput(sid, id);
      onRemove(sid, id);
    } catch {
      toast.error(t("agent.duplex.discardFailed"));
      refresh();
    } finally {
      setBusy("");
    }
  }

  if (!inputs.length) return null;
  return (
    <section className="mb-2 overflow-hidden rounded-xl border border-border/50 bg-card/60 px-3 text-xs">
      <div className="flex min-h-9 items-center gap-2 text-muted-foreground" aria-live="polite">
        <Clock3 className="size-3.5 shrink-0 text-primary" aria-hidden />
        <span>{t("agent.duplex.queue")} · {inputs.length}</span>
        {!streaming && (
          <button
            type="button"
            className="ms-auto inline-flex min-h-10 items-center gap-1 text-primary hover:underline disabled:opacity-50"
            onClick={() => {
              setBusy("resume");
              void onResume(sid).finally(() => setBusy(""));
            }}
            disabled={!!busy || inputs[0].status === "delivering"}
          >
            <Play className="size-3" aria-hidden />
            {t("agent.duplex.resume")}
          </button>
        )}
      </div>
      <ol className="max-h-[min(19dvh,9rem)] overflow-y-auto overscroll-contain" aria-label={t("agent.duplex.queue")}>
        {inputs.map((item, index) => {
          const prompt = display(item.content);
          const delivering = item.status === "delivering";
          const label = t("agent.duplex.discard", { position: index + 1 });
          return (
            <li key={item.input_id} className="flex min-h-10 items-center gap-2 border-t border-border/40" data-queued-input={item.input_id}>
              <span className="shrink-0 tabular-nums text-muted-foreground">{index + 1}</span>
              <span className="line-clamp-2 min-w-0 flex-1 break-words" dir="auto" title={prompt.content}>
                {prompt.content || prompt.meta?.attachments?.map(a => a.filename).join(", ")}
              </span>
              {delivering ? (
                <span className="flex items-center gap-1 text-muted-foreground">
                  <Loader2 className="size-3 motion-safe:animate-spin" aria-hidden />
                  {t("agent.duplex.delivering")}
                </span>
              ) : (
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() => void discard(item.input_id)}
                  className="-me-2 grid size-10 place-items-center text-muted-foreground hover:text-foreground disabled:opacity-50"
                  aria-label={label}
                  title={label}
                >
                  <X size={15} />
                </button>
              )}
            </li>
          );
        })}
      </ol>
    </section>
  );
}
