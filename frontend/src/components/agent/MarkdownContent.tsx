import { Check, CheckSquare, Copy, Square } from "lucide-react";
import { isValidElement, useState, type ReactNode } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { copyTextSafely } from "@/lib/domain";

interface MarkdownContentProps {
  content: string;
}

function extractText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return extractText(node.props.children);
  }
  return "";
}

function CodeBlock({ children }: { children?: ReactNode }) {
  const [copied, setCopied] = useState(false);

  let language = "";
  let codeText = "";
  if (isValidElement<{ className?: string; children?: ReactNode }>(children)) {
    const cls = children.props.className || "";
    const match = cls.match(/language-([\w-]+)/);
    if (match) language = match[1];
    codeText = extractText(children.props.children).replace(/\n$/, "");
  } else {
    codeText = extractText(children).replace(/\n$/, "");
  }

  const handleCopy = async () => {
    const ok = await copyTextSafely(codeText);
    if (!ok) return;
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div className="my-2.5 overflow-hidden rounded-[var(--md-sys-shape-corner-md)] border border-border/70 bg-[var(--md-sys-color-surface-container-low)]">
      <div className="flex items-center justify-between gap-2 border-b border-border/50 px-3 py-1.5 text-[11px] text-[var(--md-sys-color-on-surface-variant)]">
        <span className="font-mono uppercase tracking-wide">{language || "代码"}</span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium text-[var(--md-sys-color-on-surface-variant)] transition-colors hover:bg-black/[0.05] hover:text-[var(--md-sys-color-on-surface)]"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-[var(--md-sys-color-tertiary)]" aria-hidden="true" />
              <span>已复制</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" aria-hidden="true" />
              <span>复制</span>
            </>
          )}
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-xs leading-relaxed text-[var(--md-sys-color-on-surface)]">
        {children}
      </pre>
    </div>
  );
}

function isSafeHref(href?: string): boolean {
  if (!href) return false;
  const trimmed = href.trim().toLowerCase();
  return (
    trimmed.startsWith("http://") ||
    trimmed.startsWith("https://") ||
    trimmed.startsWith("mailto:") ||
    trimmed.startsWith("/") ||
    trimmed.startsWith("#")
  );
}

const markdownComponents: Components = {
  h1: ({ children }) => (
    <h1 className="mt-4 mb-1.5 first:mt-0 text-base font-bold text-[var(--md-sys-color-on-surface)]">
      {children}
    </h1>
  ),
  h2: ({ children }) => (
    <h2 className="mt-3.5 mb-1.5 first:mt-0 text-[15px] font-semibold text-[var(--md-sys-color-on-surface)]">
      {children}
    </h2>
  ),
  h3: ({ children }) => (
    <h3 className="mt-3 mb-1 first:mt-0 text-sm font-semibold text-[var(--md-sys-color-on-surface)]">
      {children}
    </h3>
  ),
  h4: ({ children }) => (
    <h4 className="mt-2.5 mb-1 first:mt-0 text-sm font-medium text-[var(--md-sys-color-on-surface)]">
      {children}
    </h4>
  ),
  p: ({ children }) => (
    <p className="my-1.5 first:mt-0 last:mb-0 leading-relaxed break-words">
      {children}
    </p>
  ),
  ul: ({ children, className }) => (
    <ul
      className={
        className?.includes("contains-task-list")
          ? "my-1.5 space-y-1 pl-0 list-none"
          : "my-1.5 list-disc space-y-1 pl-5"
      }
    >
      {children}
    </ul>
  ),
  ol: ({ children }) => (
    <ol className="my-1.5 list-decimal space-y-1 pl-5">{children}</ol>
  ),
  li: ({ children, className }) => (
    <li
      className={
        className?.includes("task-list-item")
          ? "flex items-start gap-2 leading-relaxed"
          : "leading-relaxed"
      }
    >
      {children}
    </li>
  ),
  input: ({ checked }) =>
    checked ? (
      <CheckSquare
        className="mt-0.5 h-4 w-4 shrink-0 text-[var(--md-sys-color-primary)]"
        aria-label="已完成"
      />
    ) : (
      <Square
        className="mt-0.5 h-4 w-4 shrink-0 text-[var(--md-sys-color-outline)]"
        aria-label="未完成"
      />
    ),
  blockquote: ({ children }) => (
    <blockquote className="my-2 border-l-2 border-[var(--md-sys-color-primary)] pl-3 py-0.5 text-[var(--md-sys-color-on-surface-variant)]">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-3 border-t border-border/60" />,
  strong: ({ children }) => (
    <strong className="font-semibold text-[var(--md-sys-color-on-surface)]">
      {children}
    </strong>
  ),
  del: ({ children }) => <del className="line-through opacity-70">{children}</del>,
  a: ({ href, children }) =>
    isSafeHref(href) ? (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="font-medium text-[var(--md-sys-color-primary)] underline decoration-primary/35 underline-offset-2 hover:decoration-primary"
      >
        {children}
      </a>
    ) : (
      <span>{children}</span>
    ),
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  code: ({ className, children, ...props }) => (
    <code
      className={`rounded-md bg-[var(--md-sys-color-surface-container)] px-1.5 py-0.5 font-mono text-[12.5px] text-[var(--md-sys-color-on-surface)] [pre_&]:rounded-none [pre_&]:bg-transparent [pre_&]:p-0 [pre_&]:text-xs ${className ?? ""}`}
      {...props}
    >
      {children}
    </code>
  ),
  table: ({ children }) => (
    <div className="my-2.5 overflow-x-auto rounded-[var(--md-sys-shape-corner-md)] border border-border/70 bg-[var(--md-sys-color-surface-container-lowest)]">
      <table className="w-full border-collapse text-left text-xs">{children}</table>
    </div>
  ),
  thead: ({ children }) => (
    <thead className="bg-[var(--md-sys-color-surface-container-low)] text-[var(--md-sys-color-on-surface-variant)]">
      {children}
    </thead>
  ),
  tbody: ({ children }) => (
    <tbody className="[&>tr:last-child>td]:border-b-0">{children}</tbody>
  ),
  tr: ({ children }) => <tr className="hover:bg-surface-low/50">{children}</tr>,
  th: ({ children }) => (
    <th className="border-b border-border/70 px-3 py-2 font-semibold whitespace-nowrap">
      {children}
    </th>
  ),
  td: ({ children }) => (
    <td className="border-b border-border/45 px-3 py-2 align-top text-[var(--md-sys-color-on-surface)]">
      {children}
    </td>
  ),
};

export function MarkdownContent({ content }: MarkdownContentProps) {
  return (
    <div className="text-sm text-[var(--md-sys-color-on-surface)]">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
        {content}
      </ReactMarkdown>
    </div>
  );
}
