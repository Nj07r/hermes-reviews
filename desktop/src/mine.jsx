// My PRs: my open pull requests, grouped by stack, with an Auto-fix switch per PR.
// Auto-fix on: new review comments are triaged in the background; clear ones get fixed, pushed and
// answered, and only what needs me goes to the Inbox. Off: every new comment goes to the Inbox.
import { Codicon } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useState } from 'react'
import { ago, call, errText, openUrl, shortRepo } from './api.js'

const POLL_MS = 60_000

const DECISION = {
  APPROVED: { label: 'Approved', tone: 'ok' },
  CHANGES_REQUESTED: { label: 'Changes requested', tone: 'bad' },
  REVIEW_REQUIRED: { label: 'In review', tone: '' }
}
const CI = {
  SUCCESS: { icon: 'pass-filled', tone: 'ok', title: 'Checks passed' },
  FAILURE: { icon: 'error', tone: 'bad', title: 'Checks failed' },
  ERROR: { icon: 'error', tone: 'bad', title: 'Checks errored' },
  PENDING: { icon: 'clock', tone: '', title: 'Checks running' },
  EXPECTED: { icon: 'clock', tone: '', title: 'Checks expected' }
}

function runLine(run, busy) {
  if (!run) return busy ? { text: 'Queued behind another run', tone: '' } : null
  const s = run.summary || {}
  if (run.state === 'running') return { text: `Fixing… started ${ago(run.started)} ago`, tone: 'accent', spin: true }
  if (run.state === 'error') return { text: `Failed ${ago(run.finished)} ago: ${run.error}`, tone: 'bad' }
  const parts = []
  if (s.fixed) parts.push(`fixed ${s.fixed}`)
  if (s.skipped) parts.push(`answered ${s.skipped}`)
  if (s.decisions) parts.push(`${s.decisions} for you in the Inbox`)
  return { text: `${parts.join(', ') || 'nothing to change'} · ${ago(run.finished)} ago`, tone: s.decisions ? 'accent' : 'ok' }
}

function Switch({ on, busy, onChange, title }) {
  return (
    <button type="button" className="rv-switch" data-on={on} disabled={busy} title={title} onClick={e => { e.stopPropagation(); onChange(!on) }}>
      <i />
      <span>Auto-fix</span>
    </button>
  )
}

