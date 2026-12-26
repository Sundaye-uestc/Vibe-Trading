import { fireEvent, render, screen } from "@testing-library/react";
import { api } from "@/lib/api";
import { Settings } from "../Settings";

vi.mock("@/components/settings/QVerisSettings", () => ({ QVerisSettings: () => null }));

const checkboxName = "Show a macOS notification when analysis is complete";
const browser = (globalThis as typeof globalThis & {
  jsdom: { reconfigure: (options: { url: string }) => void };
}).jsdom;
const originalUrl = window.location.href;

function setBrowser(url: string, platform = "MacIntel", maxTouchPoints = 0, userAgent = "Macintosh") {
  browser.reconfigure({ url });
  vi.stubGlobal("navigator", { platform, maxTouchPoints, userAgent });
}

describe("analysis completion notifications", () => {
  beforeEach(() => {
    // This browser preference should work even while backend settings are loading.
    vi.spyOn(api, "getLLMSettings").mockReturnValue(new Promise(() => {}));
    vi.spyOn(api, "getDataSourceSettings").mockReturnValue(new Promise(() => {}));
    vi.spyOn(api, "getChannelStatus").mockReturnValue(new Promise(() => {}));
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ message_id: "m1", attempt_id: "a1" })));
  });

  afterEach(() => {
    localStorage.clear();
    delete window.vibeDesktop;
    browser.reconfigure({ url: originalUrl });
    vi.unstubAllGlobals();
  });

  it("omits the General tab when the desktop shell has no device-specific settings", () => {
    setBrowser("http://localhost:5899/settings", "Win32", 0, "Windows NT");
    window.vibeDesktop = {
      isDesktop: true,
      getCredentialStatus: vi.fn(),
      setCredential: vi.fn(),
      restartBackend: vi.fn(),
    };
    render(<Settings />);
    expect(screen.queryByRole("tab", { name: "General" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Models" })).toHaveAttribute("aria-selected", "true");
  });

  it("opts in by default, remembers the switch and applies changes to the next send", async () => {
    setBrowser("http://127.0.0.1:5899/settings");
    const page = render(<Settings />);
    fireEvent.click(screen.getByRole("tab", { name: "General" }));
    const toggle = screen.getByRole("checkbox", { name: checkboxName });
    expect(toggle).toBeChecked();
    await api.sendMessage("s", "first", "high");
    expect(fetch).toHaveBeenLastCalledWith("/sessions/s/messages", expect.objectContaining({
      body: JSON.stringify({ content: "first", reasoning_effort: "high", notify_on_completion: true }),
    }));

    fireEvent.click(toggle);
    page.unmount();
    render(<Settings />);
    fireEvent.click(screen.getByRole("tab", { name: "General" }));
    const savedToggle = screen.getByRole("checkbox", { name: checkboxName });
    expect(savedToggle).not.toBeChecked();
    await api.sendMessage("s", "second");
    expect(fetch).toHaveBeenLastCalledWith("/sessions/s/messages", expect.objectContaining({
      body: JSON.stringify({ content: "second" }),
    }));

    fireEvent.click(savedToggle);
    await api.sendMessage("s", "third");
    expect(fetch).toHaveBeenLastCalledWith("/sessions/s/messages", expect.objectContaining({
      body: JSON.stringify({ content: "third", notify_on_completion: true }),
    }));
  });

  it.each([
    ["http://localhost:5899", "MacIntel", 0, "Macintosh", true],
    ["http://[::1]:5899", "MacIntel", 0, "Macintosh", true],
    ["https://127.0.0.3", "MacIntel", 0, "Macintosh", true],
    ["https://trading.example", "MacIntel", 0, "Macintosh", false],
    ["http://127.0.0.1.example", "MacIntel", 0, "Macintosh", false],
    ["http://localhost", "MacIntel", 5, "Macintosh", false],
    ["http://localhost", "iPhone", 1, "iPhone; CPU iPhone OS like Mac OS X", false],
    ["http://localhost", "Win32", 0, "Windows NT", false],
  ] as const)("uses the same eligibility for the settings and chat request (%s, %s, %i)", async (
    url, platform, touch, ua, eligible,
  ) => {
    setBrowser(url, platform, touch, ua);
    render(<Settings />);
    fireEvent.click(screen.getByRole("tab", { name: "General" }));
    expect(Boolean(screen.queryByRole("checkbox", { name: checkboxName }))).toBe(eligible);
    await api.sendMessage("s", "hello", "");
    expect(fetch).toHaveBeenLastCalledWith("/sessions/s/messages", expect.objectContaining({
      body: JSON.stringify({
        content: "hello", reasoning_effort: "", ...(eligible ? { notify_on_completion: true } : {}),
      }),
    }));
  });
});
