# Pantheon Usage Guide

A practical guide to getting the most out of your Pantheon agent. This covers how to drive the agent effectively via the web UI, the messaging bots (Telegram, Slack, Discord, Matrix, Mattermost), and autonomous tasks.

## 1. Projects

Projects are Pantheon's unit of isolation. Each project has its own:

- Artifacts (saved documents, code, sources and uploads; see §5)
- Workspace (scratch files on disk for commands and the repo checkout)
- Memory (episodic, semantic, graph and archival notes — none of it leaks between projects)
- Conversations, background tasks and repo folders (code with a git history, optionally on GitHub)
- Personality (soul.md — how the agent speaks and thinks in that context), or the global one

MCP servers, LLM routes, skills and About you are global: every project sees the same ones (skills can be disabled per project).

**Rule of thumb:** one project per domain or long-running initiative. Don't use a single project for unrelated work — it pollutes memory and makes recall noisy.

Switch projects from the sidebar in the web UI, or via `/project <name>` in a messaging bot (`!project` on Matrix).

**Export / import:** a project's export (Projects page, download icon) can include its metadata, memory (conversations, notes, semantic memory, graph), files (workspace, personality, notes), artifacts (with every version and their stored files) and scheduled tasks. Preview shows the counts before you download. Importing an export next to the project it came from makes a full copy with its own ids.

**Deleting a project** removes everything in it: conversations and messages, memory notes, semantic memory and search vectors, graph, artifacts (and their stored files, unless another project uses the same file), workspace files, background jobs and scheduled tasks, project settings and chat-channel mappings to it. The dialog lists what will be deleted with counts, offers to download an export first, and only deletes after you tick "I understand…". A project with a task still running can't be deleted until the task is cancelled. The default project can't be deleted.

### Example Project Setup
* **Project 1: `semiconductor-research`**: Dedicated to market research on chip manufacturing. Contains spec sheets, company filings, and news articles.
* **Project 2: `fitness-coach`**: Dedicated to personal health and training.
If you ask the agent in `fitness-coach` for a workout plan, it will not recall any information about chip manufacturing from `semiconductor-research`, keeping context perfectly clean.

## 2. Personality and presets

The agent's identity is `soul.md` and its working rules are `agent.md`, both edited in **Settings → Personality**. An `agent.md` you never edited follows Pantheon's bundled version on updates; once you edit it, your version is kept. Every project follows the **global** personality, including your later edits to it, until you give the project its own.

- **Presets** (Hermes, Athena, Mnemosyne, …) are ready-made `soul.md` voices. Applying one to a project is a one-time copy. The global **Key Commitments** (never fabricate, flag uncertainty, …) are always appended.
- **Where to apply:** in Settings → Personality with the project as the scope, in the project's **Settings** tab (Personality), or on its card in Projects.
- **Use global:** removes the project's copy, so it follows the global personality again.
- **Save as preset:** snapshots the current `soul.md` so you can reuse it. Delete your own presets from the same picker.

New projects follow the global personality unless you pick a preset when creating them.

### About you, reply style and writing voices

**Settings → About you** is about *you*, where Personality is about the agent. It applies to every project.

- **About you:** a few lines on who you are, what you work on and what you already know. It goes into every conversation (up to 4,000 characters), so the agent can pitch its answers.
- **Reply style:** reply length (Short, Normal, Detailed) for the web chat and each messaging bot, and formatting for the bots (Automatic, Plain text, Markdown), each with optional per-app settings. Automatic means plain text in Telegram, Slack and Matrix, which show the bot's replies without rendering Markdown, and Markdown in Discord and Mattermost; plain-text replies have any Markdown the model still wrote removed before sending. The web chat always shows Markdown. Background tasks ignore the reply style; drafts and documents you ask for keep their full length. The local 9B model follows Short loosely: about a third of its normal length rather than a few sentences.
- **Writing voices:** your own writing styles, each with notes (including words or phrases to avoid) and pasted samples of your writing. When you ask for a post, email, letter or article, the agent calls `writing_voice` and imitates the voice you name (or your default voice): it reads excerpts of the three newest samples and can open a whole one. Three to five samples of 200+ words, on different topics, work best.

## 3. Talking to the agent effectively

### Be specific about anaphora
The agent's tool layer has no implicit handle on your previous messages or its own. When you say "save this" or "remember that observation", it's reliable to either:

