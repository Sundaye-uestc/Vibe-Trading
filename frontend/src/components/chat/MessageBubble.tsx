import i18n from '@/i18n';
import { Component, memo, useState, useEffect, useCallback, useRef, type ReactNode } from "react";
import { GitFork, User, XCircle, RefreshCw, Copy, Check, Paperclip, Users, Target, Clock3, Minimize2, AlertTriangle } from "lucide-react";
import ReactMarkdown, { type Options as ReactMarkdownOptions } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeHighlight from "rehype-highlight";
import rehypeKatex from "rehype-katex";
import "katex/dist/katex.min.css";
import { toast } from "sonner";
import { normalizeMathDelimiters } from "@/lib/markdown";
import { formatTimestamp } from "@/lib/formatters";
import type { AgentMessage } from "@/types/agent";
import type { StoredAgentMessage } from "@/stores/agent";
import { AgentAvatar, getUserAvatarConfig, type AvatarConfig } from "./AgentAvatar";
import { RunCompleteCard } from "./RunCompleteCard";

// singleDollarTextMath off: dollar amounts ("$150 to $120") must never parse as
// formulas; LLM \(...\)/\[...\] delimiters are normalized to $$ before render.
const remarkPlugins: ReactMarkdownOptions["remarkPlugins"] = [
  remarkGfm,
  [remarkMath, { singleDollarTextMath: false }],
];
const rehypePlugins: ReactMarkdownOptions["rehypePlugins"] = [rehypeHighlight, rehypeKatex];
const markdownComponents: ReactMarkdownOptions["components"] = {
  table: ({ node, ...props }) => {
    void node;
    return (
      <div className="overflow-x-auto">
        <table {...props} />
      </div>
    );
  },
  a: ({ node, ...props }) => {
    void node;
    return <a {...props} target="_blank" rel="noopener noreferrer" />;
  },
};
const proseClassName = "studio-prose prose prose-sm dark:prose-invert max-w-none text-[15px] leading-[1.85] prose-p:font-sans prose-p:text-[15px] prose-p:leading-[1.85] prose-li:font-sans prose-li:text-[15px] prose-li:leading-[1.85] prose-headings:font-sans prose-table:font-sans prose-code:font-mono prose-blockquote:font-sans [&_blockquote_p]:font-sans prose-th:px-3 prose-th:py-2 prose-td:px-3 prose-td:py-2 prose-th:text-start prose-th:text-xs prose-th:font-medium prose-td:text-xs";

interface MarkdownErrorBoundaryProps {
  content: string;
  children: ReactNode;
}

interface MarkdownErrorBoundaryState {
  failed: boolean;
}

class MarkdownErrorBoundary extends Component<MarkdownErrorBoundaryProps, MarkdownErrorBoundaryState> {
  state: MarkdownErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(): MarkdownErrorBoundaryState {
    return { failed: true };
  }

  componentDidUpdate(previous: MarkdownErrorBoundaryProps) {
    if (this.state.failed && previous.content !== this.props.content) {
      this.setState({ failed: false });
    }
  }

  render() {
    if (this.state.failed) {
      return <span className="whitespace-pre-wrap">{this.props.content}</span>;
    }
    return this.props.children;
  }
}

interface MarkdownContentProps {
  content: string;
  streaming?: boolean;
  showCursor?: boolean;
}

export const MarkdownContent = memo(function MarkdownContent({
  content,
  streaming = false,
  showCursor = false,
}: MarkdownContentProps) {
  let normalized = content;
  try {
    normalized = normalizeMathDelimiters(content);
  } catch {
    normalized = content;
  }

  return (
    <div className={proseClassName}>
      <MarkdownErrorBoundary content={content}>
        <ReactMarkdown
          remarkPlugins={remarkPlugins}
          rehypePlugins={streaming ? [] : rehypePlugins}
          components={markdownComponents}
        >
          {normalized}
        </ReactMarkdown>
      </MarkdownErrorBoundary>
      {showCursor && (
        <span className="inline-block w-0.5 h-4 bg-primary ml-0.5 animate-pulse align-middle" />
      )}
    </div>
  );
});

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to the selection-based compatibility path.
  }

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  } finally {
    textarea.remove();
  }
  return copied;
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const resetTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (resetTimer.current) clearTimeout(resetTimer.current);
    };
  }, []);
  const handleCopy = useCallback(async () => {
    if (await copyText(text)) {
      if (!mounted.current) return;
      setCopied(true);
      if (resetTimer.current) clearTimeout(resetTimer.current);
      resetTimer.current = setTimeout(() => setCopied(false), 1500);
      return;
    }
    toast.error(i18n.t("messageBubble.copyFailed"));
  }, [text]);
  const label = copied ? i18n.t("messageBubble.copied") : i18n.t("messageBubble.copy");

  return (
    <button
      onClick={handleCopy}
      className="studio-copy-button absolute top-0 end-0 rounded-lg text-muted-foreground hover:text-foreground opacity-0 group-hover:opacity-100 focus-visible:opacity-100 transition-opacity"
      aria-label={label}
      title={label}
    >
      {copied ? <Check className="h-3.5 w-3.5 text-success" /> : <Copy className="h-3.5 w-3.5" />}
      {copied && (
        <span className="sr-only" role="status">
          {i18n.t("messageBubble.copied")}
        </span>
      )}
    </button>
  );
}

