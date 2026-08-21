/**
 * Setup — the first screen, and the only one that assumes you know nothing.
 *
 * The layout carries the meaning, so it is worth saying what it is doing.
 *
 * **One column, not the full width.** This is a linear task list, not a
 * dashboard. Prose set across 1280px is genuinely harder to read, and a reader
 * working down a list of steps needs a single obvious path, not a wide field to
 * scan.
 *
 * **Three weights, not five equal cards.** Equal emphasis on every step forces
 * the reader to work out where they are. So a finished step collapses to one
 * quiet line, the step you can do now is a full card with its explanation and
 * its button, and a step that is blocked sits between the two — visible, so the
 * shape of the whole job is legible, but not competing.
 *
 * **The explanation appears where it is needed.** Carrying the "why" on every
 * card is noise once a step is done; carrying it on the active one is the
 * difference between following instructions and understanding them.
 *
 * Two rules the page follows besides:
 *
 * - **A step is a button, not a command to copy.** A command in a UI goes stale
 *   the moment a flag changes. The one step with no button — the database — is
 *   the one that needs a credential, and it says so. The sandbox step earns its
 *   button only when something is actually buildable from where the API runs;
 *   in the compose deployment the API holds no Docker socket by design, so the
 *   server sends the reason instead and the button stays off.
 * - **Money is stated before it is spent.** Describe explores each table with
 *   probe queries and then describes it, so the cost is a bounded loop plus one
 *   call per table. The card states the ceiling before the click; the server
 *   computes it, so it cannot drift from the budget the loop is given.
 */
import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router-dom"
import {
  AlertTriangle,
  Check,
  Database,
  FlaskConical,
  Loader2,
  Lock,
  Play,
  ScrollText,
  Server,
  Sparkles,
} from "lucide-react"

import { api, ApiError } from "@/lib/api"
import type { Job, SetupStatus, SetupStep } from "@/lib/api"
import { Button } from "@/components/ui/button"
import { ErrorState, LoadingRows } from "@/components/states"
import { ModelForm } from "@/components/model-form"
import { useAsync } from "@/lib/hooks"
import { cn } from "@/lib/utils"

const ICONS: Record<SetupStep["id"], typeof Database> = {
  database: Database,
  sandbox: Server,
  model: Sparkles,
  catalog: ScrollText,
  semantics: FlaskConical,
  watch: Play,
}

/**
 * Why each step exists, in the operator's terms rather than the system's.
 *
 * Each one has to pass a test: **does it say something the title does not?**
 * "Describe what a row means" followed by "until it knows what one row means"
 * is a restatement, and a reader who has just read the title reads it twice and
 * learns nothing. So these carry the consequence — what breaks without the step
 * — and never the definition.
 *
 * Kept in the UI and not in the API on purpose: the endpoint's job is to report
 * state, and a sentence explaining a concept is not state. It never changes
 * between polls, so shipping it in every response would be noise.
 */
const WHY: Record<SetupStep["id"], string> = {
  database:
    "AID reads your tables. It never writes to them — that is enforced by the role you grant, not by anything here.",
  sandbox:
    "The model writes Python; it never computes a number itself. That Python runs in a locked-down container with no network access.",
  catalog:
    "Reads your schema and proves which joins multiply rows. Free, and safe to re-run whenever your schema changes.",
  semantics:
    "Join two tables at different grains and every money column silently doubles — successfully, with no error. A proven grain is what makes that impossible.",
  model:
    "The model writes the analysis code and the brief. Your key is encrypted before it touches disk and is never shown again.",
  watch:
    "Asked on a schedule, with a threshold under it, so a small wobble never reaches anyone.",
}

/**
 * Where a step's warning can be acted on.
 *
 * The API reports that drafts are waiting; it does not know this app's route
 * names, and should not. A warning with nowhere to go is a dead end, so the
 * destination is decided here.
 */
const DETAIL_LINK: Partial<Record<SetupStep["id"], { to: string; label: string }>> = {
  semantics: { to: "/admin", label: "Review drafts" },
}