- Name the target explicitly: *"Save your previous response verbatim to `ANALYSIS/2026-04-07-ai-maturity.md`."*
- Or rely on `save_last_response` (see §5), which interprets self-references automatically.

### Give paths, not just verbs
*"Write a note"* is ambiguous. *"Write a note to `research/notes/hbm-supply-chain.md`"* produces exactly what you want.

### Chain tools in one prompt
The agent can execute multiple tools per turn. *"Search for X, then save a summary to `research/X-summary.md`"* is usually faster than doing it in two turns.

### Chat slash commands
The web chat understands two kinds of leading `/` command:

- **`/<skill-slug> [args]`** — run an installed skill explicitly (typing `/` opens the skill picker; `_` and `-` are interchangeable).
- **`/model <class|auto> [message]`** — pin this conversation to a model class: `agent`, `quick`, `code`, `long_context` or `vision`. `/model auto` returns to automatic routing; `/model` alone shows the current pin. The `/` menu lists these as `/model …` entries, and while a conversation is pinned a **Mode** chip above the chat input shows it; its × returns to Auto. The pin is remembered per project in the browser. Pins last until the backend restarts, and a class only takes effect if it has its own route under Settings → LLMs → Model routing.

### Automatic model routing

Routing is manual unless you turn auto routing on in **Settings → LLMs → Model routing**. With it on, Pantheon builds each task class's route from the models you opted in (**Settings → LLMs → Model registry**) and a routing profile that says what a good fit means to you: Balanced, Frugal, Private, Urgent or one of your own (weights for quality, cost, local, speed and reliability). Models you pin come first. Try **Shadow** first: it logs what auto routing would have picked while your manual routes keep serving, and **Preview** shows the route it would build now.

- **Opting in.** No model is used until you opt it in. Opting in a local endpoint also lets models that appear on it later join on their own; a cloud endpoint's new models wait for you.
- **Per conversation.** The **Routing** control above the chat input sets this conversation to Auto or Manual, or to one fixed model, and sets its sensitivity.
- **Sensitivity.** Public, internal (the default), confidential or restricted. It's a hard limit: restricted work only goes to local models, and if none is opted in the call fails rather than reach a cloud model.
- **API tasks** can send `"routing": {"mode": "auto", "sensitivity": "confidential"}` with `POST /api/jobs` or `/api/tasks`.
- embed and rerank never change automatically, since switching them corrupts stored vectors.

## 4. Memory

Pantheon keeps several kinds of memory per project:

- **Episodic** — chat history, task logs and dated notes: who said what, when
- **Semantic** — embedded chunks of your artifacts and indexed workspace files, plus facts the agent was asked to remember
- **Graph** — entities and their relationships, extracted from sources, artifacts and conversations
- **Archival** — markdown notes and a project summary that you keep in Memory → Archival. Recall doesn't search them; they are for you.
- **Working** — the current conversation itself; not stored separately

When you want the agent to remember something across sessions, ask it to `remember` it. It picks a tier: `semantic` for a fact to find by meaning later, `episodic` for a dated note about this conversation, `graph` to pull out the entities and relationships. *"Remember in semantic memory that…"* makes the choice explicit.

To recall, say *"what do you know about X"* — the agent searches semantic, episodic and graph memory with its `recall` tool. You can also use `/memory <query>` in a messaging bot. Recall runs on every chat turn anyway (unless you turn it off in Project Settings), so you don't need magic phrases to reach earlier work.

How automatic recall behaves:

- It searches semantic, episodic and graph memory for things related to your message, reranks them, and leaves out ones the reranker scores as unrelated (`RECALL_MIN_RELEVANCE`, default 0.05). Small talk gets no memories at all. It also skips messages from the current conversation, because the agent can already see those.
- The agent sees each memory labelled by where it came from: `[note]` (things you asked it to remember, indexed sources), `[user said]` (something you said in an earlier chat), `[your earlier reply]` (its own past answer, which may be out of date) and `[graph]`. For anything time-sensitive, like latest versions, prices or news, it is told to use its tools even when a memory seems to answer.
- Memories and the current time are added to your newest message, not to the system prompt. The long, unchanging part of the prompt therefore stays identical from turn to turn, and local model servers (llama.cpp, vLLM) can reuse their cache for it, which makes replies noticeably faster.

