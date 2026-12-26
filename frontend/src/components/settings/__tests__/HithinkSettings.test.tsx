import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { HithinkSettings } from "../HithinkSettings";
import { toast } from "sonner";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() } }));

const key = "browser-test-fixture-key";
const testPath = "/settings/data-sources/hithink/test";
const submit = () => screen.getByRole("button", { name: "Save" });
const check = () => screen.getByRole("button", { name: "Test connection" });
const input = () => screen.getByLabelText("HiThink API key");

function enterKey(value: string) {
  fireEvent.change(input(), { target: { value } });
}

describe("HiThink market data credentials", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    delete window.vibeDesktop;
  });

  it("tests an unsaved key, persists only that key, and tests or clears it without exposing its value", async () => {
    const send = vi.mocked(fetch);
    send.mockResolvedValueOnce(Response.json({ ok: true }))
      .mockResolvedValueOnce(Response.json({ hithink_api_key_configured: true }))
      .mockResolvedValueOnce(Response.json({ ok: false, error_code: "invalid_key" }))
      .mockResolvedValueOnce(Response.json({ hithink_api_key_configured: false }));
    render(<HithinkSettings initiallyConfigured={false} />);
    expect(input()).toHaveAttribute("type", "password");
    expect(screen.getByRole("link", { name: "Get an API key" })).toHaveAttribute("href", "https://fuyao.aicubes.cn/admin/");
    expect(submit()).toBeDisabled();
    expect(check()).toBeDisabled();
    enterKey(" " + key + " ");
    fireEvent.click(check());
    expect(await screen.findByRole("status")).toHaveTextContent("A-share quote retrieved successfully");
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenLastCalledWith(testPath, expect.objectContaining({
      method: "POST", body: JSON.stringify({ hithink_api_key: key }),
    }));
    fireEvent.click(submit());
    expect(await screen.findByText("Configured")).toBeVisible();
    expect(input()).toHaveValue("");
    expect(send).toHaveBeenLastCalledWith("/settings/data-sources", expect.objectContaining({
      method: "PUT", body: JSON.stringify({ hithink_api_key: key }),
    }));
    fireEvent.click(check());
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("invalid or has been revoked"));
    expect(send).toHaveBeenLastCalledWith(testPath, expect.objectContaining({ body: "{}" }));
    fireEvent.click(screen.getByLabelText("Clear saved API key"));
    expect(check()).toBeDisabled();
    expect(input()).toBeDisabled();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    fireEvent.click(submit());
    expect(await screen.findByText("Not configured")).toBeVisible();
    expect(send).toHaveBeenLastCalledWith("/settings/data-sources", expect.objectContaining({
      method: "PUT", body: JSON.stringify({ clear_hithink_api_key: true }),
    }));
    expect(JSON.stringify(localStorage)).not.toContain(key);
  });

  it("keeps provider errors out of the UI and resets the check on changes", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ ok: false, error_code: key }))
      .mockResolvedValueOnce(Response.json({ ok: false, error_code: "rate_limited" }))
      .mockRejectedValueOnce(new Error(key));
    render(<HithinkSettings initiallyConfigured />);
    fireEvent.click(check());
    expect(await screen.findByRole("status")).toHaveTextContent("Could not retrieve a quote");
    expect(screen.getByRole("status")).not.toHaveTextContent(key);
    enterKey("replacement");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    fireEvent.click(check());
    expect(await screen.findByRole("status")).toHaveTextContent("Rate limit reached");
    fireEvent.click(submit());
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Failed to save"));
    expect(input()).toHaveValue("replacement");
  });

  it("saves and removes desktop credentials through the encrypted store", async () => {
    const setCredential = vi.fn().mockResolvedValue({ available: true, configured: [], migrated: [] });
    const restartBackend = vi.fn().mockResolvedValue(true);
    window.vibeDesktop = { isDesktop: true, getCredentialStatus: vi.fn(), setCredential, restartBackend };
    render(<HithinkSettings initiallyConfigured={false} />);
    enterKey(key);
    fireEvent.click(submit());
    expect(await screen.findByText("Configured")).toBeVisible();
    expect(setCredential).toHaveBeenCalledWith("HITHINK_FINANCE_API_KEY", key);
    fireEvent.click(screen.getByLabelText("Clear saved API key"));
    fireEvent.click(submit());
    expect(await screen.findByText("Not configured")).toBeVisible();
    expect(setCredential).toHaveBeenLastCalledWith("HITHINK_FINANCE_API_KEY", null);
    expect(restartBackend).toHaveBeenCalledTimes(2);
    expect(fetch).not.toHaveBeenCalled();
  });
});
