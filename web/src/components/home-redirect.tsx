import { Navigate } from "react-router-dom"

import { useHealth } from "@/lib/health"
import { LoadingRows } from "@/components/states"

/**
 * Where "/" lands.
 *
 * It used to be a hard redirect to /runs, which is right for a working install
 * and wrong for a new one: the first thing a new operator saw was an empty list
 * with no indication that anything was missing or what to do about it. An empty
 * page is not an error, so nothing reported one.
 *
 * So: unfinished setup lands on Setup, everything else lands on Runs. If the
 * setup call itself failed we send them to Runs and let that page's own error
 * state explain — guessing "you must need setup" from a failed request would be
 * an assumption, and this component does not have the evidence for it.
 */
export function HomeRedirect() {
  const { ready, remaining } = useHealth()

  // Redirecting before the answer arrives would flash the wrong page and put a
  // junk entry in the browser's history.
  if (!ready) return <LoadingRows rows={3} />

  return <Navigate to={remaining && remaining > 0 ? "/setup" : "/runs"} replace />
}
