import { useEffect, useRef, useState } from "react"
import { BookOpen, Check, Sparkles, TriangleAlert } from "lucide-react"

import type { Job } from "@/lib/api"
import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { Button } from "@/components/ui/button"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { ErrorState, LoadingRows } from "@/components/states"

/**
 * The database's orientation note.
 *
 * **Generated, then corrected.** The model writes it from the catalog — the
 * tables, the row counts, the proven joins, the fan-out risks. Editing is for
 * the part it cannot see: a model can only infer traps a schema makes visible,
 * and "this id is issued per order, not per person" is not visible anywhere.
 *
 * A blank textarea would ask someone to write a document they have never seen
 * the shape of. Correcting a draft is a task anyone who knows the business can
 * do in a minute, which is why generate comes first.
 */
export function DatabaseOverviewEditor({ enabled }: { enabled: boolean }) {
  const { data, error, loading, reload } = useAsync(() => api.databaseOverview())
  const [text, setText] = useState("")
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [refusal, setRefusal] = useState<string | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const timer = useRef<number | null>(null)
  const running = job?.state === "running"

  // Poll only while our job is live, and stop the moment it is not. Same shape
  // as the setup page; a shared hook would mean refactoring two other callers
  // for one more use.
  useEffect(() => {
    if (!job || job.state !== "running") return
    timer.current = window.setInterval(async () => {
      try {
        const next = await api.job(job.id)
        setJob(next)
        if (next.state === "failed") setRefusal(next.error ?? "generation failed")
        if (next.state !== "running") reload()
      } catch {
        // A failed poll is not a failed job — the work is on the server.
      }
    }, 2000)
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
  }, [job, reload])

  // Reset from the server on every load. Without this a save followed by a
  // reload leaves the box showing the pre-save draft, which reads as though
  // the save silently failed.
  useEffect(() => {
    if (data) setText(data.text)
  }, [data])

  const dirty = !!data && text !== data.text
  const busy = running || saving

  async function generate() {
    setRefusal(null)
    try {
      setJob(await api.generateDatabaseOverview())
    } catch (e) {
      setRefusal(e instanceof Error ? e.message : String(e))
    }
  }

  async function save() {
    setSaving(true)
    setRefusal(null)
    try {
      await api.saveDatabaseOverview(text)
      setSaved(true)
      setTimeout(() => setSaved(false), 2500)
      reload()
    } catch (e) {
      setRefusal(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section id="database-overview" className="scroll-mt-20 space-y-3">
      <Card>
        <CardHeader className="flex-row items-center justify-between space-y-0">
          <CardTitle className="flex items-center gap-2 text-base">
            <BookOpen className="size-4 text-muted-foreground" aria-hidden />
            What this database is
          </CardTitle>
          <Button size="sm" onClick={generate} disabled={!enabled || busy}>
            <Sparkles className="mr-1.5 size-3.5" aria-hidden />
            {running ? (job?.stage ?? "Generating…") : data?.exists ? "Regenerate" : "Generate"}
          </Button>
        </CardHeader>

        <CardContent className="space-y-3">
          <p className="text-sm text-muted-foreground">
            Orientation for every agent that reads your schema. Written by the model from
            your catalog, then corrected by you. A small-range integer column looks the
            same in every database; only this says whether it is a quantity to sum or a
            code to group by.
          </p>

          <Alert>
            <TriangleAlert className="size-4" aria-hidden />
            <AlertDescription>
              <strong>Nothing here is evidence.</strong> It is never quoted as a fact and
              no number in it may be reported. If it contradicts a table's semantics or a
              proven join, those win — they were measured, this was written.
            </AlertDescription>
          </Alert>

          {loading && !data && <LoadingRows rows={3} />}
          {error && <ErrorState error={error} />}
          {refusal && (
            <Alert variant="destructive">
              <AlertDescription>{refusal}</AlertDescription>
            </Alert>
          )}

          {data && (
            <>
              <textarea
                aria-label="database overview"
                value={text}
                spellCheck={false}
                disabled={!enabled || busy}
                placeholder="Generate one from your catalog, or write it here."
                onChange={(e) => setText(e.target.value)}
                rows={20}
                className="w-full resize-y rounded-md border bg-background px-3 py-2 font-mono text-xs leading-relaxed outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
              />

              <div className="flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={save}
                  disabled={!enabled || !dirty || busy}
                >
                  {saving ? "Saving…" : "Save edits"}
                </Button>
                {saved && (
                  <span className="flex items-center gap-1 text-xs text-muted-foreground">
                    <Check className="size-3.5" aria-hidden />
                    saved
                  </span>
                )}
                {dirty && !saving && (
                  <span className="text-xs text-muted-foreground">unsaved changes</span>
                )}
                {!enabled && (
                  <span className="text-xs text-muted-foreground">
                    read-only — start the API with AID_ENABLE_AUTHORING=1
                  </span>
                )}
              </div>

              <p className="text-xs text-muted-foreground">
                Read by {data.used_by.join(", ")}.
              </p>
            </>
          )}
        </CardContent>
      </Card>
    </section>
  )
}
