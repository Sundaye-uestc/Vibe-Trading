import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Settings } from "../Settings";

const apiMock = vi.hoisted(() => ({
  getLLMSettings: vi.fn(),
  getDataSourceSettings: vi.fn(),
  getChannelStatus: vi.fn(),
  listLLMModels: vi.fn(),
  startChannels: vi.fn(),
  stopChannels: vi.fn(),
  updateLLMSettings: vi.fn(),
  updateDataSourceSettings: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: apiMock,
    isAuthRequiredError: vi.fn(() => false),
  };
});

vi.mock("@/lib/apiAuth", () => ({
  getApiAuthKey: vi.fn(() => ""),
  setApiAuthKey: vi.fn(),
}));

function llmSettings() {
  return {
    provider: "openrouter",
    model_name: "deepseek/deepseek-v3.2",
    base_url: "https://openrouter.ai/api/v1",
    api_key_env: "OPENROUTER_API_KEY",
    api_key_configured: false,
    api_key_required: true,
    temperature: 0.1,
    timeout_seconds: 120,
    max_retries: 2,
    reasoning_effort: "",
    sse_timeout_seconds: 300,
    env_path: "agent/.env",
    providers: [
      {
        name: "openrouter",
        label: "OpenRouter",
        api_key_env: "OPENROUTER_API_KEY",
        base_url_env: "OPENROUTER_BASE_URL",
        default_model: "deepseek/deepseek-v3.2",
        default_base_url: "https://openrouter.ai/api/v1",
        api_key_required: true,
        auth_type: "api_key",
      },
    ],
  };
}

function dataSourceSettings() {
  return {
    tushare_token_configured: false,
    baostock_supported: true,
    baostock_installed: true,
    baostock_message: "BaoStock available",
    env_path: "agent/.env",
  };
}

function channelStatus(overrides = {}) {
  return {
    running: false,
    inbound_queue: 0,
    outbound_queue: 0,
    session_count: 0,
    channels: {
      websocket: {
        name: "websocket",
        display_name: "WebSocket",
        configured: true,
        enabled: true,
        available: true,
        loaded: true,
        running: false,
        error: "",
        install_hint: "",
      },
      telegram: {
        name: "telegram",
        display_name: "Telegram",
        configured: true,
        enabled: false,
        available: false,
        loaded: false,
        running: false,
        error: "ModuleNotFoundError",
        install_hint: "pip install 'vibe-trading-ai[telegram]'",
      },
    },
    ...overrides,
  };
}

describe("Settings IM channels panel", () => {
  beforeEach(() => {
    apiMock.getLLMSettings.mockResolvedValue(llmSettings());
    apiMock.getDataSourceSettings.mockResolvedValue(dataSourceSettings());
    apiMock.getChannelStatus.mockResolvedValue(channelStatus());
    apiMock.listLLMModels.mockResolvedValue({
      provider: "openrouter",
      models: ["deepseek/deepseek-v3.2"],
      source: "default",
      warning_code: "api_key_required",
    });
    apiMock.startChannels.mockResolvedValue(channelStatus({ running: true }));
    apiMock.stopChannels.mockResolvedValue(channelStatus());
  });

  it("renders channel runtime status and refreshes it", async () => {
    render(<Settings />);
    fireEvent.click(screen.getByRole("tab", { name: "Channels" }));

    expect(await screen.findByText("websocket")).toBeVisible();
    expect(screen.getByRole("heading", { name: "IM Channels" })).toBeVisible();
    expect(screen.getByText("telegram")).toBeInTheDocument();
    expect(screen.getByText("pip install 'vibe-trading-ai[telegram]'")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(apiMock.getChannelStatus).toHaveBeenCalledTimes(2));
  });

  it("starts channels from the settings control surface", async () => {
    render(<Settings />);
    fireEvent.click(screen.getByRole("tab", { name: "Channels" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Start channels" })).toBeEnabled());

    fireEvent.click(screen.getByRole("button", { name: "Start channels" }));

    await waitFor(() => expect(apiMock.startChannels).toHaveBeenCalledTimes(1));
  });

  it("still renders LLM and data source settings when channel status fails", async () => {
    apiMock.getChannelStatus.mockRejectedValue(
      new Error('Expected JSON from /channels/status, got text/html: <!doctype html>'),
    );

    render(<Settings />);

    expect(await screen.findByDisplayValue("https://openrouter.ai/api/v1")).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Market data" }));
    expect(await screen.findByRole("heading", { name: "Data Source Settings" })).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Channels" }));
    expect(screen.getByRole("heading", { name: "IM Channels" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start channels" })).toBeDisabled();
  });

  it("renders SDK-managed provider authentication without editable transport fields", async () => {
    apiMock.getLLMSettings.mockResolvedValue({
      ...llmSettings(),
      provider: "copilot",
      model_name: "claude-sonnet-5",
      base_url: "https://api.githubcopilot.com",
      api_key_env: "COPILOT_GITHUB_TOKEN",
      api_key_required: false,
      providers: [
        {
          name: "copilot",
          label: "GitHub Copilot SDK",
          api_key_env: "COPILOT_GITHUB_TOKEN",
          base_url_env: "COPILOT_BASE_URL",
          default_model: "claude-sonnet-5",
          default_base_url: "https://api.githubcopilot.com",
          api_key_required: false,
          auth_type: "gh_cli",
          login_command: "gh auth login",
        },
      ],
    });

    render(<Settings />);

    expect(
      await screen.findByDisplayValue("https://api.githubcopilot.com"),
    ).toBeDisabled();
    const authStatus = screen.getByText(
      "This provider manages authentication. Run: gh auth login",
    );
    expect(authStatus.closest("label")?.querySelector("input")).toBeDisabled();
  });

  it("translates stable model-discovery warning codes in the frontend", async () => {
    render(<Settings />);
    fireEvent.click(await screen.findByRole("button", { name: "Load models" }));

    expect(await screen.findByText(
      "Enter or save this provider's API key to load its available models.",
    )).toBeInTheDocument();
  });

  it("moves selection and keyboard focus together and exposes only the selected panel", async () => {
    render(<Settings />);
    const models = screen.getByRole("tab", { name: "Models" });
    const data = screen.getByRole("tab", { name: "Market data" });
    const general = screen.getByRole("tab", { name: "General" });
    expect(models).toHaveAttribute("aria-selected", "true");
    expect(models.tabIndex).toBe(0);
    expect(data.tabIndex).toBe(-1);
    models.focus();
    fireEvent.keyDown(models, { key: "ArrowRight" });
    expect(data).toHaveFocus();
    expect(data).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("Market data");
    expect(screen.getByRole("tabpanel").id).toBe(data.getAttribute("aria-controls"));

    fireEvent.keyDown(data, { key: "End" });
    expect(general).toHaveFocus();
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("General");
    fireEvent.keyDown(general, { key: "Home" });
    expect(models).toHaveFocus();
    expect(screen.getByRole("tabpanel")).toHaveAccessibleName("Models");
    await screen.findByDisplayValue("https://openrouter.ai/api/v1");
  });

  it("keeps local API access and other settings reachable when model settings cannot load", async () => {
    apiMock.getLLMSettings.mockRejectedValue(new Error("Model configuration unavailable"));
    render(<Settings />);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Model configuration unavailable"));
    fireEvent.click(screen.getByRole("tab", { name: "General" }));
    expect(screen.getByLabelText("Server API key")).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Market data" }));
    expect(await screen.findByRole("heading", { name: "Data Source Settings" })).toBeVisible();
  });
});
