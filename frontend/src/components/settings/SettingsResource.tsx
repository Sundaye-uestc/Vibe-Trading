import { useEffect, useState } from "react";
import { Loader2, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";
import i18n from "@/i18n";

export const fieldClass =
  "min-w-0 w-full rounded-md border bg-background px-3 py-2 text-sm outline-none transition focus:border-primary focus:ring-2 focus:ring-primary/20 disabled:cursor-not-allowed disabled:opacity-60";
export const labelClass = "text-sm font-medium";
export const hintClass = "text-xs text-muted-foreground";

export function useSettingsResource<T>(load: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    load().then(value => {
      if (current) setData(value);
    }).catch((reason: unknown) => {
      if (current) setError(reason instanceof Error ? reason.message : i18n.t("settings.unknownError"));
    }).finally(() => {
      if (current) setLoading(false);
    });
    return () => { current = false; };
  }, [load, revision]);

  return { data, setData, error, loading, reload: () => setRevision(value => value + 1) };
}

export function SettingsLoadState({ error, retry }: { error: string | null; retry: () => void }) {
  const { t } = useTranslation();
  return (
    <div className="flex min-h-28 flex-wrap items-center justify-center gap-3 rounded-lg border bg-card p-5 text-sm" role="status">
      {error ? (
        <>
          <span>{t("settings.unavailable")} · {error}</span>
          <button type="button" className="inline-flex items-center gap-2 rounded-md border px-3 py-2" onClick={retry}>
            <RefreshCw size={14} aria-hidden="true" />{t("runtime.retry")}
          </button>
        </>
      ) : (
        <><Loader2 className="h-4 w-4 animate-spin text-primary" />{t("settings.loading")}</>
      )}
    </div>
  );
}
