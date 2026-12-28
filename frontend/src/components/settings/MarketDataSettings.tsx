import { useState, type FormEvent } from "react";
import { Database, ExternalLink, KeyRound, Loader2, Package, Save } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { toast } from "sonner";
import { api, gildataFeatures, type GildataFeature } from "@/lib/api";
import { HithinkSettings } from "./HithinkSettings";
import { fieldClass, hintClass, labelClass, SettingsLoadState, useSettingsResource } from "./SettingsResource";

export function MarketDataSettings() {
  const { t } = useTranslation();
  const isDesktop = window.vibeDesktop?.isDesktop === true;
  const { data: dataSettings, setData: setDataSettings, error, reload } = useSettingsResource(api.getDataSourceSettings);
  const [tushareToken, setTushareToken] = useState("");
  const [clearTushareToken, setClearTushareToken] = useState(false);
  const [gildataToken, setGildataToken] = useState("");
  const [clearGildataToken, setClearGildataToken] = useState(false);
  const [selection, setFeatures] = useState<GildataFeature[] | undefined>();
  const features = selection ?? dataSettings?.gildata_features ?? [];
  const gildataStatus = dataSettings?.gildata_token_configured
    ? t("settings.configured") : t("settings.keepCurrentToken");
  const [dataSaving, setDataSaving] = useState(false);

  const submitDataSources = async (event: FormEvent) => {
    event.preventDefault();
    setDataSaving(true);
    try {
      const desktop = window.vibeDesktop;
      const updated = await api.updateDataSourceSettings({
        ...(selection ? { gildata_features: features } : {}),
        ...(!isDesktop && gildataToken.trim() ? { gildata_token: gildataToken.trim() } : {}),
        ...(!isDesktop && clearGildataToken ? { clear_gildata_token: true } : {}),
        tushare_token: isDesktop ? undefined : tushareToken.trim() || undefined,
        clear_tushare_token: isDesktop ? false : clearTushareToken,
      });
      if (desktop && (tushareToken.trim() || clearTushareToken)) {
        await desktop.setCredential(
          "TUSHARE_TOKEN",
          clearTushareToken ? null : tushareToken.trim(),
        );
      }
      if (desktop && (gildataToken.trim() || clearGildataToken)) {
        await desktop.setCredential("GILDATA_TOKEN", clearGildataToken ? null : gildataToken.trim());
      }
      setDataSettings(updated);
      setGildataToken("");
      setClearGildataToken(false);
      setFeatures(undefined);
      setTushareToken("");
      setClearTushareToken(false);
      toast.success(t("settings.dataSourceSettingsSaved"));
      if (desktop && (tushareToken.trim() || clearTushareToken || gildataToken.trim() || clearGildataToken)) {
        toast.info(t("settings.desktopCredentialRestarting"));
        await desktop.restartBackend();
      }
    } catch (error) {
      toast.error(t("settings.saveDataSourceSettingsFailed", {
        message: error instanceof Error
          ? error.message
          : t("settings.unknownError", { defaultValue: "Unknown error" }),
      }));
    } finally {
      setDataSaving(false);
    }
  };

  if (!dataSettings) return <SettingsLoadState error={error} retry={reload} />;

  const tushareStatus = dataSettings.tushare_token_configured
    ? t("settings.configured")
    : t("settings.keepCurrentToken");
  // Optional: a fixture or an older backend may omit the field entirely.
  const skillDataSources = dataSettings.skill_data_sources ?? [];
  const dataSourceForm = (
    <form onSubmit={submitDataSources} className="rounded-lg border bg-card p-5 shadow-sm">
      <div className="mb-5 space-y-1">
        <div className="flex items-center gap-2">
          <Database className="h-4 w-4 text-primary" />
          <h2 className="text-base font-semibold">{t("settings.dataSourceSettings")}</h2>
        </div>
        <p className="text-sm text-muted-foreground">{t("settings.dataSourceSettingsDesc")}</p>
      </div>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,1.1fr)_minmax(280px,0.9fr)]">
        <div className="grid gap-4">
          <label className="grid gap-2">
            <span className={labelClass}>{t("settings.tushareToken")}</span>
            <div className="relative">
              <KeyRound className="pointer-events-none absolute start-3 top-2.5 h-4 w-4 text-muted-foreground" />
              <input
                type="password"
                value={tushareToken}
                onChange={(event) => setTushareToken(event.target.value)}
                className={`${fieldClass} ps-9`}
                placeholder={tushareStatus}
                autoComplete="current-password"
                disabled={clearTushareToken}
              />
            </div>
            <div className="flex min-w-0 flex-wrap items-start justify-between gap-x-3 gap-y-2">
              <span className={hintClass}>
                {t("settings.tushareTokenDesc", {
                  defaultValue: "Used for China A-share, futures, fund, and macro data. If unset, the project falls back to AKShare where available.",
                })}
              </span>
              <label className="flex min-w-0 max-w-full items-center gap-2 text-xs text-muted-foreground [overflow-wrap:anywhere]">
                <input
                  type="checkbox"
                  checked={clearTushareToken}
                  onChange={(event) => {
                    setClearTushareToken(event.target.checked);
                    if (event.target.checked) setTushareToken("");
                  }}
                  className="h-3.5 w-3.5 accent-primary"
                />
                {t("settings.clearTushareToken")}
              </label>
            </div>
          </label>

            <label className="grid gap-2">
              <span className={labelClass}>{t("settings.gildataToken")}</span>
              <div className="relative">
                <KeyRound className="pointer-events-none absolute start-3 top-2.5 h-4 w-4 text-muted-foreground" />
                <input
                  type="password"
                  value={gildataToken}
                  onChange={(event) => setGildataToken(event.target.value)}
                  className={`${fieldClass} ps-9`}
                  placeholder={gildataStatus}
                  autoComplete="current-password"
                  disabled={clearGildataToken}
                />
              </div>
              <div className="flex items-start justify-between gap-3">
                <span className={hintClass}>
                  {t("settings.gildataTokenDesc", {
                    defaultValue: "Optional Gildata data credentials.",
                  })}
                </span>
                <label className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={clearGildataToken}
                    onChange={(event) => {
                      setClearGildataToken(event.target.checked);
                      if (event.target.checked) setGildataToken("");
                    }}
                    className="h-3.5 w-3.5 accent-primary"
                  />
                  {t("settings.clearGildataToken")}
                </label>
              </div>
            </label>

            <fieldset id="gildata-settings" disabled={dataSaving} className="grid gap-2 rounded-md border p-3">
              <legend className="px-1 text-sm font-medium">{t("gildata.features")}</legend>
              <p className="text-sm text-muted-foreground">{t("gildata.optInHelp")}</p>
              {gildataFeatures.map(feature => <label key={feature} className="flex items-center gap-2 text-sm">
                <input type="checkbox" checked={features.includes(feature)}
                  onChange={event => setFeatures(event.target.checked
                    ? [...features, feature] : features.filter(item => item !== feature))} />
                {t(`gildata.${feature}`)}
              </label>)}
            </fieldset>

          <div className="rounded-md border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
            <span className="font-medium text-foreground">{t("settings.saved")}: </span>
            <span className="break-all font-mono">{dataSettings.env_path}</span>
          </div>

          <button
            type="submit"
            disabled={dataSaving}
            className="inline-flex items-center justify-center gap-2 rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-70"
          >
            {dataSaving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
            {dataSaving ? t("settings.saving") : t("settings.saveDataSourceSettings")}
          </button>
        </div>

        <div className="rounded-md border bg-muted/20 p-4">
          <div className="mb-3 flex items-center justify-between gap-3">
            <span className="text-sm font-medium">{t("settings.baostock")}</span>
            <span className={`rounded-full px-2 py-0.5 text-xs ${dataSettings.baostock_supported ? "bg-success/10 text-success" : "bg-warning/10 text-warning"}`}>
              {dataSettings.baostock_supported ? t("settings.loaderAvailable") : t("settings.noProjectLoader")}
            </span>
          </div>
          <div className="space-y-2 text-sm text-muted-foreground">
            <p>{dataSettings.baostock_message}</p>
            <p>
              {dataSettings.baostock_installed
                ? t("settings.pythonPackageInstalled")
                : t("settings.pythonPackageNotInstalled")}
            </p>
          </div>
        </div>
      </div>

      {/* Skill Data Sources */}
      {skillDataSources.length > 0 && (
        <div className="mt-6 space-y-4">
          <div className="flex items-center gap-2">
            <Package className="h-4 w-4 text-primary" />
            <h3 className="text-sm font-semibold">{t("settings.skillDataSourcesTitle")}</h3>
          </div>
          <p className="text-xs text-muted-foreground">{t("settings.skillDataSourcesDesc")}</p>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {skillDataSources.map((skill) => (
              <Link
                key={skill.name}
                to={`/skills/${encodeURIComponent(skill.name)}`}
                className="group rounded-md border bg-muted/20 p-4 transition hover:border-primary/40 hover:bg-muted/40"
              >
                <div className="flex items-start justify-between gap-2">
                  <span className="text-sm font-semibold group-hover:text-primary transition-colors">
                    {skill.name}
                  </span>
                  <ExternalLink className="h-3.5 w-3.5 shrink-0 text-muted-foreground opacity-0 group-hover:opacity-100 transition-opacity" />
                </div>
                <p className="mt-1.5 text-xs text-muted-foreground line-clamp-2">
                  {skill.description}
                </p>
                <div className="mt-3 flex items-center gap-2">
                  <span className="inline-block rounded-full bg-emerald-500/10 px-2 py-0.5 text-[10px] font-medium text-emerald-600 dark:text-emerald-400">
                    data-source
                  </span>
                  {skill.version && (
                    <span className="text-[10px] text-muted-foreground">
                      {t("settings.skillDataSourceVersion")} {skill.version}
                    </span>
                  )}
                </div>
              </Link>
            ))}
          </div>
        </div>
      )}
    </form>
  );

  return (
    <>
      <HithinkSettings initiallyConfigured={dataSettings.hithink_api_key_configured === true} />
      {dataSourceForm}
    </>
  );
}
