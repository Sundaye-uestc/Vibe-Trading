import { HistoryStorageSettings } from "@/components/settings/HistoryStorageSettings";
import { NotificationSettings } from "@/components/settings/NotificationPanel";
import { useLocation, useNavigate } from "react-router";
import { useEffect, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { SettingsTabBar, type SettingsTab } from "@/components/settings/SettingsTabBar";
import { ModelSettingsPanel } from "@/components/settings/ModelSettingsPanel";
import { MarketDataSettings } from "@/components/settings/MarketDataSettings";
import { SourcePrioritySettings } from "@/components/settings/SourcePrioritySettings";
import { QVerisSettings } from "@/components/settings/QVerisSettings"; // QVERIS-INTEGRATION
import { ChannelRuntimeSettings } from "@/components/settings/ChannelRuntimeSettings";
import { ChannelConfigPanel } from "@/components/settings/ChannelConfigPanel";
import { GeneralSettings } from "@/components/settings/GeneralSettings";
import { supportsAnalysisNotifications } from "@/lib/analysisNotifications";

/** Keep task links addressable without discarding unsaved edits between tabs. */
export function SettingsRoute() {
  const { hash } = useLocation();
  const navigate = useNavigate();
  const tab = hash === "#notifications" ? "notifications" : hash === "#channels" ? "channels"
    : hash === "#data" || hash === "#gildata-settings" ? "data"
    : hash === "#general" ? "general" : "models";
  return <Settings tab={tab} onSelect={next => {
    void navigate({ hash: next === "models" ? "" : "#" + next }, { replace: true, preventScrollReset: true });
  }} />;
}

export function Settings({ tab = "models", onSelect }: {
  tab?: SettingsTab; onSelect?: (tab: SettingsTab) => void;
} = {}) {
  const { t } = useTranslation();
  const [active, setActive] = useState<SettingsTab>(tab);
  const [visited, setVisited] = useState<SettingsTab[]>([tab]);
  const showGeneral = !window.vibeDesktop?.isDesktop || supportsAnalysisNotifications();

  useEffect(() => {
    const next = tab === "general" && !showGeneral ? "models" : tab;
    setActive(next);
    setVisited(current => current.includes(next) ? current : [...current, next]);
  }, [tab, showGeneral]);

  const selectTab = (tab: SettingsTab) => {
    onSelect?.(tab);
    setActive(tab);
    setVisited(current => current.includes(tab) ? current : [...current, tab]);
  };

  // Mount each panel on its first visit. Keeping the DOM preserves unsaved
  // credentials, open editors and the scroll position as the user switches.
  const panel = (tab: SettingsTab, children: ReactNode) => (
    <section
      role="tabpanel"
      id={`settings-panel-${tab}`}
      aria-labelledby={`settings-tab-${tab}`}
      hidden={active !== tab}
      tabIndex={0}
      className="min-h-0 flex-1 overflow-y-auto overscroll-contain focus-visible:outline-offset-[-2px]"
    >
      {visited.includes(tab) && (
        <div className="mx-auto w-full max-w-5xl space-y-5 px-4 pb-10 pt-5 sm:px-7 lg:px-10 lg:pt-7">
          {children}
        </div>
      )}
    </section>
  );

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="shrink-0 border-b border-border/60 px-4 pb-4 pt-4 sm:px-7 sm:pb-5 sm:pt-6">
        <h1 className="mb-3 text-center text-2xl font-medium tracking-tight max-md:sr-only">{t("settings.title")}</h1>
        <SettingsTabBar active={active} onChange={selectTab} showGeneral={showGeneral} />
      </header>
      {panel("models", <ModelSettingsPanel />)}
      {panel("data", <><MarketDataSettings /><SourcePrioritySettings /><HistoryStorageSettings /><QVerisSettings /></>)}
      {panel("channels", <><ChannelRuntimeSettings /><ChannelConfigPanel /></>)}
      {panel("notifications", <NotificationSettings />)}
      {showGeneral && panel("general", <GeneralSettings />)}
    </div>
  );
}
