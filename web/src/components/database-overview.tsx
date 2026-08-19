import { useEffect, useState } from "react"
import { BookOpen, Check, RefreshCw, TriangleAlert } from "lucide-react"

import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { Button } from "@/components/ui/button"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { CommandHint } from "@/components/command-hint"
import { ErrorState, LoadingRows } from "@/components/states"

const PLACEHOLDER = `what_this_is: >-
  What this business does, and what these tables record.

the_spine: >-
  Which table everything hangs off, and what hangs off it how.

where_the_money_is: >-
  Which column is the primary measure — and which lookalike column is NOT it.

the_time_axis: >-
  Which date column is THE date, and which other dates are not.

known_traps:
  - >-
    A way an analyst gets this database wrong and still gets a clean-looking
    answer. This is the most valuable part of the file.

table_roles:
  some_table: spine — one row per ...
`

/**
 * Hand-write the database's orientation note.
 *
 * This is the one thing on this page that is not a review of something a model
 * produced — it is domain knowledge that only a person has. A model can infer
 * the traps a schema makes visible; it cannot know that an id column is issued
 * per order rather than per person, and that is exactly the kind of mistake
 * this file exists to prevent.
 *
 * Deliberately a plain textarea over the raw YAML rather than a field-by-field
 * form. The file is prose, its shape is advisory, and a form would make adding
 * a trap the model's author never anticipated impossible.
 */
export function DatabaseOverviewEditor({ enabled }: { enabled: boolean }) {
  const { data, error, loading, reload } = useAsync(() => api.databaseOverview())
  const [text, setText] = useState("")
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [refusal, setRefusal] = useState<string | null>(null)

  // Reset from the server whenever it reloads. Without keying on the loaded
  // text, a save followed by a reload leaves the box showing the pre-save
  // draft, which reads as though the save silently failed.
  useEffect(() => {
    if (data) setText(data.text)
  }, [data])

  const dirty = data !== null && data !== undefined && text !== data.text

  async function save() {
    setSaving(true)
    setRefusal(null)
    try {
      await api.saveDatabaseOverview(text)
      setSaved(true)
      // The banner is a confirmation, not a state. Leaving it up would make a
      // stale "saved" sit above text that has since been edited again.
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
          <Button
            variant="ghost"
            size="sm"
            onClick={reload}
            disabled={loading}
            className="text-xs"
          >
            <RefreshCw
              className={`mr-1.5 size-3.5 ${loading ? "animate-spin" : ""}`}
              aria-hidden
            />
            Refresh
          </Button>
        </CardHeader>

        <CardContent className="space-y-3">
          <p className="text-sm text-muted-foreground">
            Orientation for every agent that reads your schema — what the business does,
            which column is the real measure, and the ways an analyst gets this data
            wrong. A small-range integer column looks the same in every database; only
            this says whether it is a quantity to sum or a code to group by.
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

          {data && (
            <>
              <textarea
                aria-label="database overview"
                value={text}
                spellCheck={false}
                disabled={!enabled}
                placeholder={PLACEHOLDER}
                onChange={(e) => setText(e.target.value)}
                rows={20}
                className="w-full resize-y rounded-md border bg-background px-3 py-2 font-mono text-xs leading-relaxed outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
              />

              {refusal && (
                <Alert variant="destructive">
                  <AlertDescription>{refusal}</AlertDescription>
                </Alert>
              )}

              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" onClick={save} disabled={!enabled || !dirty || saving}>
                  {saving ? "Saving…" : "Save"}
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
                    read-only — start the API with AID_ENABLE_AUTHORING=1 to edit
                  </span>
                )}
              </div>

              {!data.exists && (
                <p className="text-xs text-muted-foreground">
                  No overview yet. Every prompt that would read it is told so explicitly,
                  and reasons from the columns alone. Write one here, or generate a first
                  draft from the catalog and edit it:
                </p>
              )}
              {!data.exists && <CommandHint command="aid catalog overview" />}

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
