import { AlertTriangle, Check, ChevronDown, Loader2, Rocket } from "lucide-react"
import { useEffect, useState } from "react"

import type { Diagnostic, DraftFile, DraftKind, DraftReport, ReviewSheet } from "@/lib/api"
import { ApiError, api } from "@/lib/api"
import { ReviewItems } from "@/components/review-items"
import { Button } from "@/components/ui/button"

/**
 * Edit a draft and promote it, without leaving the page.
 *
 * The editor is the raw YAML rather than a generated form, and that is the
 * point: the comments carry the PROVEN / GUESSED / SUSPECT labels and the
 * review markers, and a form would render exactly the values while hiding the
 * evidence a reviewer is supposed to weigh.
 *
 * Loaded lazily. A dashboard listing eight drafts should not fetch and re-prove
 * eight files — for semantics that means a live grain query each — before
 * anyone has asked to look at one.
 */
export function DraftEditor({
  kind,
  name,
  enabled,
  onPromoted,
}: {
  kind: DraftKind
  name: string
  enabled: boolean
  onPromoted?: () => void
}) {
  const [open, setOpen] = useState(false)
  const [sheet, setSheet] = useState<ReviewSheet | null>(null)
  const [draft, setDraft] = useState<DraftFile | null>(null)
  const [showRaw, setShowRaw] = useState(false)
  const [text, setText] = useState("")
  const [report, setReport] = useState<DraftReport | null>(null)
  const [busy, setBusy] = useState<null | "loading" | "saving" | "promoting">(null)
  const [error, setError] = useState<string | null>(null)
  const [refusal, setRefusal] = useState<Diagnostic[] | null>(null)
  const [saved, setSaved] = useState(false)

  // The review sheet is the default view; the raw file is fetched only if
  // someone asks for it. Most reviews never need the whole document.
  useEffect(() => {
    if (!open || sheet) return
    setBusy("loading")
    api
      .review(kind, name)
      .then((s) => {
        setSheet(s)
        setReport(s.report)
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setBusy(null))
  }, [open, sheet, kind, name])

  useEffect(() => {
    if (!showRaw || draft) return
    api
      .draft(kind, name)
      .then((d) => {
        setDraft(d)
        setText(d.text)
      })
      .catch((e: Error) => setError(e.message))
  }, [showRaw, draft, kind, name])

  const dirty = showRaw && draft !== null && text !== draft.text

  function absorb(next: ReviewSheet) {
    setSheet(next)
    setReport(next.report)
    // The raw copy is now stale; drop it so reopening refetches rather than
    // showing a file that no longer matches what the decisions produced.
    setDraft(null)
    setShowRaw(false)
  }

  async function save() {
    setBusy("saving")
    setError(null)
    setRefusal(null)
    try {
      const updated = await api.saveDraft(kind, name, text)
      setDraft(updated)
      setReport(updated.report)
      // A hand edit can resolve or introduce markers, so the review sheet has
      // to be re-derived from the saved text rather than assumed unchanged.
      setSheet(await api.review(kind, name))
      setSaved(true)
      setTimeout(() => setSaved(false), 1600)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  async function promote() {
    setBusy("promoting")
    setError(null)
    setRefusal(null)
    try {
      await api.promoteDraft(kind, name)
      onPromoted?.()
    } catch (e) {
      // A gate refusal is not a crash — it is the system doing its job, and it
      // deserves the same per-rule rendering the lint view uses.
      if (e instanceof ApiError && e.refusal) setRefusal(e.refusal.errors)
      else setError((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const blockers = (report?.errors.length ?? 0) + (report?.unresolved.length ?? 0)

  return (
    <div className="space-y-2">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
      >
        <ChevronDown
          className={`size-3.5 transition-transform ${open ? "" : "-rotate-90"}`}
          aria-hidden
        />
        {open ? "Hide" : "Edit and promote"}
      </button>

      {open && (
        <div className="space-y-3 rounded-md border p-3">
          {busy === "loading" && (
            <p className="flex items-center gap-2 text-xs text-muted-foreground">
              <Loader2 className="size-3.5 animate-spin" /> loading…
            </p>
          )}

          {sheet && (
            <>
              <ReviewItems
                kind={kind}
                name={name}
                sheet={sheet}
                enabled={enabled}
                onChanged={absorb}
              />

              <button
                type="button"
                onClick={() => setShowRaw((r) => !r)}
                className="text-[11px] text-muted-foreground underline-offset-2 hover:underline"
              >
                {showRaw ? "Hide" : "Show"} the raw file ({sheet.file})
              </button>

              {showRaw && draft && (
                <textarea
                  aria-label={`raw ${sheet.file}`}
                  value={text}
                  spellCheck={false}
                  onChange={(e) => setText(e.target.value)}
                  rows={18}
                  className="w-full resize-y rounded-md border bg-background px-3 py-2 font-mono text-xs leading-relaxed outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              )}

              {report && <VerdictPanel report={report} dirty={dirty} />}

              {refusal && (
                <div className="space-y-1 rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-2 text-xs">
                  <p className="font-medium">The gate refused it — nothing was renamed</p>
                  {refusal.map((d, i) => (
                    <p key={i}>
                      <span className="font-mono text-[10px] uppercase text-muted-foreground">
                        {d.rule}
                      </span>{" "}
                      {d.message}
                    </p>
                  ))}
                </div>
              )}

              {error && (
                <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5 text-xs">
                  {error}
                </p>
              )}

              <div className="flex flex-wrap items-center gap-2">
                {showRaw && (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={save}
                    disabled={!enabled || !dirty || busy !== null}
                  >
                    {busy === "saving" && <Loader2 className="mr-1.5 size-3.5 animate-spin" />}
                    {saved && !dirty ? <Check className="mr-1.5 size-3.5" /> : null}
                    {saved && !dirty ? "Saved" : "Save file"}
                  </Button>
                )}

                <Button
                  size="sm"
                  onClick={promote}
                  disabled={!enabled || busy !== null || dirty || blockers > 0}
                >
                  {busy === "promoting" ? (
                    <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                  ) : (
                    <Rocket className="mr-1.5 size-3.5" />
                  )}
                  Promote
                </Button>

                {!enabled && (
                  <span className="text-xs text-muted-foreground">
                    read-only — start the API with{" "}
                    <code className="rounded bg-muted px-1">AID_ENABLE_AUTHORING=1</code>
                  </span>
                )}
                {enabled && dirty && (
                  <span className="text-xs text-muted-foreground">Save before promoting.</span>
                )}
                {enabled && !dirty && blockers > 0 && (
                  <span className="text-xs text-muted-foreground">
                    {blockers} thing(s) still block promotion.
                  </span>
                )}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  )
}

/**
 * What promotion would say right now.
 *
 * Recomputed server-side on every save, against the same code the promote
 * button runs — for semantics that includes a live re-proof of the grain. A
 * verdict derived from anything cheaper could go green and then refuse, which
 * would teach a reviewer to distrust it.
 */
function VerdictPanel({ report, dirty }: { report: DraftReport; dirty: boolean }) {
  if (dirty) {
    return (
      <p className="rounded-md border border-dashed px-2.5 py-1.5 text-xs text-muted-foreground">
        Unsaved changes — the verdict below is for the last saved version.
      </p>
    )
  }

  const clean = report.ok && report.unresolved.length === 0
  if (clean) {
    return (
      <p className="flex items-center gap-1.5 rounded-md border border-emerald-500/40 bg-emerald-500/5 px-2.5 py-1.5 text-xs">
        <Check className="size-3.5 text-emerald-600 dark:text-emerald-400" />
        Passes every check — ready to promote.
      </p>
    )
  }

  return (
    <div className="space-y-1 rounded-md border border-amber-500/40 bg-amber-500/5 px-2.5 py-2 text-xs">
      <p className="flex items-center gap-1.5 font-medium">
        <AlertTriangle className="size-3.5 text-amber-600 dark:text-amber-400" />
        Not promotable yet
      </p>
      {report.unresolved.map((line, i) => (
        <p key={`t${i}`} className="font-mono text-[11px]">
          {line}
        </p>
      ))}
      {report.errors.map((d, i) => (
        <p key={`e${i}`}>
          <span className="font-mono text-[10px] uppercase text-muted-foreground">{d.rule}</span>{" "}
          {d.message}
        </p>
      ))}
      {report.warnings.map((d, i) => (
        <p key={`w${i}`} className="text-muted-foreground">
          <span className="font-mono text-[10px] uppercase">{d.rule}</span> {d.message}
        </p>
      ))}
    </div>
  )
}
