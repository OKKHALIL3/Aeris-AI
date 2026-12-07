import { useSyncExternalStore } from 'react'
import { METRICS, ROOMS } from './rooms.js'
import { createLevelTracker, newSession, saveSession, timeAt } from './sessions.js'

// Live Raspberry Pi sensor feed. Polls the Aeris backend every second for real
// readings from the Pi (MQ-131 ozone + MQ-135 CO2-equivalent), hydrates the
// live 5-minute preview chart from server history, and captures readings into
// local recordings when the user presses Record.

export const API_BASE = (
  import.meta.env.VITE_API_URL || 'https://aeris-api-production-86d28d1f.up.railway.app'
).replace(/\/$/, '')

export const MAX_SECONDS = 2 * 60 * 60
export const PREVIEW_SECONDS = 300
const POLL_MS = 1000

let state = {
  status: 'idle',
  latest: {},
  preview: null,
  session: null,
  piOnline: false,
  lastSeenMs: null,
  apiError: null,
  saved: null,
  stoppedAtLimit: false,
  version: 0,
}

const listeners = new Set()
let timer = null
let track = null
let inFlight = false

function set(patch) {
  state = { ...state, ...patch, version: state.version + 1 }
  for (const l of listeners) l()
}

function buildPreviewFromHistory(roomsPayload) {
  const preview = newSession()
  let minTs = Infinity
  let maxTs = -Infinity

  for (const r of ROOMS) {
    const history = roomsPayload?.[r.id]?.history || []
    for (const item of history) {
      if (item.ts_ms < minTs) minTs = item.ts_ms
      if (item.ts_ms > maxTs) maxTs = item.ts_ms
    }
  }

  if (!Number.isFinite(minTs) || !Number.isFinite(maxTs)) {
    preview.startedAt = Date.now()
    return preview
  }

  const endSec = Math.floor(maxTs / 1000)
  const startSec = Math.max(Math.floor(minTs / 1000), endSec - PREVIEW_SECONDS + 1)
  const length = Math.max(1, endSec - startSec + 1)

  preview.startedAt = startSec * 1000
  preview.length = length

  for (const r of ROOMS) {
    for (const m of METRICS) {
      preview.rooms[r.id][m.key] = new Array(length).fill(null)
    }
    const history = roomsPayload?.[r.id]?.history || []
    for (const item of history) {
      const idx = Math.floor(item.ts_ms / 1000) - startSec
      if (idx < 0 || idx >= length) continue
      for (const m of METRICS) {
        if (item[m.key] != null) preview.rooms[r.id][m.key][idx] = item[m.key]
      }
    }
  }

  return preview
}

function pushSession(session, latestByRoom) {
  const i = session.length
  for (const r of ROOMS) {
    const reading = latestByRoom[r.id]
    for (const m of METRICS) {
      const value = reading ? reading[m.key] ?? null : null
      session.rooms[r.id][m.key].push(value)
      const event = track(r.id, m, value, i)
      if (event) session.events.push(event)
    }
  }
  session.length = i + 1
}

async function poll() {
  if (inFlight) return
  inFlight = true
  try {
    const res = await fetch(`${API_BASE}/api/live/latest?window=${PREVIEW_SECONDS}`, {
      cache: 'no-store',
    })
    if (!res.ok) throw new Error(`API ${res.status}`)
    const data = await res.json()

    const latest = {}
    for (const r of ROOMS) {
      const entry = data.rooms?.[r.id]
      latest[r.id] = entry?.online && entry?.latest ? entry.latest : null
    }

    const preview = buildPreviewFromHistory(data.rooms)

    if (state.status === 'recording' && state.session) {
      pushSession(state.session, latest)
      if (state.session.length >= MAX_SECONDS) {
        stop(true)
        return
      }
    }

    set({
      latest,
      preview,
      piOnline: Boolean(data.online),
      lastSeenMs: data.last_seen_ms ?? null,
      apiError: null,
    })
  } catch (err) {
    set({
      piOnline: false,
      apiError: err instanceof Error ? err.message : 'Unable to reach Aeris API',
    })
  } finally {
    inFlight = false
  }
}

function boot() {
  const preview = newSession()
  preview.startedAt = Date.now()
  state = { ...state, preview }
  poll()
  timer = setInterval(poll, POLL_MS)
}

export function start() {
  if (state.status === 'recording') return
  track = createLevelTracker()
  const session = newSession()
  session.startedAt = Date.now()
  set({ status: 'recording', session, saved: null, stoppedAtLimit: false })
  pushSession(session, state.latest)
  set({})
}

export function stop(atLimit = false) {
  if (state.status !== 'recording') return
  const { session } = state
  session.endedAt = timeAt(session, session.length)
  set({ status: 'stopped', saved: saveSession(session), stoppedAtLimit: atLimit })
}

// Leave a finished recording and go back to the live view.
export function showLive() {
  if (state.status === 'stopped') set({ status: 'idle', session: null, saved: null })
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => stop())
}

function subscribe(listener) {
  if (!timer) boot()
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function useRecorder() {
  return useSyncExternalStore(subscribe, () => state)
}
