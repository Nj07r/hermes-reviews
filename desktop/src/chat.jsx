// "Review": a new chat with "Please review <link>", opened straight in the PR's Hermes project.
import { Codicon, host } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useRef, useState } from 'react'
import { call, errText } from './api.js'

const PROJECT_SLUG = /^[A-Za-z0-9][A-Za-z0-9._-]*$/
const sleep = ms => new Promise(r => setTimeout(r, ms))

// Fallback for desktops without host.request/openSession: the agent moves the chat itself.
export function reviewPrompt(url, project) {
  const ask = `Please review ${url}`
  const slug = project?.slug || ''
  return PROJECT_SLUG.test(slug) ? `Move this chat into the Hermes project "${slug}" first (desktop_project switch). Then: ${ask}` : ask
}

// Same door the bundled Bots plugin uses: create the session with its cwd, name it (which also
// writes the stored row, so the open does not 404), mount it, then send on its runtime id.
// composer.submit is not used here: a composer that is still hydrating drops the request
// while reporting success.
async function openInProject(project, text, title) {
  const r = await host.request('session.create', { cwd: project.path, cwd_explicit: true, title })
  const sid = r?.stored_session_id
  const runtime = r?.session_id
  if (!sid || !runtime) return false
  await host.request('session.title', { session_id: runtime, title }).catch(() => {})
  await host.openSession(sid, { intent: 'main', tabTitle: title, awaitHydration: true }).catch(e => console.warn('[reviews] open', e))
  await host.request('prompt.submit', { session_id: runtime, text })
  return true
}

async function inNewChat(text) {
  host.newChat()
  for (let i = 0; i < 30; i++) {
    await sleep(120)
    if (host.composer.submit?.('new', text)) return true
  }
  for (let i = 0; i < 10; i++) {
    if (await host.composer.setDraft('new', text)) {
      host.composer.focus('new')
      return true
    }
    await sleep(120)
  }
  return false
}

export async function reviewInChat(pr, project) {
  const text = `Please review ${pr.url}`
  if (project?.path && typeof host.request === 'function' && typeof host.openSession === 'function') {
    try {
      if (await openInProject(project, text, `Review #${pr.number}`)) return true
    } catch (e) {
      console.warn('[reviews] could not open the chat in its project', e)
    }
  }
  if (await inNewChat(reviewPrompt(pr.url, project))) return true
  host.notify?.({ kind: 'error', message: 'Reviews: could not open a new chat' })
  return false
}

function ProjectMenu({ chat, onPick, onClose }) {
  const [projects, setProjects] = useState(null)
  const [error, setError] = useState('')
  const ref = useRef(null)

  useEffect(() => {
    call('projects')
      .then(r => setProjects(r.projects || []))
      .catch(e => setError(errText(e)))
  }, [])

  useEffect(() => {
    const away = e => {
      if (ref.current && !ref.current.contains(e.target)) onClose()
    }
    const esc = e => e.key === 'Escape' && onClose()
    document.addEventListener('mousedown', away)
    document.addEventListener('keydown', esc)
    return () => {
      document.removeEventListener('mousedown', away)
      document.removeEventListener('keydown', esc)
    }
  }, [onClose])

  const current = chat.source ? chat.project?.id || 'none' : ''
  const label = chat.app.startsWith('pr-') ? 'this PR' : chat.app
  return (
    <div className="rv-menu" ref={ref} role="menu">
      <div className="rv-menu-head">
        Open review chats for <b>{label}</b> in
      </div>
      {error ? <div className="rv-menu-note">{error}</div> : null}
      {!projects && !error ? <div className="rv-menu-note">Loading projects…</div> : null}
      {(projects || []).map(p => (
        <button key={p.id} type="button" role="menuitem" data-on={current === p.id} title={p.path} onClick={() => onPick(p.id)}>
          <Codicon name="folder-library" />
          <span>{p.name}</span>
          <span className="rv-faint rv-mono">{p.path.split('/').pop()}</span>
        </button>
      ))}
      <button type="button" role="menuitem" data-on={current === 'none'} onClick={() => onPick('none')}>
        <Codicon name="home" />
        <span>No project</span>
      </button>
    </div>
  )
}

// compact: the list row's icon button (no project chip; the menu opens only when the project is unknown).
export function ReviewButton({ pr, onChat, compact = false }) {
  const chat = pr.chat || { key: '', app: '', project: null, source: 'saved' }
  const [menu, setMenu] = useState('') // '' | 'pick' | 'review' (pick, then start the review)
  const close = useCallback(() => setMenu(''), [])
  const target = chat.project ? chat.project.name : chat.source ? 'no project' : 'choose a project'

  const pick = async value => {
    const then = menu
    setMenu('')
    try {
      const r = await call('map_project', { body: { key: chat.key, project: value } })
      onChat?.(r.chat)
      if (then === 'review') reviewInChat(pr, r.chat.project)
    } catch (e) {
      host.notify?.({ kind: 'error', message: `Reviews: ${errText(e)}` })
    }
  }
  const review = () => (chat.source || !chat.key ? reviewInChat(pr, chat.project) : setMenu('review'))
  const title = `New chat in ${target}: Please review ${pr.url}`

  return (
    <div className="rv-review-split" onClick={e => e.stopPropagation()} onKeyDown={e => e.stopPropagation()}>
      {compact ? (
        <button type="button" className="rv-btn rv-btn-ghost rv-icon-btn" onClick={review} title={title}>
          <Codicon name="comment-discussion" />
        </button>
      ) : (
        <>
          <button type="button" className="rv-btn rv-btn-primary" onClick={review} title={title}>
            <Codicon name="comment-discussion" />
            Review
          </button>
          {chat.key ? (
            <button
              type="button"
              className="rv-btn rv-btn-ghost rv-project-btn"
              data-unknown={!chat.source}
              onClick={() => setMenu(menu ? '' : 'pick')}
              title={chat.source === 'match' ? `Matched by name: ${target}. Click to change.` : `Review chats open in: ${target}. Click to change.`}
            >
              <Codicon name="folder-library" />
              {chat.project ? chat.project.name : chat.source ? 'None' : 'Project?'}
            </button>
          ) : null}
        </>
      )}
      {menu ? <ProjectMenu chat={chat} onPick={pick} onClose={close} /> : null}
    </div>
  )
}
