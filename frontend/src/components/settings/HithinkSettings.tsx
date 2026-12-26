import { useState, type FormEvent } from "react";
import { CheckCircle2, ExternalLink, KeyRound, Loader2, Save, TestTube2, TriangleAlert } from "lucide-react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { api, type HithinkConnectionResult } from "@/lib/api";
import { fieldClass, labelClass } from "./SettingsResource";

export function HithinkSettings({ initiallyConfigured }: { initiallyConfigured: boolean }) {
  const { t } = useTranslation();
  const [configured, setConfigured] = useState(initiallyConfigured);
  const [key, setKey] = useState("");
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState<"save" | "test" | null>(null);
  const [test, setTest] = useState<HithinkConnectionResult | null>(null);
  const draft = key.trim();
  const testMessage = () => {
    if (!test) return null;
    if (test.ok) return t("settings.hithink.verified");
    switch (test.error_code) {
      case "missing_key": return t("settings.hithink.missing_key");
      case "invalid_key": return t("settings.hithink.invalid_key");
      case "rate_limited": return t("settings.hithink.rate_limited");
      case "forbidden": return t("settings.hithink.forbidden");
      default: return t("settings.hithink.unavailable");
    }
  };

  const check = async () => {
    setBusy("test");
    setTest(null);
    try {
      setTest(await api.testHithinkConnection(draft || undefined));
    } catch {
      setTest({ ok: false, error_code: "unavailable" });
    } finally {
      setBusy(null);
    }
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || (!draft && !clear)) return;
    setBusy("save");
    try {
      const desktop = window.vibeDesktop;
      if (desktop?.isDesktop) {
        await desktop.setCredential("HITHINK_FINANCE_API_KEY", clear ? null : draft);
        setConfigured(!clear);
      } else {
        const updated = await api.updateDataSourceSettings(
          clear ? { clear_hithink_api_key: true } : { hithink_api_key: draft },
        );
        if (updated.hithink_api_key_configured !== !clear) {
          toast.error(t("settings.saveFailed"));
          return;
        }
        setConfigured(updated.hithink_api_key_configured);
      }
      setKey("");
      setClear(false);
      toast.success(t("settings.dataSourceSettingsSaved"));
      if (desktop?.isDesktop) {
        toast.info(t("settings.desktopCredentialRestarting"));
        await desktop.restartBackend();
      }
    } catch {
      // Never reflect provider or storage exception text in a credential form.
      toast.error(t("settings.saveFailed"));
    } finally {
      setBusy(null);
    }
  };

  return (
    <form onSubmit={save} aria-labelledby="hithink-title" className="space-y-4 rounded-lg border bg-card p-5 shadow-sm">
      <div>
        <div className="mb-1 flex flex-wrap items-center gap-x-3 gap-y-2">
          <h2 id="hithink-title" className="text-base font-semibold">{t("settings.hithink.title")}</h2>
          <span className={`rounded-full px-2 py-0.5 text-xs ${configured ? "bg-success/10 text-success" : "bg-muted text-muted-foreground"}`}>
            {configured ? t("settings.configured") : t("settings.hithink.notConfigured")}
          </span>
          <a href="https://fuyao.aicubes.cn/admin/" target="_blank" rel="noopener noreferrer"
            className="ms-auto inline-flex items-center gap-1 text-sm text-primary hover:underline">
            {t("settings.hithink.getKey")}<ExternalLink size={14} aria-hidden="true" />
          </a>
        </div>
        <p className="text-sm text-muted-foreground">{t("settings.hithink.description")}</p>
      </div>

      <fieldset disabled={busy !== null} className="grid min-w-0 gap-x-3 gap-y-2 lg:grid-cols-[minmax(0,1fr)_auto]">
        <label className="grid min-w-0 gap-2">
          <span className={labelClass}>{t("settings.hithink.keyLabel")}</span>
          <span className="relative">
            <KeyRound className="pointer-events-none absolute start-3 top-2.5 h-4 w-4 text-muted-foreground" />
            <input
              type="password" dir="ltr" autoComplete="new-password" spellCheck={false}
              className={`${fieldClass} ps-9`} disabled={clear} value={key}
              placeholder={configured ? t("settings.keepCurrentKey") : "HITHINK_FINANCE_API_KEY"}
              onChange={(event) => { setKey(event.target.value); setTest(null); }}
            />
          </span>
        </label>
        <div className="flex flex-wrap items-center gap-2 self-end">
          <button type="button" onClick={check} disabled={clear || (!draft && !configured)}
            className="inline-flex min-h-10 items-center justify-center gap-2 rounded-md border px-3 py-2 text-sm transition hover:bg-muted disabled:cursor-not-allowed disabled:opacity-50">
            {busy === "test" ? <Loader2 size={16} className="animate-spin" /> : <TestTube2 size={16} />}
            {t("settings.hithink.test")}
          </button>
          <button type="submit" disabled={!clear && !draft}
            className="inline-flex min-h-10 items-center justify-center gap-2 rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50">
            {busy === "save" ? <Loader2 size={16} className="animate-spin" /> : <Save size={16} />}
            {busy === "save" ? t("settings.saving") : t("settings.save")}
          </button>
        </div>
        {configured && (
          <label className="inline-flex w-fit cursor-pointer items-center gap-2 text-xs text-muted-foreground">
            <input type="checkbox" className="h-3.5 w-3.5 accent-primary" checked={clear}
              onChange={(event) => { setClear(event.target.checked); setKey(""); setTest(null); }} />
            {t("settings.clearApiKey")}
          </label>
        )}
      </fieldset>
      {test && (
        <p role="status" className={`flex items-center gap-2 text-sm ${test.ok ? "text-success" : "text-destructive"}`}>
          {test.ok ? <CheckCircle2 size={16} /> : <TriangleAlert size={16} />}
          {testMessage()}
        </p>
      )}
    </form>
  );
}