**Long conversations:** each turn sends only the newest part of the chat that fits `HISTORY_TOKEN_BUDGET` (by default a quarter of the model's context window, at most 24K tokens). Older turns drop out in blocks of about 10 turns, so the model server can keep reusing its cache between drops. They aren't forgotten: when your message relates to an earlier turn, recall repeats that turn next to your message, labelled `[earlier in this chat, ...]`. It does the same for relevant turns still in the history but far back, because small models tend to miss facts in the middle of a long prompt. Asking "did I mention X earlier?" works the same way.

## 5. Artifacts and the workspace

Two places hold files, and they are not interchangeable:

- **Artifacts** (the Workspace's Artifacts tab; its scope toggle shows every project) are what you keep: versioned, searchable by recall, previewable, downloadable as a zip, buildable with `run_build` and pushable to GitHub. Saved answers, ingested sources, generated images, code and documents the agent writes for you, files you upload on the Artifacts page and chat attachments all land here. Text artifacts are indexed for recall automatically; uploaded images get a background vision/OCR pass. Binary uploads such as PDFs are stored but not indexed by themselves (ingest a PDF with `ingest_source`, or index it from the workspace).
- **The workspace** is scratch space on disk (`data/workspace` for the default project, `data/projects/<id>/workspace` for others): where `run_command` and `code_execute` run, where repo folders keep their git repositories (`repos/local/`), where `download_file` and bot `/note` captures land. It isn't indexed unless you ask the agent to *"index the workspace"*, and you can't download, build or push it from the UI.

If something you want ended up in the workspace, copy it over (Artifacts page → workspace button → **Copy to Artifacts**, below).

### Saving the agent's own output

A common pattern: the agent produces a long analysis, and you want to file it. Use any of these:

- **"Save your last response to `ANALYSIS/<filename>.md`"** — routes through the `save_last_response` tool, which reads the previous assistant message directly and saves it as an artifact.
- **"Add this observation as a trend in the ANALYSIS folder"** — the agent interprets "this/that/above" as a reference to its own last message and will not ask you to paste it back.
- **Control the scope and transform.** `save_last_response` accepts `history_count` and `mode`, so you can say:
  - *"Save the last 5 messages verbatim to `notes/session.md`"*
  - *"Summarize the last 3 messages and save to `ANALYSIS/ai-maturity-summary.md`"* (`mode=summarize`)
  - *"Research the last observation further and save the expanded note to `research/hbm-deep-dive.md`"* (`mode=research` — runs a web search pass and asks the model to write an enriched briefing)
  - *"Save the last response as a bulleted action-items list to `todos.md`"* (`mode=custom` with your own transform prompt)
- For .md files, a YAML frontmatter block (title, date, mode, source_messages, tags, source) and a title heading are added automatically.

#### Example chat exchange
> **User**: *Provide a high-level summary of the architectural tiers of Pantheon.*
> **Agent**: *(Outputs the detailed memory and runtime architecture...)*
> **User**: *Save that response verbatim to docs/memory_tiers.md with title 'Memory Tiers Overview' and tags 'architecture, docs'*
> 
> *The agent calls `save_last_response` with path=`docs/memory_tiers.md` and saves a markdown artifact (Artifacts page) with automatic frontmatter:*
> ```markdown
> ---
> title: Memory Tiers Overview
> date: 2026-05-30
> mode: verbatim
> source_messages: 1
> tags: [architecture, docs]
> source: agent_response
> ---
>
> # Memory Tiers Overview
>
> (The detailed architectural breakdown is written here verbatim)
> ```

### Code and apps

When you ask for an app, a script, a package or a project, the agent saves its files as artifacts under one folder named for the project, so you can download the folder as a zip, build it (`run_build`, see [builds.md](builds.md)) and push it to GitHub. If a `create_task` plan writes such files with `write_file` (the workspace, which you can't download, build or push), the plan is switched to `save_to_artifact` before you approve it, and the agent tells you. A code or document file the agent writes to the workspace anyway (outside `tmp/`, `build/` and similar folders) is also saved as an artifact at the same path.

Files that already ended up in the workspace can be copied over: on the Artifacts page, the workspace button next to **Upload** opens the project workspace; **Copy to Artifacts** on a folder copies it, under its own name, into the project's artifacts. Copying again updates those artifacts with a new version.

**iPhone/iPad apps:** the bundled `/ios-app` skill builds an app as an Xcode-ready folder: the logic in a Swift package with tests (checked with `run_build` when a builder is configured), the SwiftUI app, and an [XcodeGen](https://github.com/yonaskolb/XcodeGen) `project.yml` instead of a hand-written `.xcodeproj`. After downloading: `xcodegen generate` in the folder, then open the generated project. The README the skill writes also explains how to open it without XcodeGen. Use it with `/ios-app …` in chat, or ask for a background task and the agent can attach the skill to it.

### Pushing artifacts to GitHub

### Repo folders

Code is kept in **repo folders**: an artifact folder that is also a git repository, one per coding project (stored at `repos/local/<name>/` in the project workspace). In the Artifacts folder list they have a branch icon instead of a folder. They are made by:

- **The agent.** Coding tasks work in the repo folder you name (*"build it in a repo called MazeGame"*), else the project's GitHub-linked one, else its only one, else a new one named after the task (e.g. `maze-game-development`). In chat, the agent creates one with `git_sync_repo(repo="MazeGame")`. The git tools and `run_command` work in it: branches, commits, merges and tests.
- **You, on the Artifacts page, with the Repo button:** **New repo** (empty), **Make <folder> a repo** (a top-level folder whose files become the first commit), or **Connect GitHub repo**, which copies a repository from one of your GitHub connections, with its history, into a new repo folder linked to it.

How they work:

- **Every commit shows up as files in the folder.** Each changed file gets a new version, and files deleted in the repo are removed. So the code can be opened, downloaded as a zip, built with `run_build` and pushed like any folder. Changes the agent hasn't committed aren't shown, and when a coding task ends its leftover changes are committed for it.
- **Selecting a repo folder shows its repo bar** above the files: the branch, the last commit, **History** (the commits) and **Re-sync** (copy the latest commit again). The right side shows its GitHub remote.
- **Publish to GitHub** (an unlinked repo folder's bar, or the GitHub button) pushes the whole history to a repository on one of your GitHub connections, or to a new one it creates. An empty repository gets it on its default branch. A repository that already has commits gets a `pantheon/<name>-<time>` branch and a pull request; if its history is unrelated, it is merged in first, and the publish stops if that merge conflicts. Files that look like credentials need confirming.
- **A linked repo folder** (published or connected) shows `owner/repo` with **Pull** (bring in commits made on GitHub; fast-forward only, so local commits that aren't on GitHub are kept) and **Unlink** (removes the link and keeps both repos). The agent fetches it with `git_sync_repo`, coding tasks work on a branch and open pull requests there, and with one linked repo folder in the project the `github` tool reads that repository. Only you can publish or connect; the agent can't.
- Projects that had a GitHub repo bound in older versions (the Repository tab) got it as a linked repo folder named after the repository, automatically.
- Project exports carry the code as artifacts, but not the git history (see Limits).

### Previewing web pages

An HTML artifact can run as a page. Open it and pick the **Preview** tab, or use the **Preview** button on a folder (in a repo folder's bar, or the ▶ icon in a plain folder's toolbar) that has an `index.html`. The page gets the folder's CSS, JavaScript (including ES modules), images, sounds and data files, so a plain HTML/CSS/JS project such as a browser game runs as it is. The toolbar can run it again (after you save changes), open it full size, or open it in a new tab. Links to the folder's other `.html` pages open there too.

- It shows the saved files, so save an edit first. In a repo folder, that means the last commit.
- It runs sandboxed: the page's scripts work but can't see your Pantheon session or call Pantheon. It can still load things from the internet, as a web page would.
- Projects that need a build step (npm packages, React/Vite, TypeScript) or a server can't run here; a note says so when a page imports packages. Files over 8 MB (24 MB in all) are left out.

### Pushing artifacts to GitHub

A folder of artifacts (or a set of selected files) can be committed to a GitHub repository in one go. It needs a GitHub connection: a personal access token with write access to the repo, added under Connections → GitHub. To create repositories from Pantheon, the token also needs the `repo` scope (classic) or Administration write (fine-grained).

- **From the Artifacts page.** Select a folder and press the GitHub button next to the download button (on a plain folder it asks whether to make the folder a repo and publish it, or push the files once), or select files and choose **Push to GitHub**. Pick a repo on the connection, or **Create a new repository** (private by default, with a README so it has a first commit). By default the files go to a new branch (`pantheon/<folder>-<date>`) and a pull request is opened. **Push straight to `main`** commits to the default branch instead, with no pull request. **Folder in the repository** puts the files under a subfolder. **Delete files in that repository folder that aren't in this push** makes the repo folder match exactly; it needs a subfolder, so it never touches the rest of the repo.
- **From chat.** *"Push the SpiderKit folder to GitHub"* runs `github(action="push_artifacts", folder="SpiderKit/")` on the project's GitHub-linked repo folder's repository. The agent always pushes to a new branch and opens a pull request. It never pushes to the default branch or deletes files, and it only does this in a chat you are driving, never in a background task.

Each push is one commit made through GitHub's API (no clone). Files that already match the branch aren't uploaded again, and pushing the same folder twice reuses the open pull request. Pantheon remembers what was pushed where, and the dialog shows how many files changed since the last push. Files that look like credentials (`.env`, private keys, `id_rsa`, tokens in the text) need an extra confirmation on the Artifacts page, and the agent refuses to push them. Limits per push: 1,000 files, 50 MB.

## 6. Web search and the browser

### When the agent searches

**"What's the latest version of X?"** When a search asks about a product's version, `web_search` also returns that product's release table from endoflife.date, or, for projects released on GitHub, its newest stable release (newer pre-releases are flagged as not stable). These sit above the search snippets, which are often months old. The lookup sends only the product name. Turn it off with `SEARCH_RELEASE_FACTS=false`.

**New or unfamiliar names:** if you ask what something is, or ask the agent to use, set up or switch to something with a capitalised or camel-case name, such as "What is Jev?" or "use Jev to…", and its first draft didn't search the web, Pantheon searches "What is <name>?" before it answers. The same check applies to time-sensitive questions (`AGENT_FORCE_SEARCH`); when a connected MCP server has a tool for the topic (a weather server for a forecast), the agent gets to call that first and the web search only happens if it looked nothing up. The agent guide also tells it to check that a product can actually do what you're asking before giving setup steps.

**Sources:** when an answer relies on web results, it ends with a **Sources** list. If the agent doesn't write one, Pantheon appends up to two result URLs whose text actually contains the answer's main fact (the version, name or value it gives). Turn it off with `ANSWER_SOURCES=false`.

**Big research requests:** a request that covers many items ("5 states at a time", "state by state", "all 50 states") isn't answered in one reply. The agent finds the list, then proposes a **research task** (Tasks tab) that researches each item separately, writes a note per item with its sources (or "not found"), and builds a summary from those notes in `research/<topic>/`. Approve it to run; you can cancel it between items, and running it again reuses the notes it already has. Long, instruction-style requests get a proper search query written for them instead of being searched word for word.

**Follow-ups:** a short follow-up in a conversation about current facts ("and AMD?", "can you do the same for the House?") is looked up too, with a search the agent writes from the conversation, so it isn't answered from the model's memory. Acknowledgements ("thanks") and requests to reshape the last answer ("summarize that") aren't. In chat the agent makes at most `AGENT_WEB_BUDGET` (12) web lookups per message, then answers from what it found and says what it couldn't verify. A reply that hits the model's length limit says it was cut off.

**Speed:** questions that have to be looked up (time-sensitive questions or an unfamiliar name) search right away, before the model's first step; version questions use the plain question as the query, other time-sensitive ones get the current month and year added. With `AGENT_THINKING`, the model stops thinking once it has tool results, except in the round right after that first search, and a reply it had left inside its reasoning is streamed. Settings: `AGENT_PRE_SEARCH`, `AGENT_THINKING_AFTER_TOOLS`.

**Links you paste:** a URL in your message (up to three) is opened before the agent starts its answer, so a summary or answer is based on the page itself, not on what the model already believes. Turn off with `AGENT_PREFETCH_URLS=false`.

**Small local models:** if the agent answers current-fact questions from memory instead of searching, set `AGENT_THINKING=true`. The agent model then reasons before acting; the server must accept `chat_template_kwargs` (llama.cpp and vLLM do). In one test with a 9B model it searched on 14 of 14 such questions instead of 8.

### Search provider chain
Pantheon's `web_search` tool walks a configurable chain of providers (default: **SearXNG → Brave → DuckDuckGo**; Brave is skipped until it has an API key). It falls through to the next provider on any of:

- HTTP error / network failure
- Empty result set (HTTP 200 but zero hits)
- Exhausted daily or monthly quota (tracked locally per provider)
- Rate-limit cap (per-provider RPS, e.g. Brave free tier = 1 req/sec)

Configure the chain in **Connections → Web search**: reorder providers, set per-provider daily/monthly limits and RPS caps, add API keys, enable/disable individual providers, and watch live usage progress bars. Reset counters at the start of each billing cycle. Results are cached for 10 minutes per query so retry loops don't burn quota.

When a fallthrough happens, the result is prefixed with a one-line trace like `[searched via ddg — fallthrough: brave: skipped (monthly quota 2000 reached); searxng: error (HTTPError)]` so you (and the agent) can see exactly why a provider was skipped.

Pantheon also ships with:

- `web_search` — Walks a configurable chain of search providers including:
  - **SearXNG** (local dockerized proxy search)
  - **Brave Search** (requires Brave API key)
  - **DuckDuckGo** (scraped fallback, free)
  - **Tavily Search** (API-optimized search for LLMs)
  - **Google Custom Search** (requires Custom Search Engine ID + Custom Search JSON API Key)
  - **Bing Web Search** (requires Bing Web Search API Key)
  - **Wikipedia** (returns structured Wiki summaries and articles)
- `web_fetch` — reads a page as markdown **without saving it**. To keep a source (indexed, searchable, linked into the graph), use `ingest_source` instead.
- **Browser tools** (if you installed with `--with-browser`) — Playwright-backed `browser_open`, `browser_read`, `browser_click`, `browser_type`, `browser_screenshot`, `browser_close`. Use these for JavaScript-heavy sites, logged-in pages, or multi-step interactions. The browser session persists per project across tool calls.

Set `BROWSER_HEADLESS=false` in `.env` to watch the browser drive itself during debugging.

## 7. Background tasks and approval

Ask the agent to do something in the background, on a schedule, or over a long list, and it creates a task with `create_task`:

- `schedule: "now"` — run once, right away (after approval)
- `schedule: "delay:30"` — run once, 30 minutes from now
- `schedule: "interval:60"` — every 60 minutes
- `schedule: "0 9 * * *"` — daily at 9 AM (cron)

**Every task starts as a proposal.** The agent writes a step-by-step plan naming the tools each step uses, and the task waits, paused, in the chat's **Tasks** tab until you **Approve** it (you can edit the plan first, or **Run now**). The only exception: in the web chat, after you have explicitly approved the plan in the conversation, the agent may schedule it directly. Tasks proposed from a messaging bot or from another background task always wait for approval in the web UI.

Kinds of task:

- **Autonomous task** (default): the agent works through the plan once per run, optionally with a skill (`/daily-digest` …). Multi-part work keeps a task ledger artifact so a re-run resumes instead of starting over.
- **Research batch:** a list researched one item at a time, with a sourced note per item and a summary (see "Big research requests" in §6).
- **Iteration loop:** repeated execute/review turns until the reviewer says it's done or `max_turns` is reached.
- **Coding task:** a coding agent writes code in a **repo folder** (see Repo folders) and, when it is linked to GitHub, works on a new branch and opens a pull request. It runs commands on the host, so it starts immediately, without a proposal, and only from the web chat.
- **Autoresearch:** `/autoresearch` mutates one workspace file against a benchmark command and keeps only improvements (web chat only).

A finished task posts its result into the conversation it came from. Background tasks can't run host commands (`run_command`, `code_execute`, `git_*`) unless `AGENT_HOST_EXEC=always`. In a messaging bot, `/task <description>` is you giving the order directly: it runs right away, without a plan, and with the same limits as the bot itself (no host commands, no deleting artifacts, no pushing to GitHub). Ask for those in the web chat.

To hear from a long-running task on your phone, include it in the description (*"…and message me on Telegram when done"*): the `send_telegram` tool posts to every chat in `telegram_allowed_chat_ids`. It only works for Telegram, and only while the Telegram bot is running; otherwise nothing is sent.

### Examples of Autonomous Tasks
* **Weekly Market Briefing**
  * **Description**: *"Every Monday, search for recent updates on High Bandwidth Memory (HBM) supply chains, summarize the top 3 news items, save the report as an artifact at `research/weekly-hbm-report.md`, and notify me on Telegram with the summary."*
  * **Schedule**: `"0 9 * * 1"` (Cron expression for every Monday at 9 AM)
* **Daily Release Watch**
  * **Description**: *"Check the releases page of GitHub repository 'ollama/ollama', ingest any new release notes via the github/release adapter, index it into memory, and alert me if a new version is released."*
  * **Schedule**: `"interval:1440"` (every 24 hours/1440 minutes)

## 8. Messaging bots

Pantheon ships five messaging adapters: **Telegram, Slack, Discord, Matrix and Mattermost**. Configure them in **Settings → Channels** (stored in the vault) or via `.env` (`TELEGRAM_*`, `SLACK_*`, `DISCORD_*`, `MATRIX_*`, `MATTERMOST_*`).

**Allowlists are deny-by-default.** An empty `telegram_allowed_chat_ids`, `slack_allowed_channel_ids`, `discord_allowed_guild_ids`, `matrix_allowed_room_ids` or `mattermost_allowed_channel_ids` means *nobody* can talk to that bot. Messages from unlisted chats are ignored and logged with the ID to add.

All five support the same commands (`/project`, `/projects`, `/status`, `/files`, `/task`, `/memory`, `/note`) plus plain-text chat. Matrix uses a `!` prefix (`!project`), Mattermost accepts `!` or `/`. Bots run as background contexts, so host-exec tools (`run_command`, `code_execute`, `git_*`, `start_autoresearch`) are off there unless `AGENT_HOST_EXEC=always`, and tasks the agent proposes from a bot wait for approval in the web UI. Setup details per platform: [messaging.md](messaging.md).

### Telegram

After setting the bot token and allowed chat IDs, your bot supports:

| Command | Description |
|---|---|
| `/start` | Greeting + help |
| `/chat <text>` | Chat with the agent (same as plain text) |
| `/project <name>` | Switch active project |
| `/projects` | List projects |
| `/status` | Agent status |
| `/files` | List workspace files |
| `/task <desc>` | Schedule autonomous task |
| `/memory <query>` | Search memories |
| `/note [text]` | Save message (or attachment) as a note in the project |
| *(plain text)* | Chat with the agent |

### `/note` — capture anything on the go
`/note` is a fast-capture command. On Telegram and Discord, anything you send with it lands in `<project>/workspace/notes/`. On Slack, Matrix and Mattermost, `/note <text>` saves the text to semantic memory only.

On Telegram:

- **Text only**: `/note Interesting thought about HBM supply chains…` → saves `note-<timestamp>.md`.
- **Photo with caption**: attach a photo and use `/note caption text` → saves both the image and a markdown sidecar linking to it.
- **File upload**: attach any document with caption `/note your commentary` → saves the file and a markdown note.
- **Voice memo**: attach a voice clip with caption `/note` → saves the `.ogg`. Audio and video work the same way.

All notes are also indexed into semantic memory so you can recall them later via `/memory` or through the agent in chat.

## 9. Indexing a corpus into memory

Text artifacts are indexed automatically. For a folder of files on disk, put them in the project's workspace directory and tell the agent: *"index the workspace"* (it calls `index(target="workspace")`). This ingests Markdown (with frontmatter), text, CSV, PDF and code files into semantic + graph memory; scanned PDF pages are read with the vision model when one is configured. After indexing, recall and chat become much richer.

Re-index with `force: true` when you edit files.

### Ingesting sources (URLs, videos, filings)
For web sources you want to keep, ask the agent to *"ingest <url> as a blog/announcement"* — it calls `ingest_source` (or `batch_ingest_sources`), which fetches, extracts typed topics, saves an artifact and links it into the graph. `list_source_adapters` shows every source type (YouTube, blog, PDF, web, forum, podcast, GitHub, CFR, MA Legislature, SEC EDGAR). Re-ingesting the same source updates the existing artifact instead of duplicating it.

For YouTube, connect a YouTube transcript MCP server; the agent searches with that MCP's tools (`mcp_<server>_search_youtube` …) and forwards each video's `published` date to `ingest_source` so paths get real dates.

### Ingestion Example
If you place a PDF named `HBM3_Specification.pdf` into your workspace folder (`~/pantheon/data/projects/<project-id>/workspace/`, or `~/pantheon/data/workspace/` for the default project), you can query the agent:
> **User**: *Index the workspace.*
> 
> *The agent will call `index(target="workspace")`, extract the text from the PDF, chunk it, embed it, and insert it into ChromaDB. Once finished, you can query information from that file across sessions:*
> 
> **User**: *What are the pin configurations for HBM3 based on the specs in the workspace?*
> **Agent**: *(Automatically recalls relevant sections of the PDF from semantic memory and answers the question with source provenance.)*

## 10. Operational tips

- **MCP revisions.** Pantheon connects to servers on the current stateless MCP revision (2026-07-28) and to older handshake-era servers (2025-11-25 and before). Each server card shows which one it negotiated (`MCP 2026-07-28`, or `MCP 2025-11-25 · legacy`). When a tool on a current-revision server needs something from you mid-call (an *elicitation*), a card appears under the reply: a short form built from the server's schema, or a link to open in a new tab (credentials, OAuth and payments are done on the server's own site, never typed into Pantheon). Submit, Decline or Dismiss; the agent learns only which fields you answered, not what you typed, and the call is cancelled if the card goes unanswered for ten minutes (`MCP_ELICITATION_TIMEOUT_SECONDS`). Forms are a web-chat feature: from Telegram, Discord, Matrix or a scheduled task the server is told up front that no form can be shown. A server may also run a tool as a *background task* (the MCP tasks extension; the connection card shows a `tasks` badge): the tool call in the chat then shows the server's progress and a running clock, with a **Cancel task** button, and the agent gets the result when the task finishes. A task that asks for input shows the same card as above. Pantheon waits up to `MCP_TASK_MAX_WAIT_SECONDS` (30 minutes) per call, and pressing Stop cancels the task on the server. If Pantheon restarts while a task is running, it picks the task up again and posts the result into the same conversation. Servers that publish *resources* (documents, records) or *prompt templates* show up as extra tools on the connection - `read_resource`, `list_resources`, `get_prompt`, `list_prompts` - which the agent uses like any other; disable them on the card if you do not want them. When a server tells Pantheon the token it holds lacks a permission, the card switches to "needs sign-in" with the missing scope named; Authorize again to grant it. Tools a server marks as changing or deleting data ask for your approval in the chat before they run (a card with the arguments; Approve or Deny); the connection's "Ask before running tools that change data" setting widens that to every non-read-only tool or turns it off. Prompt templates a server offers are commands: type `/` in the composer and pick `/connection:prompt`, add `name=value` arguments or free text, and the agent gets the filled-in prompt as your request. Long tool calls that report progress show a bar on the tool block.
- **MCP budgets.** Every MCP call is counted per connection (Connections → MCP servers → expand a card → *Usage & budget*). Set a daily or monthly limit on any connection. Over the limit, calls are refused, and search tools fall back to the built-in web search. Past 80% of a limit, tool results carry a note so the agent can pace itself. Tavily is metered in credits using its pricing (advanced search = 2, …) and also shows your account's own usage. Other connections count calls.

- **Run `consolidate_memory` at the end of a productive session.** It distills the conversation into semantic and graph memory so future sessions pick up where you left off.
- **Keep `soul.md` short and specific.** Long, generic personalities bleed into analytical answers. Set *Persona strength* to minimal (Chat options in the chat header, or Project Settings) for research projects.
- **Watch the cost of long context.** Automatic recall adds up to about 4,000 tokens of memories per turn. If they crowd out current work, set the project's context focus to *focused* or turn memory recall off for that project (Project Settings).
- **Behind a reverse proxy.** Pantheon accepts browser requests only from its own origin (scheme, host **and port**) or one listed in `CORS_ORIGINS`. If the proxy drops the port from `Host` (nginx `$host`) or serves Pantheon on another port than it listens on, put the address you open in the browser in `CORS_ORIGINS` (e.g. `https://pantheon.example.com:8443`). Set `TRUSTED_PROXIES` to the proxy's address if you want its `X-Forwarded-*` headers used (login throttle per real client IP). MCP OAuth sends the browser back to the address you started the flow from; set `PUBLIC_BASE_URL` to force one. When Pantheon is reachable at a public HTTPS address, it also publishes an OAuth *client ID metadata document* there and uses that URL as its client id with authorization servers that support it (no per-server registration); otherwise it registers dynamically, and for servers that do neither you can register Pantheon by hand and paste the client id (and secret) into the connection's OAuth settings - the redirect URI to register is shown there.
- **Project exports carry no `.git` folders**, and an import doesn't restore repo checkouts (`workspace/repos/`); ask the agent to sync the repo again. Local repositories come back only as their artifact folders, without git history.
- **Back up `~/pantheon/data/`** — it contains all your memory, projects, and workspace files.

## 11. Uninstall / reinstall

```bash
./uninstall.sh              # stop services, keep data
./uninstall.sh --purge      # wipe everything, including data/
```

Reinstall is idempotent:

```bash
curl -fsSL https://raw.githubusercontent.com/r3moteBee/pantheon/main/deploy.sh | bash -s -- --yes
```