function UserAvatar() {
  const [config, setConfig] = useState<AvatarConfig>(getUserAvatarConfig);

  useEffect(() => {
    const handler = (e: Event) => {
      const detail = (e as CustomEvent).detail;
      if (detail?.tab === "user") {
        setConfig(getUserAvatarConfig());
      }
    };
    window.addEventListener("avatar-changed", handler);
    return () => window.removeEventListener("avatar-changed", handler);
  }, []);

  // Check if user has explicitly set a custom avatar
  const hasCustom = !!localStorage.getItem("qa-user-avatar");
  if (!hasCustom) {
    return (
      <div className="h-8 w-8 rounded-full bg-muted flex items-center justify-center shrink-0 mt-0.5">
        <User className="h-4 w-4 text-muted-foreground" />
      </div>
    );
  }

  if (config.type === "image" && config.imageDataUrl) {
    const pos = config.imagePosition || { x: 50, y: 50 };
    return (
      <div
        className="h-8 w-8 rounded-full shrink-0 mt-0.5 select-none overflow-hidden"
        style={{
          backgroundImage: `url(${config.imageDataUrl})`,
          backgroundSize: "cover",
          backgroundPosition: `${pos.x}% ${pos.y}%`,
        }}
      />
    );
  }

  return (
    <div
      className={`h-8 w-8 rounded-full bg-gradient-to-br ${config.gradient} flex items-center justify-center text-white text-xs font-bold shrink-0 mt-0.5 select-none`}
    >
      {config.letter}
    </div>
  );
}

function getRetryHint(content: string): string {
  const lower = content.toLowerCase();
  if (lower.includes("timeout") || lower.includes("timed out")) {
    return i18n.t("messageBubble.timeoutHint");
  }
  if (lower.includes("api") || lower.includes("rate limit") || lower.includes("429") || lower.includes("500") || lower.includes("502") || lower.includes("503")) {
    return i18n.t("messageBubble.apiFailedHint");
  }
  return i18n.t("messageBubble.executionFailedHint");
}

interface Props {
  msg: StoredAgentMessage;
  onRetry?: (msg: AgentMessage) => void;
  onFork?: (turnId: string) => void;
  forking?: boolean;
}

