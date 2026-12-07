"use client";

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { isSafeHttpUrl } from "@/lib/api";

interface MarkdownContentProps {
  content: string;
  className?: string;
}

type BlockNode =
  | { kind: "code"; language: string; code: string }
  | { kind: "heading"; level: 1 | 2 | 3; text: string }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; items: string[] }
  | { kind: "quote"; lines: string[] }
  | { kind: "paragraph"; lines: string[] };

const INLINE_TOKEN_RE =
  /(`[^`\n]{1,500}`|\*\*(?:`[^`\n]{1,200}`|[^*`\n]){1,500}\*\*|\*(?:`[^`\n]{1,200}`|[^*`\n]){1,500}\*|\[[^\[\]\n]{1,200}\]\(([^()\s]{1,2048})\))/g;

function renderInline(text: string, keyPrefix: string, depth = 0): ReactNode[] {
  const nodes: ReactNode[] = [];
  let lastIndex = 0;
  let matchIdx = 0;

  for (const match of text.matchAll(INLINE_TOKEN_RE)) {
    const start = match.index ?? 0;
    const token = match[0];
    if (start > lastIndex) {
      nodes.push(text.slice(lastIndex, start));
    }

    const key = `${keyPrefix}-${matchIdx++}`;
    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={key}
          className="rounded bg-slate-200/70 px-1.5 py-0.5 font-mono text-[12px] text-slate-900"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      const inner = token.slice(2, -2);
      nodes.push(
        <strong key={key} className="font-semibold text-slate-900">
          {depth < 2 ? renderInline(inner, `${key}-b`, depth + 1) : inner}
        </strong>,
      );
    } else if (token.startsWith("*") && token.endsWith("*")) {
      const inner = token.slice(1, -1);
      nodes.push(
        <em key={key} className="italic">
          {depth < 2 ? renderInline(inner, `${key}-i`, depth + 1) : inner}
        </em>,
      );
    } else if (token.startsWith("[")) {
      const splitIdx = token.indexOf("](");
      const label = token.slice(1, splitIdx);
      const rawUrl = token.slice(splitIdx + 2, -1);
      const renderedLabel = depth < 2 ? renderInline(label, `${key}-a`, depth + 1) : label;
      if (isSafeHttpUrl(rawUrl)) {
        nodes.push(
          <a
            key={key}
            href={rawUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="text-sky-700 underline hover:text-sky-900"
          >
            {renderedLabel}
          </a>,
        );
      } else {
        nodes.push(<span key={key}>{renderedLabel}</span>);
      }
    } else {
      nodes.push(token);
    }
    lastIndex = start + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

/** Inline-only XSS-safe Markdown renderer (for rubric bullet items & short notes). */
export function InlineMarkdown({ content, className = "" }: MarkdownContentProps) {
  return <span className={className}>{renderInline(content, "inline")}</span>;
}

function parseBlocks(raw: string): BlockNode[] {
  const lines = raw.replace(/\r\n?|\u2028|\u2029/g, "\n").split("\n");
  const blocks: BlockNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i] ?? "";
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    if (trimmed.startsWith("```")) {
      const language = trimmed.slice(3).trim().slice(0, 32) || "text";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !(lines[i] ?? "").trim().startsWith("```")) {
        codeLines.push(lines[i] ?? "");
        i += 1;
      }
      if (i < lines.length) {
        i += 1;
      }
      blocks.push({ kind: "code", language, code: codeLines.join("\n") });
      continue;
    }

    // ATX headings (#, ##, ###)
    const headingMatch = /^(#{1,3})\s+([\s\S]+)$/.exec(trimmed);
    if (headingMatch) {
      const level = Math.min(3, headingMatch[1]?.length ?? 1) as 1 | 2 | 3;
      blocks.push({ kind: "heading", level, text: (headingMatch[2] ?? "").trim() });
      i += 1;
      continue;
    }

    // Blockquote
    if (trimmed.startsWith("> ")) {
      const quoteLines: string[] = [];
      while (i < lines.length && (lines[i] ?? "").trim().startsWith(">")) {
        quoteLines.push((lines[i] ?? "").trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ kind: "quote", lines: quoteLines });
      continue;
    }

    // Unordered list
    if (/^[-*]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test((lines[i] ?? "").trim())) {
        items.push((lines[i] ?? "").trim().replace(/^[-*]\s+/, ""));
        i += 1;
      }
      blocks.push({ kind: "ul", items });
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test((lines[i] ?? "").trim())) {
        items.push((lines[i] ?? "").trim().replace(/^\d+\.\s+/, ""));
        i += 1;
      }
      blocks.push({ kind: "ol", items });
      continue;
    }

    // Paragraph (coalesce consecutive plain lines)
    const paraLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i] ?? "";
      const curTrim = cur.trim();
      if (
        !curTrim ||
        curTrim.startsWith("```") ||
        /^#{1,3}\s+/.test(curTrim) ||
        curTrim.startsWith("> ") ||
        /^[-*]\s+/.test(curTrim) ||
        /^\d+\.\s+/.test(curTrim)
      ) {
        break;
      }
      paraLines.push(cur);
      i += 1;
    }
    if (paraLines.length === 0) {
      // Hard progress invariant: always consume at least one line to prevent infinite loops
      paraLines.push(lines[i] ?? "");
      i += 1;
    }
    blocks.push({ kind: "paragraph", lines: paraLines });
  }

  return blocks;
}

