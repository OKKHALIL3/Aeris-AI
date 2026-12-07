import { useState, useEffect } from 'react'

// Keep these in sync with THRESHOLDS in app.py so backend and UI
// judge readings the same way.
export const METRICS = [
  {
    key: 'ozone',
    csv: 'ozone_ratio',
    label: 'Ozone (MQ-131)',
    unit: '',
    decimals: 2,
    warning: 1.5,
    danger: 2.0,
    hysteresis: 0.05,
  },
  {
    key: 'co2',
    csv: 'co2_ppm',
    label: 'CO2-equivalent (MQ-135)',
    unit: 'ppm',
    decimals: 0,
    warning: 1000.0,
    danger: 2000.0,
    hysteresis: 50,
  },
  {
    key: 'temperature',
    csv: 'temperature_C',
    label: 'Temperature',
    unit: '°C',
    decimals: 1,
    warning: 27.0,
    danger: 29.0,
    hysteresis: 0.2,
  },
  {
    key: 'humidity',
    csv: 'humidity_%',
    label: 'Humidity',
    unit: '%',
    decimals: 1,
    warning: 60.0,
    danger: 65.0,
    hysteresis: 1.0,
  },
  {
    key: 'pressure',
    csv: 'pressure_hPa',
    label: 'Pressure',
    unit: 'hPa',
    decimals: 1,
    warning: 1020.0,
    danger: 1023.0,
    hysteresis: 0.3,
  },
]

export const METRIC_BY_KEY = Object.fromEntries(METRICS.map(m => [m.key, m]))

// Live Raspberry Pi sensor rooms.
export const ROOMS = [
  {
    id: 'Upper HS Room',
  },
]

export const ROOM_BY_ID = Object.fromEntries(ROOMS.map(r => [r.id, r]))

// ── Room rename helpers (persisted in localStorage) ─────────────────────────
const LS_KEY = 'aeris_room_names'

function loadRoomNames() {
  try { return JSON.parse(localStorage.getItem(LS_KEY)) ?? {} } catch { return {} }
}

/** Returns the display name for a room id (falls back to the id itself). */
export function getRoomName(id) {
  return loadRoomNames()[id] ?? id
}

/** Persist a new display name for a room id. Pass null/'' to reset to default. */
export function setRoomName(id, name) {
  const map = loadRoomNames()
  if (name && name.trim() && name.trim() !== id) {
    map[id] = name.trim()
  } else {
    delete map[id]
  }
  localStorage.setItem(LS_KEY, JSON.stringify(map))
  window.dispatchEvent(new Event('aeris_room_names'))
}

/** Hook that re-renders whenever any room name changes. */
export function useRoomNames() {
  const [names, setNames] = useState(loadRoomNames)
  useEffect(() => {
    const handler = () => setNames(loadRoomNames())
    window.addEventListener('aeris_room_names', handler)
    return () => window.removeEventListener('aeris_room_names', handler)
  }, [])
  return names
}

export function levelFor(metric, value) {
  if (value == null) return 'normal'
  if (value >= metric.danger) return 'danger'
  if (value >= metric.warning) return 'warning'
  return 'normal'
}

export function formatValue(metric, value) {
  if (value == null) return '–'
  return value.toFixed(metric.decimals)
}