function formatElapsed(elapsedMs: number): string {
  if (elapsedMs < 1000) return `${Math.max(1, Math.round(elapsedMs))} ms`;
  const seconds = elapsedMs / 1000;
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${Math.round(seconds % 60)}s`;
}

export const MessageBubble = memo(function MessageBubble({ msg, onRetry, onFork, forking }: Props) {
  if (msg.type === "user") {
    const meta = msg.meta;
    const attachments = meta?.attachments
      ?? (meta?.attachment ? [meta.attachment] : []);
    const ts = msg.timestamp ? formatTimestamp(msg.timestamp) : null;
    return (
      <div className="studio-user-message flex justify-end gap-3 group">
        <div className="studio-user-bubble max-w-[78%] max-h-[40vh] overflow-y-auto break-words rounded-[18px] bg-muted px-4 py-3 text-[15px] text-foreground leading-relaxed whitespace-pre-wrap">
          {meta && (attachments.length > 0 || meta.swarmMode || meta.goalMode) && (
            <div className="mb-1.5 flex flex-wrap justify-end gap-1.5 text-[10px] leading-none text-muted-foreground">
              {attachments.map((attachment, index) => (
                <span
                  key={`${attachment.filename}-${index}`}
                  className="inline-flex max-w-full items-center gap-1 rounded-full bg-background/60 px-2 py-1 text-muted-foreground"
                  title={i18n.t("agent.attachmentChip" as never)}
                >
                  <Paperclip className="h-3 w-3 shrink-0" />
                  <span className="sr-only">{i18n.t("agent.attachmentChip" as never)}: </span>
                  <span className="truncate">{attachment.filename}</span>
                </span>
              ))}
              {meta.swarmMode && (
                <span className="inline-flex items-center gap-1 rounded-full bg-background/60 px-2 py-1 text-muted-foreground">
                  <Users className="h-3 w-3" />
                  {i18n.t("agent.swarmModeChip" as never)}
                </span>
              )}
              {meta.goalMode && (
                <span className="inline-flex items-center gap-1 rounded-full bg-background/60 px-2 py-1 text-muted-foreground">
                  <Target className="h-3 w-3" />
                  {i18n.t("agent.goalModeChip" as never)}
                </span>
              )}
            </div>
          )}
          {msg.content}
          {ts && <span className="studio-message-time block text-[11px] text-muted-foreground text-end mt-2">{ts}</span>}
        </div>
        <UserAvatar />
      </div>
    );
  }

  const turnId = msg.meta?.turnId;
  const forkAction = onFork && turnId && (
    <button
      type="button"
      onClick={() => onFork(turnId)}
      disabled={forking}
      className="inline-flex min-h-9 items-center gap-1 rounded-lg px-2 text-xs text-muted-foreground hover:bg-primary/10 hover:text-primary disabled:opacity-50"
    >
      <GitFork size={14} aria-hidden /> {i18n.t("agent.duplex.fork")}
    </button>
  );

  if (msg.type === "answer") {
    return (
      <div className="studio-answer flex gap-3 group relative">
        <AgentAvatar />
        <div className="flex-1 min-w-0 space-y-1.5">
          <CopyButton text={msg.content} />
          {msg.meta?.background && <p className="text-xs text-primary">{i18n.t("agent.duplex.result")}</p>}
          {msg.degraded && (
            <div role="status" className="flex items-start gap-2 rounded-lg border border-amber-500/25 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <p><span className="font-medium">{i18n.t("agent.activity.partial" as never)}</span>{" · "}{i18n.t("messageBubble.partialResultHint" as never)}</p>
            </div>
          )}
          <MarkdownContent content={msg.content} />
          {(msg.elapsed_ms != null || forkAction) && (
            <div className="studio-answer-meta mt-2 flex items-center gap-2 text-[11px] text-muted-foreground">
              {msg.elapsed_ms != null && <span className="inline-flex items-center gap-1 tabular-nums" title={i18n.t("messageBubble.elapsedTime")}>
                <Clock3 className="h-3 w-3" aria-hidden="true" />
                {formatElapsed(msg.elapsed_ms)}
              </span>}
              {forkAction}
            </div>
          )}
        </div>
      </div>
    );
  }

  if (msg.type === "run_complete" && msg.runId) {
    return <><RunCompleteCard msg={msg} />{forkAction}</>;
  }

  if (msg.type === "compact") {
    return (
      <div className="studio-compaction-divider flex items-center gap-3" role="separator">
        <span className="h-px flex-1 bg-border/70" />
        <details className="group shrink-0">
          <summary className="flex cursor-pointer list-none items-center gap-1.5 rounded-full border border-border/70 bg-muted/35 px-2.5 py-0.5 text-[10px] text-muted-foreground transition-colors hover:bg-muted hover:text-foreground">
            <Minimize2 className="h-3 w-3" aria-hidden="true" />
            {i18n.t("agent.contextCompacted" as never)}
          </summary>
          <div className="mt-2 max-h-64 overflow-y-auto rounded-lg border bg-muted/20 p-3 text-xs leading-relaxed text-muted-foreground whitespace-pre-wrap">
            {msg.content}
          </div>
        </details>
        <span className="h-px flex-1 bg-border/70" />
      </div>
    );
  }

  if (msg.type === "error") {
    const hint = getRetryHint(msg.content);
    return (
      <div className="flex gap-3">
        <AgentAvatar />
        <div className="space-y-2">
          <div className="flex items-start gap-2 rounded-xl border border-danger/30 bg-danger/5 px-4 py-3">
            <XCircle className="h-4 w-4 text-danger shrink-0 mt-0.5" />
            <p className="text-sm text-danger leading-relaxed">{msg.content}</p>
          </div>
          {onRetry && (
            <div className="space-y-1.5">
              <p className="text-xs leading-relaxed text-muted-foreground">{hint}</p>
              <button
                onClick={() => onRetry(msg)}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs text-muted-foreground hover:text-foreground hover:bg-muted/80 border border-transparent hover:border-border transition-all"
                title={i18n.t("messageBubble.retry" as never)}
              >
                <RefreshCw className="h-3 w-3" />
                <span>{i18n.t("messageBubble.retry" as never)}</span>
              </button>
            </div>
          )}
        </div>
      </div>
    );
  }

  // Fallback: show content for any unhandled message type
  if (msg.content) {
    return (
      <div className="flex gap-3">
        <AgentAvatar />
        <p className="text-sm text-muted-foreground leading-relaxed">{msg.content}</p>
      </div>
    );
  }

  return null;
});
