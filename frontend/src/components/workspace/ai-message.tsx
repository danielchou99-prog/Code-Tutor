"use client";

import { memo, useEffect, useRef, useState } from "react";
import ReactMarkdown, { type Components, type ExtraProps } from "react-markdown";
import remarkGfm from "remark-gfm";

import { useLanguage } from "@/lib/language-context";

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // The Clipboard API is missing on plain HTTP and can be refused by the browser.
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    return copied;
  }
}

function CodeBlock({ node }: ExtraProps) {
  const { t } = useLanguage();
  const [status, setStatus] = useState<"idle" | "copied" | "failed">("idle");
  const resetRef = useRef<number | null>(null);
  const codeNode = node?.children.find((child) => child.type === "element" && child.tagName === "code");
  const element = codeNode?.type === "element" ? codeNode : null;
  const code = (element?.children.map((child) => (child.type === "text" ? child.value : "")).join("") ?? "").replace(/\n$/, "");
  const classNames = element?.properties.className;
  const language = Array.isArray(classNames)
    ? classNames.map(String).find((name) => name.startsWith("language-"))?.slice("language-".length)
    : undefined;

  useEffect(() => () => {
    if (resetRef.current !== null) window.clearTimeout(resetRef.current);
  }, []);

  const copy = async () => {
    setStatus((await copyText(code)) ? "copied" : "failed");
    if (resetRef.current !== null) window.clearTimeout(resetRef.current);
    resetRef.current = window.setTimeout(() => setStatus("idle"), 2000);
  };

  return (
    <div className="my-2 overflow-hidden rounded-lg border border-white/10 bg-white/[0.03]">
      <div className="flex items-center justify-between border-b border-white/10 px-2.5 py-1">
        <span className="font-mono text-[9px] uppercase tracking-wider text-slate-500">{language ?? "code"}</span>
        <button type="button" onClick={() => void copy()} className="rounded px-1.5 py-0.5 text-[10px] font-semibold text-cyan-300 hover:bg-cyan-400/10">
          {status === "copied" ? t("copied") : status === "failed" ? t("copyFailed") : t("copyCode")}
        </button>
      </div>
      <pre className="overflow-x-auto p-2.5 font-mono text-[11px] leading-[1.55] text-slate-200"><code>{code}</code></pre>
    </div>
  );
}

// AI output is untrusted: images are dropped and links are shown as text, so a
// reply cannot load remote resources or send the learner somewhere by one click.
const components: Components = {
  pre: CodeBlock,
  code: ({ children }) => <code className="rounded bg-white/[0.06] px-1 py-px font-mono text-[11px] text-slate-200">{children}</code>,
  a: ({ children, href }) => <span>{children}{href && href !== String(children) ? ` (${href})` : ""}</span>,
  p: ({ children }) => <p className="my-1.5">{children}</p>,
  ul: ({ children }) => <ul className="my-1.5 list-disc pl-4">{children}</ul>,
  ol: ({ children, start }) => <ol start={start} className="my-1.5 list-decimal pl-4">{children}</ol>,
  h1: ({ children }) => <p className="mb-1 mt-3 text-[13px] font-bold text-slate-200">{children}</p>,
  h2: ({ children }) => <p className="mb-1 mt-3 text-[13px] font-bold text-slate-200">{children}</p>,
  h3: ({ children }) => <p className="mb-1 mt-2.5 font-bold text-slate-200">{children}</p>,
  h4: ({ children }) => <p className="mb-1 mt-2 font-semibold text-slate-200">{children}</p>,
  strong: ({ children }) => <strong className="font-semibold text-slate-200">{children}</strong>,
  blockquote: ({ children }) => <blockquote className="my-1.5 border-l-2 border-white/15 pl-2 text-slate-400">{children}</blockquote>,
  table: ({ children }) => <div className="my-2 overflow-x-auto"><table className="w-full border-collapse text-[11px]">{children}</table></div>,
  th: ({ children }) => <th className="border border-white/10 px-1.5 py-1 text-left font-semibold">{children}</th>,
  td: ({ children }) => <td className="border border-white/10 px-1.5 py-1 align-top">{children}</td>,
  hr: () => <hr className="my-2 border-white/10" />,
};

export const AiMessage = memo(function AiMessage({ content }: { content: string }) {
  return (
    <div className="min-w-0 break-words [&>:first-child]:mt-0 [&>:last-child]:mb-0">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components} disallowedElements={["img"]}>
        {content}
      </ReactMarkdown>
    </div>
  );
});
