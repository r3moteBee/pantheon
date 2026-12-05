import React, { useEffect, useState } from 'react'
import {
  HardDrive, GitBranch, GitCommit, RefreshCw, Loader, Plus, Upload, FolderOpen, Github, X, AlertTriangle,
} from 'lucide-react'
import { connectionsApi, githubPushApi, localReposApi } from '../../api/client'
import Time from '../Time'
import { primaryButton, secondaryButton } from '../PageHeader'

const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/
const smallBtn = 'text-xs px-2 py-1 rounded bg-gray-800 hover:bg-gray-700 text-gray-300 inline-flex items-center gap-1 disabled:opacity-50'

/**
 * Local repositories: coding projects kept in Pantheon (git repos at
 * workspace repos/local/<name>/, mirrored to artifacts on every commit).
 * The agent and coding tasks work in them; publishing to GitHub is done here.
 */
export default function LocalReposSection({ projectId }) {
  const [repos, setRepos] = useState(null)
  const [error, setError] = useState(null)
  const [newName, setNewName] = useState('')
  const [creating, setCreating] = useState(false)
  const [open, setOpen] = useState(null)        // { name, kind: 'log' | 'publish' }

  const refresh = async () => {
    setError(null)
    try {
      const r = await localReposApi.list(projectId)
      setRepos(r.data?.repos || [])
    } catch (e) { setError(e.message); setRepos([]) }
  }
  useEffect(() => { setRepos(null); setOpen(null); refresh() }, [projectId])

  const create = async () => {
    const name = newName.trim()
    if (!NAME_RE.test(name)) { setError("Use letters, digits, '.', '_' or '-' (e.g. MazeGame)."); return }
    setCreating(true); setError(null)
    try {
      await localReposApi.create(projectId, name)
      setNewName('')
      await refresh()
    } catch (e) { setError(e.message) } finally { setCreating(false) }
  }

  return (
    <div className="mb-8">
      <h3 className="text-sm font-semibold text-gray-300 mb-1 flex items-center gap-2">
        <HardDrive className="w-4 h-4" /> Local repositories
      </h3>
      <p className="text-xs text-gray-400 mb-3">
        Code kept in Pantheon: a git repo per coding project. Every commit shows up as files in Artifacts,
        with version history. Coding tasks use one when no GitHub repo is bound, or when you name it.
        You can publish one to GitHub later, with its full history.
      </p>
      {error && (
        <div className="mb-3 p-2 rounded-md border border-red-700 bg-red-950 text-red-300 text-xs flex items-center gap-2">
          <AlertTriangle className="w-3.5 h-3.5 flex-shrink-0" /> {error}
        </div>
      )}
      {repos === null && <div className="text-xs text-gray-400">Loading…</div>}
      {repos && repos.length === 0 && (
        <div className="p-3 rounded-md border border-gray-800 bg-gray-900 text-xs text-gray-400 mb-3">
          No local repos yet. Ask for code in chat or start a coding task and one is created for you, or add one below.
        </div>
      )}
      {repos && repos.map((r) => (
        <LocalRepoCard
          key={r.name} projectId={projectId} repo={r}
          open={open?.name === r.name ? open.kind : null}
          setOpen={(kind) => setOpen(kind ? { name: r.name, kind } : null)}
          onChanged={refresh}
        />
      ))}
      <div className="flex gap-2 mt-3">
        <input
          type="text" value={newName} onChange={(e) => setNewName(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter') create() }}
          placeholder="New local repo name, e.g. MazeGame"
          aria-label="New local repo name"
          className="flex-1 min-w-0 px-2 py-1.5 text-xs bg-gray-800 border border-gray-700 rounded"
        />
        <button onClick={create} disabled={creating || !newName.trim()} className={primaryButton}>
          {creating ? <Loader className="w-3.5 h-3.5 animate-spin" /> : <Plus className="w-3.5 h-3.5" />} Create
        </button>
      </div>
    </div>
  )
}


function LocalRepoCard({ projectId, repo, open, setOpen, onChanged }) {
  const [busy, setBusy] = useState(null)
  const [note, setNote] = useState(null)
  const [log, setLog] = useState(null)

  if (repo.error) {
    return (
      <div className="mb-2 p-3 rounded-md border border-red-800 bg-gray-900 text-xs text-red-300">
        {repo.name}: {repo.error}
      </div>
    )
  }

  const sync = async () => {
    setBusy('sync'); setNote(null)
    try {
      const r = await localReposApi.sync(projectId, repo.name)
      setNote(`Synced ${r.data.summary}`)
    } catch (e) { setNote(e.message) } finally { setBusy(null) }
  }
  const toggleLog = async () => {
    if (open === 'log') { setOpen(null); return }
    setOpen('log'); setLog(null)
    try {
      const r = await localReposApi.log(projectId, repo.name, 30)
      setLog(r.data?.commits || [])
    } catch (e) { setLog([]); setNote(e.message) }
  }
  const unlink = async () => {
    if (!confirm(`Unlink ${repo.name} from ${repo.linked.owner}/${repo.linked.repo}? The local repo and the GitHub repo both stay; PRs stop going there.`)) return
    setBusy('unlink')
    try { await localReposApi.unlink(projectId, repo.name); await onChanged() }
    catch (e) { setNote(e.message) } finally { setBusy(null) }
  }
  const folderHref = `/chat?tab=artifacts&folder=${encodeURIComponent(repo.artifact_folder)}`

  return (
    <div className="mb-2 rounded-md border border-gray-800 bg-gray-900">
      <div className="p-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-gray-100">{repo.name}</span>
          <span className="text-xs text-gray-400 inline-flex items-center gap-1"><GitBranch className="w-3 h-3" /> {repo.branch}</span>
          {repo.dirty && <span className="text-xs px-1 rounded bg-amber-900 text-amber-200" title="Uncommitted changes in the workspace (not yet in Artifacts)">uncommitted</span>}
          {repo.linked
            ? <a href={`https://github.com/${repo.linked.owner}/${repo.linked.repo}`} target="_blank" rel="noreferrer"
                 className="text-xs px-1 rounded bg-brand-950 text-brand-300 inline-flex items-center gap-1 hover:underline">
                <Github className="w-3 h-3" /> {repo.linked.owner}/{repo.linked.repo}
              </a>
            : <span className="text-xs px-1 rounded bg-gray-800 text-gray-400">local only</span>}
        </div>
        <div className="text-xs text-gray-400 mt-1 truncate" title={repo.head?.subject}>
          <GitCommit className="w-3 h-3 inline -mt-0.5" /> <code>{repo.head?.sha}</code> {repo.head?.subject}
          {repo.head?.date && <> · <Time value={repo.head.date} /></>}
          {' '}· {repo.commits} commit{repo.commits === 1 ? '' : 's'} · {repo.files} file{repo.files === 1 ? '' : 's'}
        </div>
        <div className="flex flex-wrap gap-2 mt-2">
          <a href={folderHref} className={smallBtn}><FolderOpen className="w-3 h-3" /> Files</a>
          <button onClick={toggleLog} aria-expanded={open === 'log'} className={smallBtn}><GitCommit className="w-3 h-3" /> History</button>
          <button onClick={sync} disabled={busy === 'sync'} className={smallBtn} title="Copy the latest commit into Artifacts again">
            {busy === 'sync' ? <Loader className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />} Sync to Artifacts
          </button>
          {repo.linked
            ? <button onClick={unlink} disabled={busy === 'unlink'} className={smallBtn}>Unlink GitHub</button>
            : <button onClick={() => setOpen(open === 'publish' ? null : 'publish')} aria-expanded={open === 'publish'} className={smallBtn}>
                <Upload className="w-3 h-3" /> Publish to GitHub
              </button>}
        </div>
        {note && <div className="text-xs text-gray-300 mt-2">{note}</div>}
      </div>
      {open === 'log' && (
        <div className="border-t border-gray-800 p-3 max-h-72 overflow-y-auto">
          {log === null && <div className="text-xs text-gray-400 flex items-center gap-2"><Loader className="w-3 h-3 animate-spin" /> Loading…</div>}
          {log && log.map((c) => (
            <div key={c.sha} className="text-xs text-gray-300 py-0.5 flex gap-2">
              <code className="text-gray-400 flex-shrink-0">{c.sha}</code>
              <span className="truncate flex-1" title={c.subject}>{c.subject}</span>
              <span className="text-gray-500 flex-shrink-0"><Time value={c.date} /></span>
            </div>
          ))}
        </div>
      )}
      {open === 'publish' && (
        <PublishForm projectId={projectId} repo={repo}
          onClose={() => setOpen(null)} onDone={async () => { await onChanged() }} />
      )}
    </div>
  )
}


function PublishForm({ projectId, repo, onClose, onDone }) {
  const [connections, setConnections] = useState(null)
  const [connId, setConnId] = useState('')
  const [repos, setRepos] = useState(null)
  const [choice, setChoice] = useState('__new__')
  const [newRepo, setNewRepo] = useState({ name: repo.name, private: true })
  const [sensitive, setSensitive] = useState(null)
  const [confirmSensitive, setConfirmSensitive] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [result, setResult] = useState(null)

  useEffect(() => {
    connectionsApi.list().then((r) => {
      const cs = r.data?.connections || []
      setConnections(cs)
      if (cs.length) setConnId(cs[0].id)
    }).catch((e) => { setError(e.message); setConnections([]) })
  }, [])
  useEffect(() => {
    if (!connId) return
    setRepos(null)
    connectionsApi.listConnectionRepos(connId)
      .then((r) => setRepos(r.data?.repos || []))
      .catch((e) => { setError(e.message); setRepos([]) })
  }, [connId])

  const publish = async () => {
    setBusy(true); setError(null)
    try {
      let owner, name
      if (choice === '__new__') {
        const r = await githubPushApi.createRepo(connId, { name: newRepo.name.trim(), private: newRepo.private })
        owner = r.data.owner; name = r.data.repo
        setChoice(r.data.full_name)
        setRepos((rs) => [{ full_name: r.data.full_name, default_branch: r.data.default_branch, private: r.data.private }, ...(rs || [])])
      } else {
        [owner, name] = choice.split('/')
      }
      const res = await localReposApi.publish(projectId, repo.name, {
        connection_id: connId, owner, repo: name, confirm_sensitive: confirmSensitive,
      })
      setResult(res.data)
      await onDone()
    } catch (e) {
      const d = e.data?.detail
      if (e.status === 409 && d?.sensitive) { setSensitive(d.sensitive); setError(d.message) }
      else setError(e.message)
    } finally { setBusy(false) }
  }

  const field = 'w-full px-2 py-1.5 text-xs bg-gray-800 border border-gray-700 rounded'
  if (result) {
    return (
      <div className="border-t border-gray-800 p-3 text-xs text-gray-200 space-y-1">
        <div>
          Published <b>{repo.name}</b> to{' '}
          <a href={result.html_url} target="_blank" rel="noreferrer" className="text-brand-400 underline">{result.owner}/{result.repo}</a>
          {result.mode === 'initial'
            ? <> as its <code>{result.branch}</code> branch, with the full history.</>
            : <> on branch <code>{result.branch}</code>{result.pr_url && <> - <a href={result.pr_url} target="_blank" rel="noreferrer" className="text-brand-400 underline">pull request</a></>}.</>}
        </div>
        {result.mode === 'merged-unrelated' && <div className="text-gray-400">The GitHub repo already had files, so its history was merged in first.</div>}
        <div className="text-gray-400">From now on, coding tasks on this repo open pull requests there.</div>
        <button onClick={onClose} className={secondaryButton}>Close</button>
      </div>
    )
  }
  return (
    <div className="border-t border-gray-800 p-3 space-y-2">
      {connections && connections.length === 0 ? (
        <div className="text-xs text-gray-400">
          No GitHub accounts connected. <a href="/connections" className="text-brand-400 underline">Add one</a> in Connections first.
        </div>
      ) : (
        <>
          <label className="block text-xs text-gray-400">GitHub account
            <select value={connId} onChange={(e) => { setConnId(e.target.value); setChoice('__new__') }} className={field}>
              {(connections || []).map((c) => <option key={c.id} value={c.id}>{c.account_login ? `@${c.account_login}` : c.id}</option>)}
            </select>
          </label>
          <label className="block text-xs text-gray-400">Repository
            <select value={choice} onChange={(e) => setChoice(e.target.value)} className={field} disabled={!repos}>
              <option value="__new__">Create a new repository…</option>
              {(repos || []).map((r) => <option key={r.full_name} value={r.full_name}>{r.full_name}{r.private ? ' (private)' : ''}</option>)}
            </select>
          </label>
          {choice === '__new__' && (
            <div className="flex items-center gap-3">
              <input value={newRepo.name} onChange={(e) => setNewRepo({ ...newRepo, name: e.target.value })}
                     aria-label="New repository name" className={field} />
              <label className="text-xs text-gray-300 inline-flex items-center gap-1 whitespace-nowrap">
                <input type="checkbox" checked={newRepo.private} onChange={(e) => setNewRepo({ ...newRepo, private: e.target.checked })} /> Private
              </label>
            </div>
          )}
          <div className="text-xs text-gray-400">
            An empty repository gets the whole history on its default branch. If it already has commits, a
            <code> pantheon/…</code> branch and a pull request are opened instead.
          </div>
          {sensitive && (
            <div className="text-xs text-amber-200 space-y-1">
              <div>These files look like they contain credentials:</div>
              <ul className="list-disc ml-5">{sensitive.map((f) => <li key={f}><code>{f}</code></li>)}</ul>
              <label className="inline-flex items-center gap-1">
                <input type="checkbox" checked={confirmSensitive} onChange={(e) => setConfirmSensitive(e.target.checked)} /> Publish them anyway
              </label>
            </div>
          )}
          {repo.dirty && <div className="text-xs text-amber-300">This repo has uncommitted changes; commit them first (ask the agent, or start a coding task).</div>}
          {error && <div className="text-xs text-red-400">{error}</div>}
          <div className="flex justify-end gap-2">
            <button onClick={onClose} className={secondaryButton}><X className="w-3.5 h-3.5" /> Cancel</button>
            <button onClick={publish}
                    disabled={busy || !connId || repo.dirty || (choice === '__new__' && !newRepo.name.trim()) || (sensitive && !confirmSensitive)}
                    className={primaryButton}>
              {busy ? <Loader className="w-3.5 h-3.5 animate-spin" /> : <Upload className="w-3.5 h-3.5" />} Publish
            </button>
          </div>
        </>
      )}
    </div>
  )
}
