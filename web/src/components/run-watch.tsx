import { AlertTriangle, ArrowRight, Ban, Loader2, Play } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Link } from "react-router-dom"

import type { Job, Runnable } from "@/lib/api"
import { ApiError, api } from "@/lib/api"
import { StatusBadge } from "@/components/status-badge"
import { Button } from "@/components/ui/button"

/**
 * Starting a run from the browser.
 *
 * The most expensive button in this app: several paid model calls, code
 * executed in a sandbox, a view materialised in Postgres, minutes of wall time.
 * Three things follow from that.
 *
 * **It asks first.** Not a modal — an inline second click that states what the
 * run will do. An accidental click on a button that quietly spends money is a
 * bad afternoon, and the confirm step costs one gesture.
 *
 * **It refuses early.** The server preflights lint and Docker before anything
 * starts, and the reasons are shown here rather than surfacing as a failure
 * four minutes in with the planning calls already paid for.
 *
 * **It says what is happening.** Coarse stage labels from the graph's own
 * nodes, not a progress bar — the work is model calls of unpredictable length,
 * and a bar stalling at 80% tells you less than "answering the question".
 */
export function RunWatch({ watchId, enabled }: { watchId: string; enabled: boolean }) {
  const [state, setState] = useState<Runnable | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [starting, setStarting] = useState(false)
  const timer = useRef<number | null>(null)

  useEffect(() => {
    api
      .runnable(watchId)
      .then(setState)
      .catch(() => setState(null))
  }, [watchId])

  // Poll only while a job of ours is live, and stop the moment it is not.
  useEffect(() => {
    if (!job || job.state !== "running") return
    timer.current = window.setInterval(async () => {
      try {
        const next = await api.job(job.id)
        setJob(next)
        if (next.state !== "running") {
          api.runnable(watchId).then(setState).catch(() => {})
        }
      } catch {
        // A poll that fails is not a failed run — the run is on the server. Let
        // the next tick try again rather than reporting a false failure.
      }
    }, 2000)
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
  }, [job, watchId])

  async function start(scripted: boolean) {
    setStarting(true)
    setError(null)
    setConfirming(false)
    try {
      setJob(await api.runWatch(watchId, scripted))
    } catch (e) {
      if (e instanceof ApiError && e.refusal) {
        setError(e.refusal.errors.map((d) => d.message).join(" · "))
      } else {
        setError((e as Error).message)
      }
    } finally {
      setStarting(false)
    }
  }

  if (job) return <JobPanel job={job} onDismiss={() => setJob(null)} />

  const blocked = state?.problems ?? []
  const busy = state?.busy_with ?? null

  return (
    <div className="space-y-2 border-t pt-3">
      {blocked.length > 0 ? (
        <div className="space-y-1 rounded-md border border-amber-500/40 bg-amber-500/5 px-2.5 py-2 text-xs">
          <p className="flex items-center gap-1.5 font-medium">
            <Ban className="size-3.5 text-amber-600 dark:text-amber-400" />
            Not runnable — nothing would be charged
          </p>
          {blocked.map((p, i) => (
            <p key={i} className="leading-snug text-muted-foreground">
              {p}
            </p>
          ))}
        </div>
      ) : busy ? (
        <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="size-3.5 animate-spin" />
          Another job is running ({busy.stage}). One at a time, so a double-click cannot
          double-charge.
        </p>
      ) : confirming ? (
        <div className="space-y-2 rounded-md border border-amber-500/40 bg-amber-500/5 px-2.5 py-2 text-xs">
          <p className="flex items-center gap-1.5 font-medium">
            <AlertTriangle className="size-3.5 text-amber-600 dark:text-amber-400" />
            This spends real money
          </p>
          <p className="leading-snug text-muted-foreground">
            Several model calls, code executed in the sandbox, and a few minutes. It cannot be
            cancelled once started.
          </p>
          <div className="flex flex-wrap gap-1.5">
            <Button size="sm" className="h-7 text-xs" onClick={() => start(false)} disabled={starting}>
              {starting && <Loader2 className="mr-1 size-3 animate-spin" />}
              Run it
            </Button>
            <Button
              size="sm"
              variant="secondary"
              className="h-7 text-xs"
              onClick={() => start(true)}
              disabled={starting}
              title="Replays canned responses. No provider is called and nothing is charged — only works for watches that have fixtures."
            >
              Dry run — no cost
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="h-7 text-xs"
              onClick={() => setConfirming(false)}
            >
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            className="h-7 text-xs"
            disabled={!enabled}
            onClick={() => setConfirming(true)}
          >
            <Play className="mr-1 size-3" />
            Run now
          </Button>
          {!enabled && (
            <span className="text-xs text-muted-foreground">
              read-only — start the API with{" "}
              <code className="rounded bg-muted px-1">AID_ENABLE_AUTHORING=1</code>
            </span>
          )}
          {enabled && (
            <span className="text-xs text-muted-foreground">
              There is no scheduler — a watch runs only when somebody asks.
            </span>
          )}
        </div>
      )}

      {error && (
        <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5 text-xs">
          {error}
        </p>
      )}
    </div>
  )
}

/* -------------------------------------------------------------------------- */

function JobPanel({ job, onDismiss }: { job: Job; onDismiss: () => void }) {
  if (job.state === "running") {
    return (
      <div className="space-y-1 border-t pt-3">
        <p className="flex items-center gap-2 text-xs">
          <Loader2 className="size-3.5 animate-spin" />
          <span className="font-medium">{job.stage}</span>
        </p>
        <p className="text-[11px] text-muted-foreground">
          Started {job.started_at.slice(11, 16)} UTC. Safe to navigate away — the run continues on
          the server.
        </p>
      </div>
    )
  }

  if (job.state === "failed") {
    return (
      <div className="space-y-1.5 border-t pt-3">
        <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-2 text-xs">
          <span className="font-medium">The run failed.</span> {job.error}
        </p>
        <Button size="sm" variant="ghost" className="h-6 text-xs" onClick={onDismiss}>
          Dismiss
        </Button>
      </div>
    )
  }

  const result = job.result
  const runId = result?.run_id
  const failures = result?.invariant_failures ?? 0

  return (
    <div className="space-y-1.5 border-t pt-3 text-xs">
      <p className="flex flex-wrap items-center gap-1.5">
        {/* The outcome, not just "finished". A run that ran out of iterations
            and a run that found nothing both end without a finding, and they
            mean opposite things — StatusBadge is what keeps them apart. */}
        {result?.status ? <StatusBadge status={result.status} /> : <span>Finished</span>}
        {result?.scripted && (
          <span className="rounded border px-1 text-[10px] uppercase text-muted-foreground">
            dry run
          </span>
        )}
        <span className="text-muted-foreground">
          {result?.findings ?? 0} finding(s) · {result?.scripts ?? 0} script(s)
          {failures > 0 && (
            <span className="text-amber-600 dark:text-amber-400">
              {" "}
              · {failures} invariant failure(s)
            </span>
          )}
        </span>
      </p>
      {result?.aborted_reason && (
        <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5">
          Aborted: {result.aborted_reason}
        </p>
      )}
      <div className="flex items-center gap-2">
        {runId && (
          <Link
            to={`/runs/${encodeURIComponent(runId)}`}
            className="inline-flex items-center gap-1 underline underline-offset-2 hover:text-foreground"
          >
            Open the brief
            <ArrowRight className="size-3" />
          </Link>
        )}
        <Button size="sm" variant="ghost" className="h-6 text-xs" onClick={onDismiss}>
          Dismiss
        </Button>
      </div>
    </div>
  )
}
