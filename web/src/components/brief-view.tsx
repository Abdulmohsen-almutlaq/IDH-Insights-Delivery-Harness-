import { useState } from "react"
import { Check, Copy, FileText } from "lucide-react"
import ReactMarkdown from "react-markdown"
import remarkGfm from "remark-gfm"

import { cn } from "@/lib/utils"

/**
 * The brief is the product — the thing a decision-maker actually receives.
 *
 * Three UX choices worth stating, because each is deliberate:
 *
 * 1. **Measure over width.** Prose is capped near 68 characters. Long lines
 *    are the single most common readability failure in an app that otherwise
 *    stretches to the viewport, and this document is meant to be *read*, not
 *    scanned like a table.
 *
 * 2. **Provenance is demoted, not hidden.** Everything after the final `---`
 *    is run id, hashes and script counts — it must stay verifiable, but it is
 *    not prose and should not compete with the finding for attention.
 *
 * 3. **Source stays one click away.** The rendered view is easier to read; the
 *    raw text is what actually ships to Slack. When a brief reads badly in
 *    Slack you need to see exactly what was sent, not a nicer version.
 */
export function BriefView({ markdown }: { markdown: string }) {
  const [mode, setMode] = useState<"rendered" | "source">("rendered")
  const [copied, setCopied] = useState(false)

  const copy = async () => {
    await navigator.clipboard.writeText(markdown)
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  // Split the provenance footer off the body. The brief always ends with a
  // `---` rule followed by run metadata.
  const cut = markdown.lastIndexOf("\n---\n")
  const body = cut > 0 ? markdown.slice(0, cut) : markdown
  const provenance = cut > 0 ? markdown.slice(cut + 5).trim() : ""

  return (
    <div className="overflow-hidden rounded-xl bg-card ring-1 ring-foreground/10">
      <div className="flex items-center gap-3 border-b bg-muted/30 px-4 py-2.5">
        <FileText className="size-4 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium leading-none">Brief</p>
          <p className="mt-0.5 text-xs text-muted-foreground">
            Exactly what is delivered — currently to console and file
          </p>
        </div>

        <div
          role="tablist"
          aria-label="Brief display mode"
          className="flex rounded-md border bg-background p-0.5"
        >
          {(["rendered", "source"] as const).map((m) => (
            <button
              key={m}
              role="tab"
              aria-selected={mode === m}
              onClick={() => setMode(m)}
              className={cn(
                "rounded px-2.5 py-1 text-xs capitalize transition-colors",
                mode === m
                  ? "bg-secondary font-medium text-secondary-foreground"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {m}
            </button>
          ))}
        </div>

        <button
          onClick={copy}
          className="inline-flex items-center gap-1.5 rounded-md border bg-background px-2.5 py-1 text-xs transition-colors hover:bg-accent"
          aria-label="Copy brief to clipboard"
        >
          {copied ? (
            <>
              <Check className="size-3 text-emerald-600" aria-hidden /> Copied
            </>
          ) : (
            <>
              <Copy className="size-3" aria-hidden /> Copy
            </>
          )}
        </button>
      </div>

      {mode === "source" ? (
        <pre className="overflow-x-auto p-5 text-xs leading-relaxed text-muted-foreground">
          {markdown}
        </pre>
      ) : (
        <article className="px-6 py-7">
          <div className="max-w-[68ch] [&>*:first-child]:mt-0">
            <ReactMarkdown remarkPlugins={[remarkGfm]} components={MD}>
              {body}
            </ReactMarkdown>
          </div>

          {provenance && (
            <div className="mt-8 border-t pt-4">
              <p className="mb-2 text-[10px] font-medium uppercase tracking-wider text-muted-foreground">
                Provenance
              </p>
              <div className="space-y-0.5 font-mono text-[11px] leading-relaxed text-muted-foreground">
                {provenance.split("\n").map((line, i) => (
                  <p key={i}>{line.replace(/`/g, "")}</p>
                ))}
              </div>
            </div>
          )}
        </article>
      )}
    </div>
  )
}

/**
 * Typography mapped to what the brief's markup *means*, not to generic
 * heading levels: `##` is a finding headline, `- **Where.**` is a labelled
 * fact, and a table only appears when findings were withheld.
 */
const MD = {
  h1: ({ children }: { children?: React.ReactNode }) => (
    <p className="mb-6 font-mono text-xs uppercase tracking-wider text-muted-foreground">
      {children}
    </p>
  ),
  h2: ({ children }: { children?: React.ReactNode }) => (
    <h2 className="mt-8 mb-3 text-balance text-xl font-semibold leading-snug tracking-tight">
      {children}
    </h2>
  ),
  h3: ({ children }: { children?: React.ReactNode }) => (
    <h3 className="mt-6 mb-2 font-semibold">{children}</h3>
  ),
  p: ({ children }: { children?: React.ReactNode }) => (
    <p className="mb-4 leading-7 text-foreground/90">{children}</p>
  ),
  ul: ({ children }: { children?: React.ReactNode }) => (
    <ul className="mb-5 space-y-2">{children}</ul>
  ),
  li: ({ children }: { children?: React.ReactNode }) => (
    <li className="leading-7 text-foreground/90">{children}</li>
  ),
  strong: ({ children }: { children?: React.ReactNode }) => (
    <strong className="font-semibold text-foreground">{children}</strong>
  ),
  code: ({ children }: { children?: React.ReactNode }) => (
    <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[0.85em]">{children}</code>
  ),
  hr: () => <hr className="my-8 border-border" />,
  table: ({ children }: { children?: React.ReactNode }) => (
    <div className="mb-5 overflow-x-auto rounded-md border">
      <table className="w-full text-sm">{children}</table>
    </div>
  ),
  th: ({ children }: { children?: React.ReactNode }) => (
    <th className="border-b bg-muted/40 px-3 py-2 text-left text-xs font-medium uppercase tracking-wide text-muted-foreground">
      {children}
    </th>
  ),
  td: ({ children }: { children?: React.ReactNode }) => (
    <td className="border-b px-3 py-2 align-top last:border-0">{children}</td>
  ),
  blockquote: ({ children }: { children?: React.ReactNode }) => (
    <blockquote className="mb-4 border-l-2 pl-4 italic text-muted-foreground">
      {children}
    </blockquote>
  ),
}