export function SetupPage() {
  const { data, error, loading, reload } = useAsync<SetupStatus>(() => api.setup())
  const [job, setJob] = useState<Job | null>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const timer = useRef<number | null>(null)

  // Poll only while a job of ours is live, and stop the moment it is not.
  useEffect(() => {
    if (!job || job.state !== "running") return
    timer.current = window.setInterval(async () => {
      try {
        const next = await api.job(job.id)
        setJob(next)
        if (next.state !== "running") reload()
      } catch {
        // A failed poll is not a failed job — the work is on the server. Let
        // the next tick try again rather than reporting a false failure.
      }
    }, 2000)
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
  }, [job, reload])

  const start = useCallback(async (step: SetupStep) => {
    if (!step.action) return
    setFailed(null)
    try {
      // The server decides which endpoint a step's button calls; this page only
      // presses it. See `api.setupAction`.
      setJob(await api.setupAction(step.action.endpoint))
    } catch (e) {
      if (e instanceof ApiError && e.refusal) {
        setFailed(e.refusal.errors.map((d) => d.message).join(" · ") || e.refusal.message)
      } else {
        setFailed((e as Error).message)
      }
    }
  }, [])

  if (loading) return <LoadingRows rows={5} />
  if (error) return <ErrorState error={error} />
  if (!data) return null

  const done = data.steps.filter((s) => s.done).length
  const total = data.steps.length
  const complete = done === total

  return (
    // The narrow column is the design, not a default. See the module comment.
    <div className="mx-auto max-w-2xl space-y-8">
      <header className="space-y-3">
        <div className="space-y-1">
          <h1 className="text-2xl font-semibold tracking-tight">
            {complete ? "You're set up" : "Get set up"}
          </h1>
          <p className="text-sm leading-relaxed text-muted-foreground">
            {complete
              ? "Everything is connected. Ask a question on the Watches page."
              : `${total} things to connect, in order. Each one unlocks the next.`}
          </p>
        </div>
        <Progress done={done} total={total} />
      </header>

      {job ? <JobBanner job={job} onDismiss={() => setJob(null)} /> : null}
      {failed ? (
        <p className="rounded-lg border border-destructive/40 bg-destructive/5 px-3.5 py-2.5 text-sm">
          {failed}
        </p>
      ) : null}

      <ol className="space-y-2">
        {data.steps.map((step, i) => (
          <Step
            key={step.id}
            step={step}
            index={i + 1}
            active={data.next_step === step.id}
            busy={job?.state === "running"}
            onRun={() => start(step)}
            onSaved={reload}
          />
        ))}
      </ol>
    </div>
  )
}

/** Where you are, in one glance. A count alone makes you do the arithmetic. */
function Progress({ done, total }: { done: number; total: number }) {
  return (
    <div className="flex items-center gap-3">
      <div
        className="h-1 flex-1 overflow-hidden rounded-full bg-muted"
        role="progressbar"
        aria-valuenow={done}
        aria-valuemin={0}
        aria-valuemax={total}
      >
        <div
          className="h-full rounded-full bg-emerald-500 transition-[width] duration-500 ease-out"
          style={{ width: `${(done / total) * 100}%` }}
        />
      </div>
      <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
        {done} of {total}
      </span>
    </div>
  )
}

function Step({
  step,
  index,
  active,
  busy,
  onRun,
  onSaved,
}: {
  step: SetupStep
  index: number
  active: boolean
  busy: boolean
  onRun: () => void
  onSaved: () => void
}) {
  // Three weights, one component: collapsing a finished step and expanding the
  // active one is the same decision seen from two sides, and splitting it into
  // separate components is how the two drift apart.
  if (step.done) return <DoneRow step={step} />
  if (active)
    return <ActiveCard step={step} index={index} busy={busy} onRun={onRun} onSaved={onSaved} />
  return <BlockedRow step={step} index={index} />
}

/** Finished. One line, quiet, and no longer explaining itself. */
function DoneRow({ step }: { step: SetupStep }) {
  const Icon = ICONS[step.id]
  return (
    <li className="flex items-center gap-3 rounded-lg px-3.5 py-2.5 text-sm">
      <span className="flex size-5 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
        <Check className="size-3" strokeWidth={3} />
      </span>
      <Icon className="size-3.5 shrink-0 text-muted-foreground/60" aria-hidden />
      <span className="font-medium">{step.title}</span>
      <span className="ml-auto truncate pl-3 text-xs text-muted-foreground">{step.summary}</span>
    </li>
  )
}

