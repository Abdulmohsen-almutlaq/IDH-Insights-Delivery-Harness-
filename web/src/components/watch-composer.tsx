import { AlertTriangle, Ban, CheckCircle2, Loader2, Sparkles, Terminal } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import type { CatalogOverview, Job } from "@/lib/api"
import { api } from "@/lib/api"
import { CommandHint } from "@/components/command-hint"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"

/**
 * Where a question becomes a watch.
 *
 * Submits to the one write endpoint the API exposes, which is off unless the
 * server was started with AID_ENABLE_AUTHORING=1. When it is off this falls back
 * to showing the command, so the page is never a dead end — the work is the same
 * work either way, only the thing running it changes.
 *
 * Authoring takes minutes, so the request returns a job id immediately and this
 * polls. The stage label is coarse on purpose: the work is two model calls of
 * unpredictable length, and a progress bar that stalls at 80% is worse than a
 * label saying which call is in flight.
 */

const POLL_MS = 2000
const ID_RE = /^[a-z][a-z0-9_]*$/

/** POSIX single-quoting: close, escape, reopen. Safe for any byte. */
function shellQuote(value: string): string {
  return `'${value.replaceAll("'", `'\\''`)}'`
}

/** PowerShell single-quoting: doubling is the only escape inside '...'. */
function powershellQuote(value: string): string {
  return `'${value.replaceAll("'", "''")}'`
}

