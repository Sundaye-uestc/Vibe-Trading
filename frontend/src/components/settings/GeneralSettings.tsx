import { useState, type FormEvent } from "react";
import { Bell, KeyRound, Save } from "lucide-react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { getApiAuthKey, setApiAuthKey } from "@/lib/apiAuth";
import { analysisNotificationsEnabled, setAnalysisNotificationsEnabled, supportsAnalysisNotifications } from "@/lib/analysisNotifications";
import { fieldClass, labelClass } from "./SettingsResource";

export function GeneralSettings() {
  const { t } = useTranslation();
  const isDesktop = window.vibeDesktop?.isDesktop === true;
  const [notifyOnCompletion, setNotifyOnCompletion] = useState(analysisNotificationsEnabled);
  const [localApiKey, setLocalApiKeyState] = useState(() => getApiAuthKey());

  const submitLocalApiKey = (event: FormEvent) => {
    event.preventDefault();
    setApiAuthKey(localApiKey);
    toast.success(t("settings.localApiKeySaved"));
    window.location.reload();
  };

  return (
    <>
      {supportsAnalysisNotifications() && (
        <label className="flex cursor-pointer items-center justify-between gap-4 rounded-lg border bg-card p-5 text-sm font-medium">
          <span className="flex items-center gap-2"><Bell size={16} className="shrink-0 text-primary" />{t("settings.analysisNotifications")}</span>
          <input
            type="checkbox"
            checked={notifyOnCompletion}
            onChange={(event) => {
              setAnalysisNotificationsEnabled(event.target.checked);
              setNotifyOnCompletion(event.target.checked);
            }}
            className="h-4 w-4 accent-primary"
          />
        </label>
      )}
      {!isDesktop && (
        <form onSubmit={submitLocalApiKey} className="rounded-lg border bg-card p-5 shadow-sm">
          <div className="mb-4 space-y-1">
            <div className="flex items-center gap-2">
              <KeyRound className="h-4 w-4 text-primary" />
              <h2 className="text-base font-semibold">{t("settings.localApiAccess")}</h2>
            </div>
            <p className="text-sm text-muted-foreground">{t("settings.localApiAccessDesc")}</p>
          </div>
          <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_auto]">
            <label className="grid gap-2">
              <span className={labelClass}>{t("settings.serverApiKey")}</span>
              <input
                type="password"
                value={localApiKey}
                onChange={(event) => setLocalApiKeyState(event.target.value)}
                className={fieldClass}
                placeholder={t("settings.storedInBrowser")}
                autoComplete="current-password"
              />
            </label>
            <button
              type="submit"
              className="inline-flex items-center justify-center gap-2 self-end rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90"
            >
              <Save className="h-4 w-4" />
              {t("settings.save")}
            </button>
          </div>
          <p className="mt-2 text-xs text-muted-foreground">{t("settings.storedInBrowser")}</p>
        </form>
      )}
    </>
  );
}
