import { createContext, useContext, useEffect, useState } from "react"

import { api } from "@/lib/api"

/**
 * Whether the server will accept writes, fetched once for the whole app.
 *
 * Two pages were each asking independently, which is one wasted round trip and
 * one opportunity for the header to disagree with the page under it about
 * whether this instance is read-only. It is a single global fact, so it is
 * fetched as one.
 */
interface Health {
  ready: boolean
  authoringEnabled: boolean
  runs: number | null
  /** Re-ask. `AID_ENABLE_AUTHORING` is read per-request by the server, so a
   *  running instance can be flipped without a restart — the UI should be able
   *  to notice that without one either. */
  refresh: () => void
}

const HealthContext = createContext<Health>({
  ready: false,
  authoringEnabled: false,
  runs: null,
  refresh: () => {},
})

export function HealthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<{ ready: boolean; enabled: boolean; runs: number | null }>({
    ready: false,
    enabled: false,
    runs: null,
  })
  const [nonce, setNonce] = useState(0)

  useEffect(() => {
    let cancelled = false
    api
      .health()
      .then((h) => {
        if (!cancelled) {
          setState({ ready: true, enabled: h.authoring_enabled, runs: h.runs ?? null })
        }
      })
      // A failed health check means the API is down, which every page will
      // report in its own error state. It must not be reported as "writes are
      // enabled" — the default of false is the safe reading.
      .catch(() => !cancelled && setState({ ready: true, enabled: false, runs: null }))
    return () => {
      cancelled = true
    }
  }, [nonce])

  return (
    <HealthContext.Provider
      value={{
        ready: state.ready,
        authoringEnabled: state.enabled,
        runs: state.runs,
        refresh: () => setNonce((n) => n + 1),
      }}
    >
      {children}
    </HealthContext.Provider>
  )
}

export function useHealth(): Health {
  return useContext(HealthContext)
}
