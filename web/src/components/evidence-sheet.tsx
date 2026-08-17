import { useEffect, useState } from "react"
import { CheckCircle2, XCircle } from "lucide-react"

import { api, type ScriptDetail } from "@/lib/api"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Skeleton } from "@/components/ui/skeleton"

/**
 * The trust feature: a claim cites `script:003`, and this shows the code that
 * produced it, what it printed, and how long it ran. Everything a reader needs
 * to check the number themselves rather than take it on faith.
 */
export function EvidenceSheet({
  runId,
  scriptId,
  onClose,
}: {
  runId: string
  scriptId: string | null
  onClose: () => void
}) {
  const [detail, setDetail] = useState<ScriptDetail | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!scriptId) return
    setDetail(null)
    setError(null)
    api
      .script(runId, scriptId.replace("script:", ""))
      .then(setDetail)
      .catch((e: Error) => setError(e.message))
  }, [runId, scriptId])

  const ok = detail?.meta?.exit_code === 0

  return (
    <Sheet open={!!scriptId} onOpenChange={(open) => !open && onClose()}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-3xl">
        <SheetHeader className="border-b px-6 py-4">
          <SheetTitle className="flex items-center gap-2 font-mono text-base">
            {scriptId}
            {detail &&
              (ok ? (
                <CheckCircle2 className="size-4 text-emerald-600" aria-label="exited cleanly" />
              ) : (
                <XCircle className="size-4 text-rose-600" aria-label="failed" />
              ))}
          </SheetTitle>
          <SheetDescription>
            {detail ? (
              <>
                {String(detail.meta.purpose ?? "")}
                <span className="mt-1 block text-xs">
                  ran in {String(detail.meta.duration_s ?? "?")}s · image{" "}
                  <span className="font-mono">{String(detail.meta.image ?? "?")}</span> · no network
                </span>
              </>
            ) : (
              "Loading the evidence for this claim…"
            )}
          </SheetDescription>
        </SheetHeader>

        {error && <p className="p-6 text-sm text-destructive">{error}</p>}
        {!detail && !error && (
          <div className="space-y-3 p-6">
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-64 w-full" />
          </div>
        )}

        {detail && (
          <Tabs defaultValue="code" className="flex min-h-0 flex-1 flex-col">
            <TabsList className="mx-6 mt-4 w-fit">
              <TabsTrigger value="code">Code</TabsTrigger>
              <TabsTrigger value="stdout">Output</TabsTrigger>
              {detail.stderr.trim() && <TabsTrigger value="stderr">Errors</TabsTrigger>}
            </TabsList>

            <TabsContent value="code" className="min-h-0 flex-1 overflow-auto px-6 pb-6">
              <CodeBlock text={detail.code} numbered />
            </TabsContent>
            <TabsContent value="stdout" className="min-h-0 flex-1 overflow-auto px-6 pb-6">
              <CodeBlock text={detail.stdout || "(no output)"} highlight="AID_RESULT:" />
            </TabsContent>
            <TabsContent value="stderr" className="min-h-0 flex-1 overflow-auto px-6 pb-6">
              <CodeBlock text={detail.stderr} tone="error" />
            </TabsContent>
          </Tabs>
        )}
      </SheetContent>
    </Sheet>
  )
}

function CodeBlock({
  text,
  numbered = false,
  highlight,
  tone,
}: {
  text: string
  numbered?: boolean
  highlight?: string
  tone?: "error"
}) {
  const lines = text.replace(/\s+$/, "").split("\n")
  return (
    <pre
      className={`overflow-x-auto rounded-md border bg-muted/40 p-4 text-xs leading-relaxed ${
        tone === "error" ? "text-rose-700 dark:text-rose-400" : ""
      }`}
    >
      <code>
        {lines.map((line, i) => (
          <div
            key={i}
            className={
              highlight && line.startsWith(highlight)
                ? "-mx-1 rounded bg-emerald-500/10 px-1 font-medium text-emerald-700 dark:text-emerald-400"
                : undefined
            }
          >
            {numbered && (
              <span className="mr-4 inline-block w-6 select-none text-right text-muted-foreground/50">
                {i + 1}
              </span>
            )}
            {line || " "}
          </div>
        ))}
      </code>
    </pre>
  )
}
