import React, { useEffect, useMemo, useState } from 'react'
import { Play,
  GitBranch, GitCommit, RefreshCw, Loader, Upload, Github, X, AlertTriangle, Download, Unlink, ExternalLink, Plus,
} from 'lucide-react'
import { connectionsApi, githubPushApi, localReposApi } from '../api/client'
import Time from './Time'
import { primaryButton, secondaryButton } from './PageHeader'

/**
 * Repo folders: an artifact folder <slug>/<name>/ that is a git repo
 * (workspace repos/local/<name>/, mirrored into the folder on every commit;
 * backend integrations/local_repos.py). Its GitHub remote is optional:
 * publish an unlinked one, or connect (clone) an existing GitHub repo.
 * Used by the Artifacts page; publishing and connecting are only done here,
 * never by the agent.
 */

export const REPO_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/
const smallBtn = 'text-xs px-2 py-1 rounded bg-gray-800 hover:bg-gray-700 text-gray-300 inline-flex items-center gap-1 disabled:opacity-50'
const field = 'w-full px-2 py-1.5 text-xs bg-gray-800 border border-gray-700 rounded'


/** The bar above a repo folder's files: branch, last commit, history, and its GitHub remote. */
export function RepoBar({ projectId, repo, publishOpen, setPublishOpen, onChanged, onPreview }) {
  const [busy, setBusy] = useState(null)
  const [note, setNote] = useState(null)
  const [log, setLog] = useState(null)
  const [showLog, setShowLog] = useState(false)
  useEffect(() => { setNote(null); setShowLog(false); setLog(null) }, [repo.name])

  if (repo.error) {
    return <div className="px-3 py-2 border-b border-gray-800 text-xs text-red-300">{repo.name}: {repo.error}</div>
  }
  const run = async (kind, fn) => {
    setBusy(kind); setNote(null)
    try { await fn() } catch (e) { setNote(e.message) } finally { setBusy(null) }
  }
  const sync = () => run('sync', async () => {
    const r = await localReposApi.sync(projectId, repo.name)
    setNote(`Synced ${r.data.summary}`)
    await onChanged()
  })
  const pull = () => run('pull', async () => {
    const r = await localReposApi.pull(projectId, repo.name)
    setNote(`${r.data.note}. ${r.data.mirror}`)
    await onChanged()
  })
  const unlink = () => {
    if (!confirm(`Unlink ${repo.name} from ${repo.linked.owner}/${repo.linked.repo}? The repo folder and the GitHub repo both stay; pull requests stop going there.`)) return
    run('unlink', async () => { await localReposApi.unlink(projectId, repo.name); await onChanged() })
  }
  const toggleLog = async () => {
    if (showLog) { setShowLog(false); return }
    setShowLog(true); setLog(null)
    try { setLog((await localReposApi.log(projectId, repo.name, 30)).data?.commits || []) }
    catch (e) { setLog([]); setNote(e.message) }
  }
  const gh = repo.linked && `https://github.com/${repo.linked.owner}/${repo.linked.repo}`

  return (
    <div className="border-b border-gray-800 bg-gray-900/60">
      <div className="px-3 py-2 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="inline-flex items-center gap-1 text-gray-100 font-medium"><GitBranch className="w-3.5 h-3.5 text-brand-400" /> {repo.branch}</span>
          {repo.dirty && <span className="px-1 rounded bg-amber-900 text-amber-200" title="The agent has changes in the workspace that aren't committed yet, so they aren't in these files">uncommitted changes</span>}
          <span className="text-gray-400 truncate min-w-0 flex-1" title={repo.head?.subject}>
            <GitCommit className="w-3 h-3 inline -mt-0.5" /> {repo.head?.subject}
            {repo.head?.date && <> · <Time value={repo.head.date} /></>}
            {' '}· {repo.commits} commit{repo.commits === 1 ? '' : 's'}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button onClick={toggleLog} aria-expanded={showLog} className={smallBtn}><GitCommit className="w-3 h-3" /> History</button>
          <button onClick={sync} disabled={!!busy} className={smallBtn} title="Copy the latest commit into these files again">
            {busy === 'sync' ? <Loader className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />} Re-sync
          </button>
          {onPreview && (
            <button onClick={onPreview} className={smallBtn} title="Run index.html with the folder's CSS, JS and images">
              <Play className="w-3 h-3" /> Preview
            </button>
          )}
          <span className="ml-auto" />
          {repo.linked ? (
            <>
              <a href={gh} target="_blank" rel="noreferrer" className="text-xs text-brand-300 hover:underline inline-flex items-center gap-1">
                <Github className="w-3 h-3" /> {repo.linked.owner}/{repo.linked.repo} <ExternalLink className="w-3 h-3" />
              </a>
              <button onClick={pull} disabled={!!busy} className={smallBtn} title="Bring in commits made on GitHub">
                {busy === 'pull' ? <Loader className="w-3 h-3 animate-spin" /> : <Download className="w-3 h-3" />} Pull
              </button>
              <button onClick={unlink} disabled={!!busy} className={smallBtn}><Unlink className="w-3 h-3" /> Unlink</button>
            </>
          ) : (
            <button onClick={() => setPublishOpen(!publishOpen)} aria-expanded={publishOpen} className={smallBtn}>
              <Upload className="w-3 h-3" /> Publish to GitHub
            </button>
          )}
        </div>
        {note && <div className="text-xs text-gray-300">{note}</div>}
      </div>
      {showLog && (
        <div className="border-t border-gray-800 px-3 py-2 max-h-60 overflow-y-auto">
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
      {publishOpen && !repo.linked && (
        <PublishForm projectId={projectId} repo={repo} onClose={() => setPublishOpen(false)} onDone={onChanged} />
      )}
    </div>
  )
}


function Modal({ title, onClose, children }) {
  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  return (
    <div className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4" onClick={onClose}>
      <div role="dialog" aria-label={title} className="w-full max-w-lg bg-gray-950 border border-gray-800 rounded-lg shadow-xl max-h-[90vh] overflow-y-auto"
           onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-800">
          <div className="text-sm font-semibold">{title}</div>
          <button aria-label="Close" onClick={onClose} className="text-gray-400 hover:text-gray-200"><X className="w-4 h-4" /></button>
        </div>
        <div className="p-4 space-y-3 text-xs">{children}</div>
      </div>
    </div>
  )
}


/** New repo: an empty one, or (folder given) make that top-level folder a repo. */
export function NewRepoModal({ projectId, folderName = null, onClose, onDone }) {
  const [name, setName] = useState(folderName || '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const go = async () => {
    const n = name.trim()
    if (!REPO_NAME_RE.test(n)) { setError("Use letters, digits, '.', '_' or '-' (e.g. MazeGame)."); return }
    setBusy(true); setError(null)
    try {
      const r = folderName ? await localReposApi.fromFolder(projectId, n) : await localReposApi.create(projectId, n)
      await onDone(r.data?.info?.artifact_folder || r.data?.artifact_folder)
    } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  return (
    <Modal title={folderName ? `Make ${folderName} a repo` : 'New repo'} onClose={onClose}>
      <p className="text-gray-300">
        {folderName
          ? <>Its files become the first commit. From then on the folder keeps a git history: the agent commits to it,
              every commit shows up here with versions, and you can publish it to GitHub.</>
          : <>An empty git repo shown as a folder here. The agent and coding tasks write code in it; every commit shows
              up in the folder. You can publish it to GitHub later, with its history.</>}
      </p>
      {!folderName && (
        <input autoFocus value={name} onChange={(e) => setName(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter') go() }}
               placeholder="Name, e.g. MazeGame" aria-label="Repo name" className={field} />
      )}
      {error && <div className="text-red-400">{error}</div>}
      <div className="flex justify-end gap-2">
        <button onClick={onClose} className={secondaryButton}>Cancel</button>
        <button onClick={go} disabled={busy || !name.trim()} className={primaryButton}>
          {busy ? <Loader className="w-3.5 h-3.5 animate-spin" /> : <GitBranch className="w-3.5 h-3.5" />} {folderName ? 'Make it a repo' : 'Create'}
        </button>
      </div>
    </Modal>
  )
}


/** Connect GitHub repo: clone it into a new repo folder linked to it. */
export function ConnectRepoModal({ projectId, onClose, onDone }) {
  const [connections, setConnections] = useState(null)
  const [connId, setConnId] = useState('')
  const [repos, setRepos] = useState(null)
  const [filter, setFilter] = useState('')
  const [pick, setPick] = useState(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  useEffect(() => {
    connectionsApi.list().then((r) => {
      const cs = r.data?.connections || []
      setConnections(cs)
      if (cs.length) setConnId(cs[0].id)
    }).catch((e) => { setError(e.message); setConnections([]) })
  }, [])
  useEffect(() => {
    if (!connId) return
    setRepos(null); setPick(null)
    connectionsApi.listConnectionRepos(connId)
      .then((r) => setRepos(r.data?.repos || []))
      .catch((e) => { setError(e.message); setRepos([]) })
  }, [connId])
  const visible = useMemo(() => {
    const f = filter.toLowerCase()
    return (repos || []).filter((r) => !f || r.full_name.toLowerCase().includes(f) || (r.description || '').toLowerCase().includes(f))
  }, [repos, filter])

  const connect = async () => {
    const [owner, repo] = pick.full_name.split('/')
    setBusy(true); setError(null)
    try {
      const r = await localReposApi.clone(projectId, { connection_id: connId, owner, repo, name: name.trim() || repo })
      await onDone(r.data?.info?.artifact_folder)
    } catch (e) { setError(e.message) } finally { setBusy(false) }
  }

  return (
    <Modal title="Connect GitHub repo" onClose={onClose}>
      <p className="text-gray-300">
        Copies the repository into a repo folder here, with its history. The agent and coding tasks work in it and open
        pull requests on GitHub; Pull brings in changes made there.
      </p>
      {connections && connections.length === 0 ? (
        <div className="text-gray-400">No GitHub accounts connected. <a href="/connections" className="text-brand-400 underline">Add one</a> in Connections first.</div>
      ) : (
        <>
          <label className="block text-gray-400">GitHub account
            <select value={connId} onChange={(e) => setConnId(e.target.value)} className={field}>
              {(connections || []).map((c) => <option key={c.id} value={c.id}>{c.account_login ? `@${c.account_login}` : c.id}</option>)}
            </select>
          </label>
          <input value={filter} onChange={(e) => setFilter(e.target.value)} placeholder={`Filter ${repos?.length ?? ''} repos…`}
                 aria-label="Filter repositories" className={field} />
          <div className="max-h-64 overflow-y-auto rounded border border-gray-800 divide-y divide-gray-800">
            {repos === null && <div className="p-3 text-gray-400 flex items-center gap-2"><Loader className="w-3 h-3 animate-spin" /> Loading repos…</div>}
            {repos && visible.length === 0 && <div className="p-3 text-gray-400 italic">No repos match.</div>}
            {visible.map((r) => (
              <button key={r.full_name} onClick={() => { setPick(r); setName(r.full_name.split('/')[1]) }}
                      className={`w-full text-left px-3 py-2 flex items-center gap-3 hover:bg-gray-800 ${pick?.full_name === r.full_name ? 'bg-brand-950' : ''}`}>
                <div className="min-w-0 flex-1">
                  <div className="font-medium text-gray-200 truncate">{r.full_name}</div>
                  {r.description && <div className="text-gray-400 truncate">{r.description}</div>}
                </div>
                {r.private && <span className="px-1 bg-gray-800 rounded text-gray-400">private</span>}
              </button>
            ))}
          </div>
          {pick && (
            <label className="block text-gray-400">Folder name
              <input value={name} onChange={(e) => setName(e.target.value)} aria-label="Folder name" className={field} />
            </label>
          )}
          {error && <div className="text-red-400">{error}</div>}
          <div className="flex justify-end gap-2">
            <button onClick={onClose} className={secondaryButton}>Cancel</button>
            <button onClick={connect} disabled={busy || !pick || !REPO_NAME_RE.test(name.trim())} className={primaryButton}>
              {busy ? <Loader className="w-3.5 h-3.5 animate-spin" /> : <Github className="w-3.5 h-3.5" />} Connect
            </button>
          </div>
        </>
      )}
    </Modal>
  )
}


/** GitHub button on a plain (non-repo) folder: make it a repo and publish, or push the files once. */
export function FolderGitHubChoice({ folderName, canBeRepo, onMakeRepo, onPushOnce, onClose }) {
  return (
    <Modal title={`${folderName} to GitHub`} onClose={onClose}>
      <button onClick={onMakeRepo} disabled={!canBeRepo}
              className="w-full text-left p-3 rounded border border-gray-800 hover:border-brand-700 hover:bg-gray-900 disabled:opacity-50 disabled:hover:border-gray-800">
        <div className="text-gray-100 font-medium flex items-center gap-1.5"><GitBranch className="w-3.5 h-3.5" /> Make it a repo, then publish</div>
        <div className="text-gray-400 mt-1">
          {canBeRepo
            ? 'The folder keeps a git history and stays linked to the GitHub repo: the agent can open pull requests there.'
            : 'Only a top-level folder whose name is letters, digits, ".", "_" or "-" can be a repo.'}
        </div>
      </button>
      <button onClick={onPushOnce} className="w-full text-left p-3 rounded border border-gray-800 hover:border-brand-700 hover:bg-gray-900">
        <div className="text-gray-100 font-medium flex items-center gap-1.5"><Upload className="w-3.5 h-3.5" /> Push the files once</div>
        <div className="text-gray-400 mt-1">One commit with these files, on a new branch with a pull request. Nothing is linked.</div>
      </button>
    </Modal>
  )
}


export function PublishForm({ projectId, repo, onClose, onDone }) {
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
        <div className="text-gray-400">From now on, the agent and coding tasks open pull requests there, and Pull brings in changes made on GitHub.</div>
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
