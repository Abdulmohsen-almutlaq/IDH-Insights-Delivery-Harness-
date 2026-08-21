import { Check, Copy } from "lucide-react"
import { useState } from "react"

import { Button } from "@/components/ui/button"

/**
 * A command the operator runs, with a copy button.
 *
 * The fallback for everything the browser will not do. Promotion and threshold
 * edits are now available in the UI when `AID_ENABLE_AUTHORING` is set, but
 * that is off by default and there is no authentication here — so for a
 * read-only instance, and for every action that stays out of the browser
 * entirely (running a watch, rebuilding the catalog, generating a draft), the
 * UI's job is to find the work and name the command rather than perform it.
 *
 * Copying is the whole interaction, so it must not fail silently: the button
 * confirms, and falls back to selecting the text when the clipboard API is
 * unavailable (any non-HTTPS origin that is not localhost).
 */
export function CommandHint({ command, label }: { command: string; label?: string }) {
  const [copied, setCopied] = useState(false)
  const [failed, setFailed] = useState(false)

  async function copy() {
    try {
      await navigator.clipboard.writeText(command)
      setCopied(true)
      setFailed(false)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      setFailed(true)
    }
  }

  return (
    <div className="space-y-1">
      {label && <p className="text-xs text-muted-foreground">{label}</p>}
      <div className="flex items-center gap-1 rounded-md border bg-muted/40 py-1 pl-2.5 pr-1">
        <code className="min-w-0 flex-1 select-all overflow-x-auto whitespace-nowrap font-mono text-xs">
          {command}
        </code>
        <Button
          variant="ghost"
          size="icon"
          className="size-6 shrink-0"
          onClick={copy}
          aria-label={copied ? "Copied" : `Copy: ${command}`}
        >
          {copied ? <Check className="size-3 text-emerald-600" /> : <Copy className="size-3" />}
        </Button>
      </div>
      {failed && (
        <p className="text-xs text-muted-foreground">
          Clipboard unavailable — select the text above and copy manually.
        </p>
      )}
    </div>
  )
}