export function WatchComposer({
  catalog,
  onDrafted,
}: {
  catalog: CatalogOverview | null
  onDrafted?: () => void
}) {
  const [question, setQuestion] = useState("")
  const [watchId, setWatchId] = useState("")
  const [shell, setShell] = useState<"posix" | "powershell">("powershell")
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const notified = useRef(false)

  const trimmed = question.trim()
  const idInvalid = watchId.length > 0 && !ID_RE.test(watchId)
  const busy = job?.state === "running"

  useEffect(() => {
    api
      .health()
      .then((h) => setEnabled(h.authoring_enabled))
      .catch(() => setEnabled(false))
  }, [])

  // Poll while a job is in flight. Cleared on unmount so navigating away does
  // not leave a timer calling into a dead component.
  useEffect(() => {
    if (!job || job.state !== "running") return
    const timer = setInterval(() => {
      api
        .job(job.id)
        .then(setJob)
        .catch((e: Error) => {
          setSubmitError(e.message)
          setJob((j) => (j ? { ...j, state: "failed", error: e.message } : j))
        })
    }, POLL_MS)
    return () => clearInterval(timer)
  }, [job])

  // Refresh the dashboard exactly once when a draft lands, so the review queue
  // below shows it without the operator wondering whether to reload.
  useEffect(() => {
    if (job?.state === "done" && job.result?.ok && !notified.current) {
      notified.current = true
      onDrafted?.()
    }
  }, [job, onDrafted])

  const quote = shell === "posix" ? shellQuote : powershellQuote
  const command = trimmed
    ? ["aid watch new", quote(trimmed), ...(watchId && !idInvalid ? ["--id", watchId] : [])].join(" ")
    : ""

  async function submit() {
    setSubmitError(null)
    notified.current = false
    try {
      setJob(await api.authorWatch(trimmed, watchId && !idInvalid ? watchId : undefined))
    } catch (e) {
      setSubmitError((e as Error).message)
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-2">
          <Sparkles className="size-4 text-muted-foreground" aria-hidden />
          <CardTitle className="text-sm">New watch</CardTitle>
        </div>
        <p className="text-xs text-muted-foreground">
          Describe what you want monitored. Two model calls follow: one picks the tables, one drafts
          the watch. The result lands in the review queue below — it cannot run until you promote it.
        </p>
      </CardHeader>

      <CardContent className="space-y-4">
        <div className="space-y-1.5">
          <label htmlFor="watch-question" className="text-xs font-medium">
            What should be watched?
          </label>
          <textarea
            id="watch-question"
            rows={3}
            value={question}
            disabled={busy}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="track delivered revenue by customer state month over month"
            className="w-full resize-y rounded-md border bg-background px-3 py-2 text-sm outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
          />
          <p className="text-xs text-muted-foreground">
            A watch answers <em>&ldquo;did this measure move, broken down by that dimension?&rdquo;</em>{" "}
            Ask for a forecast or something the data does not hold and it will decline rather than
            monitor something adjacent.
          </p>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-1.5">
            <label htmlFor="watch-id" className="text-xs font-medium">
              Watch id <span className="text-muted-foreground">(optional)</span>
            </label>
            <input
              id="watch-id"
              value={watchId}
              disabled={busy}
              onChange={(e) => setWatchId(e.target.value)}
              placeholder="leave blank to let the model name it"
              aria-invalid={idInvalid}
              className="w-full rounded-md border bg-background px-3 py-1.5 font-mono text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60 aria-[invalid=true]:border-red-500"
            />
            {idInvalid && (
              <p className="text-xs text-red-600 dark:text-red-400">
                Lowercase letters, digits and underscores, starting with a letter — it becomes a
                filename and a run directory name.
              </p>
            )}
          </div>

          {!enabled && (
            <div className="space-y-1.5">
              <span className="text-xs font-medium">Shell</span>
              <div className="flex gap-1">
                {(["powershell", "posix"] as const).map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => setShell(s)}
                    className={`rounded-md border px-2.5 py-1 text-xs transition-colors ${
                      shell === s
                        ? "bg-secondary font-medium text-secondary-foreground"
                        : "text-muted-foreground hover:bg-muted"
                    }`}
                  >
                    {s === "powershell" ? "PowerShell" : "bash / zsh"}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        {enabled ? (
          <div className="space-y-3">
            <Button onClick={submit} disabled={busy || trimmed.length < 10 || idInvalid}>
              {busy && <Loader2 className="mr-2 size-4 animate-spin" />}
              {busy ? "Authoring…" : "Draft this watch"}
            </Button>
            {trimmed.length > 0 && trimmed.length < 10 && (
              <p className="text-xs text-muted-foreground">
                A little more detail — the question is what the analysis agent receives verbatim.
              </p>
            )}
            {submitError && (
              <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5 text-xs">
                {submitError}
              </p>
            )}
            <JobStatus job={job} />
          </div>
        ) : (
          <div className="space-y-2">
            <div className="flex items-start gap-2 rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground">
              <Terminal className="mt-0.5 size-3.5 shrink-0" aria-hidden />
              <p>
                Authoring from the browser is off. Start the API with{" "}
                <code className="rounded bg-muted px-1">AID_ENABLE_AUTHORING=1</code> to enable it,
                or run the command below.
              </p>
            </div>
            {command ? (
              <CommandHint command={command} label="Run this:" />
            ) : (
              <p className="rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground">
                The command appears here as you type.
              </p>
            )}
          </div>
        )}

        {catalog && (
          <div className="space-y-1 border-t pt-3 text-xs text-muted-foreground">
            <p>
              <span className="font-medium text-foreground">
                {catalog.documented.length} table(s)
              </span>{" "}
              searchable: {catalog.documented.join(", ") || "none"}
            </p>
            {catalog.blocked.length > 0 && (
              <p>
                {catalog.blocked.length} blocked — no declared grain, so retrieval cannot use them:{" "}
                {catalog.blocked.join(", ")}
              </p>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}

/* -------------------------------------------------------------------------- */

function JobStatus({ job }: { job: Job | null }) {
  if (!job) return null

  if (job.state === "running") {
    return (
      <div className="flex items-center gap-2 rounded-md border px-3 py-2 text-xs">
        <Loader2 className="size-3.5 animate-spin text-muted-foreground" aria-hidden />
        <span className="font-medium">{job.stage}</span>
        <span className="text-muted-foreground">
          — two model calls, usually a few minutes. You can leave this page; the draft is written
          either way.
        </span>
      </div>
    )
  }

  if (job.state === "failed") {
    return (
      <div className="flex items-start gap-2 rounded-md border border-red-500/40 bg-red-500/5 px-3 py-2 text-xs">
        <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-red-600 dark:text-red-400" />
        <div>
          <p className="font-medium">Authoring failed</p>
          <p className="text-muted-foreground">{job.error}</p>
        </div>
      </div>
    )
  }

  const result = job.result
  if (!result) return null

  // A refusal is a correct answer, not an error. Rendering it as a failure
  // would teach the operator to rephrase until the model stops objecting —
  // which is exactly the behaviour the refusal exists to prevent.
  if (result.refused) {
    return (
      <div className="space-y-1.5 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs">
        <div className="flex items-center gap-2">
          <Ban className="size-3.5 text-amber-600 dark:text-amber-400" aria-hidden />
          <p className="font-medium">Declined — no watch written</p>
        </div>
        <p>{result.reason}</p>
        <p className="text-muted-foreground">
          A watch monitoring something adjacent to what you asked would be worse than none.
        </p>
      </div>
    )
  }

  if (!result.ok) {
    return (
      <div className="space-y-1.5 rounded-md border border-red-500/40 bg-red-500/5 px-3 py-2 text-xs">
        <p className="font-medium">
          The gate rejected the draft after {result.attempts} attempt(s) — nothing was written
        </p>
        {result.errors?.map((d, i) => (
          <p key={i}>
            <span className="font-mono text-[10px] uppercase text-muted-foreground">{d.rule}</span>{" "}
            {d.message}
          </p>
        ))}
      </div>
    )
  }

  return (
    <div className="space-y-1.5 rounded-md border border-emerald-500/40 bg-emerald-500/5 px-3 py-2 text-xs">
      <div className="flex items-center gap-2">
        <CheckCircle2 className="size-3.5 text-emerald-600 dark:text-emerald-400" aria-hidden />
        <p className="font-medium">
          Drafted <code className="font-mono">{result.draft_id}</code> in {result.attempts}{" "}
          attempt(s)
        </p>
      </div>
      {result.tables && result.tables.length > 0 && (
        <p className="text-muted-foreground">Tables: {result.tables.join(", ")}</p>
      )}
      <p className="text-muted-foreground">
        It is in the review queue below and cannot run until you promote it.
      </p>
    </div>
  )
}
