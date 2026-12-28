import { useState } from "react";
import { useTranslation } from "react-i18next";
import { ArrowUpRight, Layers, Loader2, RotateCw, Square } from "lucide-react";
import { toast } from "sonner";
import { api, type SessionActivity } from "@/lib/api";
import { localizeToolName } from "@/lib/tools";
import { DialogSurface } from "@/components/common/DialogSurface";

interface Props {
  activities: SessionActivity[];
  current: string | null;
  unavailable: boolean;
  refresh: () => void;
  onSelect: (sid: string) => void;
  onResume: (sid: string) => Promise<void>;
  onStop: () => Promise<void>;
}

/** One entry per conversation, with detached tools listed under their owner. */
export function BackgroundTasks({ activities, current, unavailable, refresh, onSelect, onResume, onStop }: Props) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const running = activities.some(item => item.running || item.background_tasks.some(task => task.status === "running"));

  async function stop(item: SessionActivity, taskId?: string) {
    setBusy(true);
    try {
      if (taskId) await api.cancelBackground(item.session_id, taskId);
      else if (item.session_id === current) await onStop();
      else if (item.attempt_id) await api.cancelSession(item.session_id, item.attempt_id);
    } catch {
      toast.error(t("agent.cancelFailed"));
    } finally {
      refresh();
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        onClick={() => { setOpen(true); refresh(); }}
        aria-label={t("agent.duplex.tasks")}
        title={t("agent.duplex.tasks")}
        className="ms-auto flex min-h-11 shrink-0 items-center gap-1.5 rounded-full px-2.5 text-xs text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground"
      >
        {running ? <Loader2 className="size-4 text-primary motion-safe:animate-spin" /> : <Layers size={15} />}
        <span className="hidden sm:inline">{t("agent.duplex.tasks")}</span>
        {!!activities.length && <span className="font-medium tabular-nums text-primary">{activities.length}</span>}
      </button>
      <DialogSurface open={open} title={t("agent.duplex.tasks")} closeLabel={t("agent.duplex.close")} onClose={() => setOpen(false)}>
        <div className="flex items-center gap-2 text-xs leading-relaxed text-muted-foreground">
          <p className="flex-1">{t(unavailable ? "agent.duplex.unavailable" : "agent.duplex.backgroundHint")}</p>
          <button type="button" onClick={refresh} className="studio-icon-button" aria-label={t("agent.duplex.refresh")}>
            <RotateCw size={15} />
          </button>
        </div>
        {!activities.length && !unavailable && <p className="mt-6 text-center text-sm">{t("agent.duplex.empty")}</p>}
        <ul className="mt-3 divide-y divide-border/60">
          {activities.map(item => {
            const sid = item.session_id;
            const canReport = !item.running && !item.pending_count && item.background_tasks.some(task => task.status !== "running" && task.status !== "cancelling");
            return (
              <li key={sid} className="py-2">
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    className="flex min-h-11 min-w-0 flex-1 items-center gap-1 text-sm hover:text-primary"
                    onClick={() => { setOpen(false); onSelect(sid); }}
                  >
                    <span className="truncate">{item.title || t("layout.newChat")}</span>
                    <ArrowUpRight className="size-3.5 shrink-0 text-muted-foreground" />
                  </button>
                  {item.running && (
                    <button type="button" disabled={busy} onClick={() => void stop(item)} className="flex min-h-11 items-center gap-1 text-xs text-muted-foreground hover:text-destructive disabled:opacity-50">
                      <Square size={12} /> {t("agent.stopGeneration")}
                    </button>
                  )}
                </div>
                <div className="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
                  {item.running && <span className="text-primary">{t("agent.duplex.running")}</span>}
                  {item.pending_count > 0 && <span>{t("agent.duplex.queue")} · {item.pending_count}</span>}
                </div>
                {item.background_tasks.map(task => (
                  <div key={task.task_id} className="flex min-h-10 items-center gap-2 text-xs text-muted-foreground">
                    <span className="min-w-0 flex-1 truncate">{localizeToolName(task.tool)}</span>
                    <span>{task.status === "cancelling" ? t("agent.cancelRequestSent") : t(`agent.duplex.${task.status}`)}</span>
                    {task.status === "running" && (
                      <button
                        type="button"
                        disabled={busy}
                        className="studio-icon-button hover:text-destructive disabled:opacity-50"
                        aria-label={t("agent.duplex.stopTool", { name: localizeToolName(task.tool) })}
                        onClick={() => void stop(item, task.task_id)}
                      >
                        <Square size={13} />
                      </button>
                    )}
                  </div>
                ))}
                {canReport && (
                  <button type="button" className="min-h-10 text-xs text-primary hover:underline" onClick={() => {
                    setOpen(false);
                    if (sid !== current) onSelect(sid);
                    void onResume(sid);
                  }}>
                    {t("agent.duplex.report")}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      </DialogSurface>
    </>
  );
}