function MineRow({ pr, index, busy, onToggle, onFixNow, onLog, pending }) {
  const d = DECISION[pr.reviewDecision]
  const ci = CI[pr.ci]
  const line = runLine(pr.lastRun, busy)
  return (
    <div className="rv-row rv-mine-row rv-enter" style={{ '--i': Math.min(index, 14) }} role="button" tabIndex={0} onClick={() => openUrl(pr.url)}>
      <span className="rv-mine-dot" data-tone={ci?.tone || ''} title={ci?.title || 'No checks'}>
        <Codicon name={ci?.icon || 'circle-large-outline'} />
      </span>
      <div style={{ minWidth: 0 }}>
        <div className="rv-row-title">{pr.title}</div>
        <div className="rv-row-meta">
          <span className="rv-mono">{shortRepo(pr.repo)} #{pr.number}</span>
          {pr.stackedOn ? <span className="rv-tag" title={`Based on ${pr.base}`}>on #{pr.stackedOn}</span> : null}
          {pr.draft ? <span className="rv-badge" data-tone="draft">Draft</span> : null}
          {line ? (
            <span className="rv-mine-run" data-tone={line.tone}>
              {line.spin ? <Codicon name="loading" spinning /> : null}
              {line.text}
              {pr.lastRun ? (
                <button type="button" className="rv-link" onClick={e => { e.stopPropagation(); onLog(pr.lastRun) }}>log</button>
              ) : null}
            </span>
          ) : null}
        </div>
      </div>
      <div className="rv-row-status">
        {d ? <span className="rv-badge" data-tone={d.tone}>{d.label}</span> : null}
        <span className="rv-mono rv-faint" title="Unresolved threads where someone else spoke last">
          {pr.open ? <span className="rv-open">{pr.open} open</span> : 'no open threads'}
        </span>
      </div>
      <div className="rv-row-side" onClick={e => e.stopPropagation()}>
        <Switch on={pr.autofix} busy={pending} onChange={on => onToggle(pr, on)}
          title={pr.autofix ? 'On: comments are triaged, clear ones fixed and answered, the rest goes to the Inbox' : 'Off: new comments go to the Inbox'} />
        <button type="button" className="rv-btn rv-btn-ghost rv-icon-btn" title="Fix now: triage and fix every open point" disabled={pending || !pr.open}
          onClick={() => onFixNow(pr)}>
          <Codicon name="wand" />
        </button>
        <span className="rv-mono rv-faint rv-mine-age" title={`Updated ${pr.updated}`}>{ago(pr.updated)}</span>
      </div>
    </div>
  )
}

function stacksOf(prs) {
  const byNum = new Map(prs.map(p => [p.number, p]))
  const groups = new Map()
  for (const pr of prs) {
    const key = pr.stack.length ? `stack:${pr.stack[0]}` : 'single'
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(pr)
  }
  return [...groups.entries()]
    .map(([key, list]) => {
      if (key === 'single') return { key, label: 'Single pull requests', prs: list }
      const order = list[0].stack
      const sorted = order.map(n => byNum.get(n)).filter(Boolean)
      return { key, label: `Stack #${order[0]} → #${order[order.length - 1]}`, prs: sorted.reverse() }
    })
    .sort((a, b) => (a.key === 'single') - (b.key === 'single') || b.prs.length - a.prs.length)
}

function LogView({ run, onClose }) {
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  useEffect(() => {
    call('run_log', { body: { folder: run.folder } }).then(setData, e => setErr(errText(e)))
  }, [run.folder])
  return (
    <div className="rv-mine-log">
      <div className="rv-title-row">
        <strong>Run log</strong>
        <span className="rv-mono rv-faint">{run.folder.split('/').slice(-2).join('/')}</span>
        <span className="rv-spacer" />
        <button type="button" className="rv-btn rv-btn-ghost rv-icon-btn" onClick={onClose} title="Close"><Codicon name="close" /></button>
      </div>
      {err ? <div className="rv-msg" data-tone="error">{err}</div> : null}
      <pre>{data ? data.raw || data.log || '(no output yet)' : 'Loading…'}</pre>
    </div>
  )
}

let cache = null

export function MyPrs() {
  const [data, setData] = useState(cache)
  const [loading, setLoading] = useState(false)
  const [pending, setPending] = useState({})
  const [msg, setMsg] = useState({ text: '', tone: '' })
  const [log, setLog] = useState(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      cache = await call('mine')
      setData(cache)
      setMsg(m => (m.tone === 'error' ? { text: '', tone: '' } : m))
    } catch (e) {
      setMsg({ text: `Could not load: ${errText(e)}`, tone: 'error' })
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
    const t = setInterval(load, POLL_MS)
    return () => clearInterval(t)
  }, [load])

  const act = async (pr, name, body) => {
    setPending(p => ({ ...p, [pr.id]: true }))
    try {
      const r = await call(name, { body: { id: pr.id, ...body } })
      setMsg({ text: `#${pr.number}: ${r.message}`, tone: 'ok' })
      await load()
    } catch (e) {
      setMsg({ text: `#${pr.number}: ${errText(e)}`, tone: 'error' })
    } finally {
      setPending(p => ({ ...p, [pr.id]: false }))
    }
  }

  const prs = data?.prs || []
  const setup = data?.setup
  const busy = new Set(data?.busy || [])
  const on = prs.filter(p => p.autofix).length
  return (
    <>
      <p className="rv-sub rv-dim" style={{ fontSize: '0.82rem' }}>
        Your open pull requests. With Auto-fix on, new review comments (bots too) are triaged in the background: clear ones are fixed,
        pushed and answered, and only what needs you goes to the Inbox.
      </p>
      <div className="rv-title-row" style={{ marginBottom: 6 }}>
        <span className="rv-count">{data ? `${prs.length} open · Auto-fix on ${on}` : ''}</span>
        <span className="rv-spacer" />
        <button type="button" className="rv-btn rv-btn-ghost" disabled={loading} onClick={load}>
          <Codicon name={loading ? 'loading' : 'refresh'} spinning={loading} />
          Refresh
        </button>
      </div>
      {setup?.cloneError ? <div className="rv-msg" data-tone="error">Auto-fix cannot run yet: {setup.cloneError}</div> : null}
      <div className="rv-msg" data-tone={msg.tone}>{msg.text}</div>
      {log ? <LogView run={log} onClose={() => setLog(null)} /> : null}
      {!data ? (
        <div className="rv-skeleton" style={{ padding: 0 }}>
          {[70, 55, 62].map((w, i) => <i key={i} style={{ width: `${w}%`, height: 40 }} />)}
        </div>
      ) : prs.length ? (
        <div className="rv-groups">
          {stacksOf(prs).map(g => (
            <section className="rv-group" key={g.key}>
              <div className="rv-group-head" data-open="true" style={{ cursor: 'default' }}>
                <Codicon name={g.key === 'single' ? 'git-pull-request' : 'layers'} />
                <span className="rv-group-name">{g.label}</span>
                <span className="rv-count">{g.prs.length}</span>
              </div>
              <div className="rv-list">
                {g.prs.map((pr, i) => (
                  <MineRow key={pr.id} pr={pr} index={i} busy={busy.has(pr.id)} pending={Boolean(pending[pr.id])}
                    onToggle={(p, v) => act(p, 'autofix', { on: v })} onFixNow={p => act(p, 'fix_now')} onLog={setLog} />
                ))}
              </div>
            </section>
          ))}
        </div>
      ) : (
        <div className="rv-empty">No open pull requests of yours.<span className="rv-italic">The well is still.</span></div>
      )}
      {setup ? (
        <p className="rv-faint" style={{ fontSize: '0.75rem', marginTop: 18 }}>
          Auto-review: {setup.authors.length ? `review requests from ${setup.authors.join(', ')} get a draft in your Inbox` : 'no authors set'}
          {setup.clone ? ` · clone ${setup.clone}` : ''}
          {setup.skills.length ? ` · skills ${setup.skills.join(', ')}` : ''}
        </p>
      ) : null}
    </>
  )
}
