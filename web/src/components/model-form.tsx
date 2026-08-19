/**
 * The model connection, set from the browser.
 *
 * This is the only place in the app that accepts a credential, so it is worth
 * being explicit about what it does and does not do:
 *
 * - The key is **write-only**. It is sent, encrypted server-side, and never
 *   read back. The field is blank on load even when a key is stored, and the
 *   status line says so — a masked value in a password field looks editable
 *   and is not.
 * - The environment **wins** over anything saved here. When a key came from
 *   `AID_LLM_API_KEY` the form says so and does not pretend saving will change
 *   it, because it will not.
 * - Saving is not proof. **Test** makes one real, tiny call — the only check on
 *   the page that can tell a working key from a well-formed rejected one.
 */
import { useEffect, useState } from "react"
import { Check, Eye, EyeOff, KeyRound, Loader2, ShieldAlert, X } from "lucide-react"

import { api, ApiError } from "@/lib/api"
import type { LlmStatus, LlmTestResult } from "@/lib/api"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

const LABELS: Record<string, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  deepseek: "DeepSeek",
  local: "Local server",
}

const FIELD =
  "w-full rounded-lg bg-background px-3 py-2 text-sm ring-1 ring-foreground/15 " +
  "transition-shadow placeholder:text-muted-foreground/60 " +
  "focus:outline-none focus:ring-2 focus:ring-primary/60"

