import { useRef, type KeyboardEvent } from "react";
import { Bell, Cpu, Database, MessagesSquare, SlidersHorizontal } from "lucide-react";
import { useTranslation } from "react-i18next";
import "@/styles/settings-tabs.css";

const tabs = [
  { id: "models", icon: Cpu },
  { id: "data", icon: Database },
  { id: "channels", icon: MessagesSquare },
  { id: "notifications", icon: Bell },
  { id: "general", icon: SlidersHorizontal },
] as const;

export type SettingsTab = (typeof tabs)[number]["id"];

interface SettingsTabBarProps {
  active: SettingsTab;
  onChange: (tab: SettingsTab) => void;
  showGeneral: boolean;
}

export function SettingsTabBar({ active, onChange, showGeneral }: SettingsTabBarProps) {
  const { t } = useTranslation();
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  const visibleTabs = tabs.filter(tab => showGeneral || tab.id !== "general");

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, current: number) {
    const last = visibleTabs.length - 1;
    let next: number;
    switch (event.key) {
      case "Home":
        next = 0;
        break;
      case "End":
        next = last;
        break;
      case "ArrowLeft":
      case "ArrowRight": {
        const rtl = event.currentTarget.closest("[dir]")?.getAttribute("dir") === "rtl";
        const forward = (event.key === "ArrowRight") !== rtl;
        next = (current + (forward ? 1 : -1) + visibleTabs.length) % visibleTabs.length;
        break;
      }
      default:
        return;
    }
    event.preventDefault();
    buttons.current[next]?.focus();
    onChange(visibleTabs[next].id);
  }

  return (
    <div className="settings-tabbar-wrap">
      <div role="tablist" aria-label={t("settings.title")} className="settings-tabbar">
        {visibleTabs.map(({ id, icon: Icon }, index) => (
          <button
            key={id}
            type="button"
            role="tab"
            id={`settings-tab-${id}`}
            aria-controls={`settings-panel-${id}`}
            aria-selected={active === id}
            tabIndex={active === id ? 0 : -1}
            ref={(element) => { buttons.current[index] = element; }}
            onClick={() => onChange(id)}
            onKeyDown={event => handleKeyDown(event, index)}
          >
            <Icon size={16} strokeWidth={1.7} aria-hidden="true" />
            <span>{t(`settings.tabs.${id}`)}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
