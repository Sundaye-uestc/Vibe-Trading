/**
 * LLMs emit LaTeX with `\(...\)` / `\[...\]` delimiters, but remark-math only
 * parses dollar-delimited math. Single-dollar parsing is disabled in the
 * renderer (finance text like "from $150 to $120" would become a formula), so
 * everything is normalized to the `$$` forms remark-math still accepts:
 * `\(x\)` → inline `$$x$$`, `\[x\]` → display block. Fenced/inline code is
 * left untouched, including a trailing fence left unclosed mid-stream.
 */

// Fences begin on their own line; inline code uses matching backtick runs.
const FENCE_LINE = /^ {0,3}(?:`{3,}[^`\n]*|~{3,}[^\n]*)(?:\n|$)/.source;

function normalizeSegment(segment: string): string {
  return segment
    .replace(/\\\[([\s\S]+?)\\\]/g, (_match, expr: string) => `\n\n$$\n${expr.trim()}\n$$\n\n`)
    .replace(/\\\(([\s\S]+?)\\\)/g, (_match, expr: string) => `$$${expr.trim()}$$`);
}

export function normalizeMathDelimiters(content: string): string {
  const starts = new RegExp("(" + FENCE_LINE + ")|`+", "gm");
  // Inline spans can cross soft line breaks, but their paragraph ends at a
  // blank line or a fenced code block. Stop before consuming either boundary.
  const inlineEnds = new RegExp("(" + FENCE_LINE + "|^[ \\t]*\\r?$)|`+", "gm");
  const parts: string[] = [];
  let textStart = 0;
  let start: RegExpExecArray | null;

  while ((start = starts.exec(content)) !== null) {
    const fence = start[1] ? /^ {0,3}(`{3,}|~{3,})/.exec(start[1]) : null;
    let codeEnd: number;
    if (fence) {
      // A shorter run or backticks inside a code line cannot close a fence.
      const closing = new RegExp(`^ {0,3}${fence[1][0]}{${fence[1].length},}[ \\t]*\\r?$`, "gm");
      closing.lastIndex = starts.lastIndex;
      const end = closing.exec(content);
      codeEnd = end ? end.index + end[0].length : content.length;
    } else {
      inlineEnds.lastIndex = starts.lastIndex;
      let end: RegExpExecArray | null;
      do {
        end = inlineEnds.exec(content);
      } while (end && end[1] === undefined && end[0].length !== start[0].length);
      // An unmatched inline delimiter is prose, unlike a streaming fence.
      if (!end || end[1] !== undefined) continue;
      codeEnd = end.index + end[0].length;
    }
    parts.push(normalizeSegment(content.slice(textStart, start.index)));
    parts.push(content.slice(start.index, codeEnd));
    textStart = codeEnd;
    starts.lastIndex = codeEnd;
  }
  parts.push(normalizeSegment(content.slice(textStart)));
  return parts.join("");
}