export function ModelForm({ onSaved }: { onSaved?: () => void }) {
  const [status, setStatus] = useState<LlmStatus | null>(null)
  const [provider, setProvider] = useState("")
  const [model, setModel] = useState("")
  const [baseUrl, setBaseUrl] = useState("")
  const [key, setKey] = useState("")
  const [reveal, setReveal] = useState(false)
  const [busy, setBusy] = useState<"save" | "test" | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [tested, setTested] = useState<LlmTestResult | null>(null)

  useEffect(() => {
    api
      .llm()
      .then((s) => {
        setStatus(s)
        setProvider(s.provider ?? "deepseek")
        setModel(s.model ?? "")
        setBaseUrl(s.base_url ?? "")
      })
      .catch((e) => setError((e as Error).message))
  }, [])

  if (!status) return <div className="h-40 animate-pulse rounded-lg bg-muted/50" />

  const fromEnv = status.key_source === "environment"
  const needsKey = provider !== "local"

  // Changing provider swaps in that provider's own model and base_url rather
  // than leaving the previous provider's values sitting in the fields, where
  // they read as a recommendation and are not one.
  function pickProvider(next: string) {
    setProvider(next)
    const d = status?.defaults?.[next] ?? {}
    setModel(d.model ?? "")
    setBaseUrl(d.base_url ?? "")
    setTested(null)
  }

  async function save() {
    setBusy("save")
    setError(null)
    setTested(null)
    try {
      const body: Record<string, string> = { provider, model, base_url: baseUrl }
      // Only send the key when one was typed. Sending "" would mean "forget the
      // stored key", which is not what leaving the field alone should do.
      if (key) body.api_key = key
      setStatus({ ...status!, ...(await api.saveLlm(body)) })
      setKey("")
      onSaved?.()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  async function test() {
    setBusy("test")
    setError(null)
    try {
      setTested(await api.testLlm())
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="space-y-1.5">
          <span className="text-xs font-medium text-muted-foreground">Provider</span>
          <select className={FIELD} value={provider} onChange={(e) => pickProvider(e.target.value)}>
            {status.providers.map((p) => (
              <option key={p} value={p}>
                {LABELS[p] ?? p}
              </option>
            ))}
          </select>
        </label>

        <label className="space-y-1.5">
          <span className="text-xs font-medium text-muted-foreground">Model</span>
          <input
            className={FIELD}
            value={model}
            onChange={(e) => setModel(e.target.value)}
            placeholder="provider default"
            spellCheck={false}
          />
        </label>
      </div>

      {provider === "local" ? (
        <label className="block space-y-1.5">
          <span className="text-xs font-medium text-muted-foreground">Server URL</span>
          <input
            className={FIELD}
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            placeholder="http://localhost:11434/v1"
            spellCheck={false}
          />
        </label>
      ) : null}

      {needsKey ? (
        <div className="space-y-1.5">
          <span className="text-xs font-medium text-muted-foreground">API key</span>
          <div className="relative">
            <KeyRound
              className="absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-muted-foreground"
              aria-hidden
            />
            <input
              className={cn(FIELD, "pr-10 pl-9 font-mono")}
              type={reveal ? "text" : "password"}
              value={key}
              onChange={(e) => setKey(e.target.value)}
              placeholder={status.key_set ? "leave blank to keep the current key" : "sk-…"}
              autoComplete="off"
              spellCheck={false}
              disabled={fromEnv || !status.storable}
            />
            <button
              type="button"
              onClick={() => setReveal((r) => !r)}
              className="absolute top-1/2 right-2 -translate-y-1/2 rounded p-1 text-muted-foreground hover:text-foreground"
              aria-label={reveal ? "Hide the key" : "Show the key"}
            >
              {reveal ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
            </button>
          </div>
          <KeyStatus status={status} />
        </div>
      ) : null}

      {error ? (
        <p className="rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs leading-relaxed">
          {error}
        </p>
      ) : null}

      {tested ? (
        <p
          className={cn(
            "flex items-start gap-2 rounded-lg px-3 py-2 text-xs leading-relaxed ring-1",
            tested.ok
              ? "bg-emerald-500/5 ring-emerald-500/30"
              : "bg-destructive/5 ring-destructive/30",
          )}
        >
          {tested.ok ? (
            <Check className="mt-px size-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
          ) : (
            <X className="mt-px size-3.5 shrink-0 text-destructive" />
          )}
          <span>
            {tested.ok ? `${tested.provider} / ${tested.model} answered.` : tested.detail}
          </span>
        </p>
      ) : null}

      <div className="flex flex-wrap items-center gap-2">
        <Button onClick={save} disabled={busy !== null}>
          {busy === "save" ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null}
          Save
        </Button>
        <Button variant="secondary" onClick={test} disabled={busy !== null || !status.key_set}>
          {busy === "test" ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null}
          Test connection
        </Button>
        <span className="text-xs text-muted-foreground">
          {status.key_set ? "One tiny call. Costs a fraction of a cent." : "Save a key first."}
        </span>
      </div>
    </div>
  )
}

/** Where the key came from, and whether this form can change it. */
function KeyStatus({ status }: { status: LlmStatus }) {
  if (!status.storable && status.key_source !== "environment") {
    return (
      <p className="flex items-start gap-1.5 text-xs leading-relaxed text-amber-700 dark:text-amber-400">
        <ShieldAlert className="mt-px size-3.5 shrink-0" aria-hidden />
        No encryption key on this server, so a key cannot be stored from here. Run{" "}
        <code className="rounded bg-muted px-1">aid secrets init</code>, or set{" "}
        <code className="rounded bg-muted px-1">AID_LLM_API_KEY</code>. Writing it unencrypted is
        not offered.
      </p>
    )
  }
  if (status.key_source === "environment") {
    return (
      <p className="text-xs leading-relaxed text-muted-foreground">
        A key is set in the environment ({status.key_length} characters), and the environment wins
        over anything saved here. Unset <code className="rounded bg-muted px-1">AID_LLM_API_KEY</code>{" "}
        to manage it from this page.
      </p>
    )
  }
  if (status.key_source === "stored") {
    return (
      <p className="text-xs text-muted-foreground">
        A key is stored ({status.key_length} characters), encrypted. It is never shown again.
      </p>
    )
  }
  return (
    <p className="text-xs text-muted-foreground">
      Encrypted before it touches disk, and never sent back to this page.
    </p>
  )
}
