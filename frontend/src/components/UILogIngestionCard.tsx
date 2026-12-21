import { useEffect, useState } from 'react'
import { useAuthStore } from '../store/auth'
import * as api from '../api/client'

/**
 * Global "accept UI logs" switch. Closing it keeps the platform up, but every
 * recorder event batch is discarded (the snippet gets 200 with accepted=false).
 * Admins can toggle it; everyone else sees the current state.
 */
export default function UILogIngestionCard() {
  const { user } = useAuthStore()
  const isAdmin = user?.role === 'admin'
  const [status, setStatus] = useState<api.IngestionStatus | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api.getIngestionStatus()
      .then(setStatus)
      .catch(() => setError('Failed to load UI log ingestion status'))
  }, [])

  const toggle = async () => {
    if (!status || !isAdmin || saving) return
    const next = !status.accept_ui_logs
    if (!next && !window.confirm(
      'Close UI log ingestion? Recorder events from every site will be discarded until it is reopened.'
    )) return
    setSaving(true)
    setError(null)
    try {
      setStatus(await api.setAcceptUiLogs(next))
    } catch {
      setError('Failed to update UI log ingestion')
    } finally {
      setSaving(false)
    }
  }

  const open = status?.accept_ui_logs ?? true

  return (
    <div className={`card ${status && !open ? 'border-red-500/40' : ''}`}>
      <div className="flex items-center gap-3">
        <div className={`p-2 rounded-lg ${open ? 'bg-green-500/20' : 'bg-red-500/20'}`}>
          <svg className={`w-5 h-5 ${open ? 'text-green-400' : 'text-red-400'}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 7v10c0 2 1.5 3 3.5 3h9c2 0 3.5-1 3.5-3V7M4 7c0-2 1.5-3 3.5-3h9C18.5 4 20 5 20 7M4 7h16M9 12h6" />
          </svg>
        </div>
        <div>
          <h3 className="text-lg font-medium text-gray-100">UI Log Ingestion</h3>
          <p className="text-sm text-gray-400">
            Accept UI events sent by recorder snippets. When closed, the platform stays up but incoming events are discarded.
          </p>
        </div>
        <span className={`ml-auto px-2.5 py-0.5 rounded-full text-xs font-medium whitespace-nowrap ${
          open ? 'bg-green-500/20 text-green-400' : 'bg-red-500/20 text-red-400'
        }`}>
          {status ? (open ? 'Accepting' : 'Closed') : '…'}
        </span>
        <button
          role="switch"
          aria-checked={open}
          aria-label="Accept UI logs"
          onClick={toggle}
          disabled={!status || !isAdmin || saving}
          title={isAdmin ? undefined : 'Only admins can change this'}
          className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
            open ? 'bg-blue-600' : 'bg-gray-600'
          }`}
        >
          <span
            className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
              open ? 'translate-x-6' : 'translate-x-1'
            }`}
          />
        </button>
      </div>

      {(status?.updated_at || error || (status && !isAdmin)) && (
        <div className="mt-4 pt-4 border-t border-gray-700 text-xs space-y-1">
          {status?.updated_at && (
            <p className="text-gray-500">
              Last changed {new Date(status.updated_at + 'Z').toLocaleString()}
              {status.updated_by ? ` by ${status.updated_by}` : ''}. Takes effect on all servers within a few seconds.
            </p>
          )}
          {status && !isAdmin && <p className="text-gray-500">Only admins can change this setting.</p>}
          {error && <p className="text-red-400">{error}</p>}
        </div>
      )}
    </div>
  )
}