/** The one thing to do now. The only card on the page carrying full weight. */
function ActiveCard({
  step,
  index,
  busy,
  onRun,
  onSaved,
}: {
  step: SetupStep
  index: number
  busy: boolean
  onRun: () => void
  onSaved: () => void
}) {
  const Icon = ICONS[step.id]
  const action = step.action

  return (
    <li className="rounded-xl bg-card p-5 shadow-sm ring-1 ring-primary/30">
      <div className="flex gap-4">
        <span className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-full bg-primary text-[11px] font-semibold text-primary-foreground">
          {index}
        </span>

        <div className="min-w-0 flex-1 space-y-3">
          <div className="space-y-1.5">
            <h2 className="flex items-center gap-2 text-base font-semibold">
              <Icon className="size-4 text-muted-foreground" aria-hidden />
              {step.title}
            </h2>
            <p className="text-sm leading-relaxed text-muted-foreground">{WHY[step.id]}</p>
          </div>

          <p className="text-sm font-medium">{step.summary}</p>

          {step.detail ? (
            <div className="flex items-start gap-2 rounded-lg bg-amber-500/5 px-3 py-2.5 text-xs leading-relaxed ring-1 ring-amber-500/40">
              <AlertTriangle
                className="mt-px size-3.5 shrink-0 text-amber-600 dark:text-amber-400"
                aria-hidden
              />
              <p>
                {step.detail}
                {DETAIL_LINK[step.id] ? (
                  <>
                    {" "}
                    <Link
                      to={DETAIL_LINK[step.id]!.to}
                      className="font-medium underline underline-offset-2"
                    >
                      {DETAIL_LINK[step.id]!.label}
                    </Link>
                  </>
                ) : null}
              </p>
            </div>
          ) : null}

          {step.id === "model" ? (
            <div className="pt-1">
              <ModelForm onSaved={onSaved} />
            </div>
          ) : action ? (
            <div className="space-y-1.5 pt-0.5">
              <Button disabled={!action.enabled || busy} onClick={onRun} className="w-full sm:w-auto">
                {busy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null}
                {action.label}
              </Button>
              {/* Never invented here — the server decides both the disabled
                  state and the reason, so the two cannot disagree. */}
              <p className="text-xs leading-relaxed text-muted-foreground">
                {action.enabled ? action.cost : action.disabled_reason}
              </p>
            </div>
          ) : step.hint ? (
            <p className="flex items-start gap-2 rounded-lg bg-muted/60 px-3 py-2.5 text-xs leading-relaxed text-muted-foreground">
              <Lock className="mt-px size-3.5 shrink-0" aria-hidden />
              {step.hint}
            </p>
          ) : null}
        </div>
      </div>
    </li>
  )
}

/**
 * Not yet reachable.
 *
 * Shown rather than hidden: the shape of the whole job should be legible from
 * the first screen. Muted rather than styled as an error — it is waiting, not
 * broken.
 */
function BlockedRow({ step, index }: { step: SetupStep; index: number }) {
  const Icon = ICONS[step.id]
  return (
    <li className="flex items-center gap-3 rounded-lg px-3.5 py-2.5 text-sm opacity-55">
      <span className="flex size-5 shrink-0 items-center justify-center rounded-full border text-[10px] font-medium text-muted-foreground">
        {index}
      </span>
      <Icon className="size-3.5 shrink-0 text-muted-foreground/60" aria-hidden />
      <span className="font-medium text-muted-foreground">{step.title}</span>
      <span className="ml-auto truncate pl-3 text-xs text-muted-foreground">{step.summary}</span>
    </li>
  )
}

/**
 * What is happening, in words.
 *
 * A stage label rather than a progress bar: profiling and model calls take an
 * unpredictable length, and a bar stalled at 80% tells you less than
 * "profiling olist_order_items".
 */
function JobBanner({ job, onDismiss }: { job: Job; onDismiss: () => void }) {
  const running = job.state === "running"
  const result = job.result as
    | {
        tables?: number
        drafted?: string[]
        grain_unknown?: string[]
        failed?: unknown[]
        image?: string
        where?: string
      }
    | null

  return (
    <div
      className={cn(
        "flex items-start gap-3 rounded-xl px-4 py-3 text-sm ring-1",
        running && "bg-muted/50 ring-foreground/10",
        job.state === "done" && "bg-emerald-500/5 ring-emerald-500/30",
        job.state === "failed" && "bg-destructive/5 ring-destructive/30",
      )}
    >
      {running ? <Loader2 className="mt-0.5 size-4 shrink-0 animate-spin" aria-hidden /> : null}
      <div className="min-w-0 flex-1 space-y-1">
        {running ? (
          <p>{job.stage || "working…"}</p>
        ) : job.state === "failed" ? (
          <p>{job.error || "It failed and did not say why."}</p>
        ) : (
          <>
            <p className="font-medium">Done.</p>
            {result?.tables !== undefined ? (
              <p className="text-xs text-muted-foreground">{result.tables} tables profiled.</p>
            ) : null}
            {result?.image ? (
              <p className="text-xs text-muted-foreground">
                {result.image} built on {result.where}. Analysis code runs there — with no
                network — and nowhere else.
              </p>
            ) : null}
            {result?.drafted ? (
              <p className="text-xs leading-relaxed text-muted-foreground">
                {result.drafted.length} draft(s) written. Nothing is live yet — review each one on
                the Admin page and promote it.
                {result.grain_unknown?.length
                  ? ` ${result.grain_unknown.length} came back with an unknown grain, which is a
                     correct answer, not a failure: no proposed key survived testing against your
                     rows, so those tables stay unqueryable until a person declares one.`
                  : ""}
              </p>
            ) : null}
          </>
        )}
      </div>
      {running ? null : (
        <Button size="sm" variant="ghost" onClick={onDismiss}>
          Dismiss
        </Button>
      )}
    </div>
  )
}
