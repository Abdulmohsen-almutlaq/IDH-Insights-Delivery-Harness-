import { createContext, useContext, useEffect, useState } from "react"

import { api } from "@/lib/api"
import type { SetupStatus } from "@/lib/api"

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
  /** Setup progress, fetched once for the whole app.
   *
   *  Here rather than only on the Setup page because two other things depend on
   *  it: where "/" lands, and whether an empty Runs page is a fresh install or a
   *  configured one with nothing to show. Those are different screens and the
   *  app cannot tell them apart without this. */
  setup: SetupStatus | null
  /** Steps still to do. `null` until the first fetch resolves. */
  remaining: number | null
  /** Re-ask. `AID_ENABLE_AUTHORING` is read per-request by the server, so a
   *  running instance can be flipped without a restart — the UI should be able
   *  to notice that without one either. */
  refresh: () => void
}

const HealthContext = createContext<Health>({
  ready: false,
  authoringEnabled: false,
  runs: null,
  setup: null,
  remaining: null,
  refresh: () => {},
})

export function HealthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<{
    ready: boolean
    enabled: boolean
    runs: number | null
    setup: SetupStatus | null
  }>({ ready: false, enabled: false, runs: null, setup: null })
  const [nonce, setNonce] = useState(0)

  useEffect(() => {
    let cancelled = false
    // Setup is allowed to fail on its own: it touches the database and the
    // sandbox, so it is the slower and more fragile of the two. Health failing
    // means the API is down; setup failing must not take the whole app with it.
    Promise.all([api.health(), api.setup().catch(() => null)])
      .then(([h, s]) => {
        if (!cancelled) {
          setState({
            ready: true,
            enabled: h.authoring_enabled,
            runs: h.runs ?? null,
            setup: s,
          })
        }
      })
      // A failed health check means the API is down, which every page will
      // report in its own error state. It must not be reported as "writes are
      // enabled" — the default of false is the safe reading.
      .catch(() => !cancelled && setState({ ready: true, enabled: false, runs: null, setup: null }))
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
        setup: state.setup,
        remaining: state.setup ? state.setup.steps.filter((s) => !s.done).length : null,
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