function CodeBlockView({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
      }
    };
  }, []);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(code);
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
      }
      setCopied(true);
      timerRef.current = setTimeout(() => {
        setCopied(false);
        timerRef.current = null;
      }, 1500);
    } catch {
      // Clipboard unavailable in restricted context
    }
  }

  return (
    <div className="my-2 max-w-full overflow-hidden rounded-lg border border-slate-800 bg-slate-950 text-slate-100">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-3 py-1 font-mono text-[11px] text-slate-400">
        <span>{language}</span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="cursor-pointer rounded border border-slate-700 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800"
        >
          {copied ? "복사됨" : "복사"}
        </button>
      </div>
      <pre className="max-w-full overflow-x-auto p-3 font-mono text-xs leading-5 text-slate-100">
        <code>{code}</code>
      </pre>
    </div>
  );
}

/** XSS-safe React JSX Markdown renderer without raw HTML injection. */
export function MarkdownContent({ content, className = "" }: MarkdownContentProps) {
  const blocks = parseBlocks(content);

  return (
    <div className={`min-w-0 max-w-full space-y-2 break-words text-slate-800 ${className}`}>
      {blocks.map((block, idx) => {
        const key = `md-${idx}`;
        if (block.kind === "code") {
          return <CodeBlockView key={key} language={block.language} code={block.code} />;
        }
        if (block.kind === "heading") {
          const sizeClass =
            block.level === 1
              ? "text-base font-bold text-slate-900"
              : block.level === 2
                ? "text-sm font-bold text-slate-900"
                : "text-sm font-semibold text-slate-900";
          return (
            <p key={key} className={sizeClass}>
              {renderInline(block.text, key)}
            </p>
          );
        }
        if (block.kind === "quote") {
          return (
            <blockquote
              key={key}
              className="border-l-2 border-slate-300 pl-3 text-xs leading-5 text-slate-600"
            >
              {block.lines.map((ln, lIdx) => (
                <p key={`${key}-q-${lIdx}`}>{renderInline(ln, `${key}-q-${lIdx}`)}</p>
              ))}
            </blockquote>
          );
        }
        if (block.kind === "ul") {
          return (
            <ul key={key} className="list-disc space-y-1 pl-5">
              {block.items.map((item, itemIdx) => (
                <li key={`${key}-ul-${itemIdx}`}>{renderInline(item, `${key}-ul-${itemIdx}`)}</li>
              ))}
            </ul>
          );
        }
        if (block.kind === "ol") {
          return (
            <ol key={key} className="list-decimal space-y-1 pl-5">
              {block.items.map((item, itemIdx) => (
                <li key={`${key}-ol-${itemIdx}`}>{renderInline(item, `${key}-ol-${itemIdx}`)}</li>
              ))}
            </ol>
          );
        }
        return (
          <p key={key} className="leading-6">
            {block.lines.map((ln, lIdx) => (
              <Fragment key={`${key}-p-${lIdx}`}>
                {lIdx > 0 && <br />}
                {renderInline(ln, `${key}-p-${lIdx}`)}
              </Fragment>
            ))}
          </p>
        );
      })}
    </div>
  );
}
