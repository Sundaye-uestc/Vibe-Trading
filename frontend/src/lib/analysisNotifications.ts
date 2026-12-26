import { safeGet, safeSet } from "@/lib/storage";

const preferenceKey = "vibe-analysis-completion-notifications";
let unsavedPreference: boolean | undefined;

export function supportsAnalysisNotifications(): boolean {
  if (typeof window === "undefined") return false;
  const { location, navigator } = window;
  const host = location.hostname.toLowerCase().replace(/\.$/, "");
  const loopback = host === "localhost" || host === "[::1]" || /^127(?:\.\d{1,3}){3}$/.test(host);
  // iPadOS can advertise both Macintosh and MacIntel when requesting desktop sites.
  return loopback && (location.protocol === "http:" || location.protocol === "https:")
    && (/^Mac/.test(navigator.platform) || /Macintosh/.test(navigator.userAgent))
    && !(navigator.maxTouchPoints > 1 || /iPhone|iPad|iPod/.test(navigator.userAgent));
}

export function analysisNotificationsEnabled(): boolean {
  return supportsAnalysisNotifications() && (unsavedPreference ?? (safeGet(preferenceKey) !== "false"));
}

export function setAnalysisNotificationsEnabled(enabled: boolean): void {
  const value = String(enabled);
  safeSet(preferenceKey, value);
  // Honor the toggle for this page's lifetime even when browser storage is blocked.
  unsavedPreference = safeGet(preferenceKey) === value ? undefined : enabled;
}
