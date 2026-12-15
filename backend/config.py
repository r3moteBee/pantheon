"""Central configuration loaded from environment variables."""
from __future__ import annotations
from pathlib import Path
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # LLM provider — bootstrap fallback for the agent class (see embedding_model)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o"
    # Bootstrap fallbacks: used only when no route is configured for the
    # class in Settings → LLMs (/api/llm/*). Routes are the real config.
    embedding_model: str = "text-embedding-3-small"
    # Separate embedding endpoint for that fallback (the installer asks for it)
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    # Output cap per streamed model call (max_tokens). Big enough for a whole
    # source file in one save_to_artifact call; a reply that hits it is
    # reported as cut off (finish_reason "length") instead of failing silently.
    llm_max_tokens: int = 16384
    # Seconds to wait for the next chunk of a streamed reply.
    llm_stream_timeout: float = 300.0
    # Ask streaming endpoints for token usage (stream_options.include_usage)
    # so streamed calls are metered like non-streamed ones.
    llm_stream_usage: bool = True
    # How often (seconds) a cached route is checked against the stored
    # routes, so changes made outside the API (another process, a restore)
    # take effect without a restart. 0 = only on reset_provider().
    llm_route_recheck_seconds: float = 10.0
    # Auto routing: re-list every endpoint's models this often (hours, 0 = only at startup).
    llm_registry_refresh_hours: float = 6.0

    # Security
    vault_master_key: str = "dev-key-change-in-production-32x"
    secret_key: str = "dev-secret-key-change-in-production"
    # Set AUTH_PASSWORD to require a password on the web interface.
    # Leave empty to disable authentication (not recommended on public servers).
    auth_password: str = ""
    # Login sessions expire after this many days.
    auth_session_days: int = 30
    # Extra public hostnames (comma-separated) this server may be reached by
    # when AUTH_PASSWORD is empty, e.g. a Caddy domain. Guards DNS rebinding.
    allowed_hosts: str = ""
    # Peers (comma-separated IPs/CIDRs) whose X-Forwarded-For / -Proto /
    # -Host / -Port headers are believed: the client IP for the password
    # throttle and the request origin for the CSRF/WebSocket Origin check
    # (api/auth.py). Default: loopback (a reverse proxy on the same host).
    trusted_proxies: str = "127.0.0.1,::1"
    # Public URL the browser uses to reach Pantheon, e.g.
    # https://pantheon.example.com:8443. Used for the MCP OAuth redirect_uri.
    # Empty = taken from the request that starts the OAuth flow.
    public_base_url: str = ""
    # How long the chat waits for the user to answer an MCP server's request
    # for input (a form or a link to open) before the call is cancelled.
    mcp_elicitation_timeout_seconds: int = 600
    # Longest one tool call waits on an MCP background task (tasks extension)
    # before cancelling it; the agent turn is blocked meanwhile.
    mcp_task_max_wait_seconds: int = 1800
    # MCP OAuth client registration (spec 2026-07-28). Client ID Metadata
    # Documents: Pantheon uses the HTTPS URL of its own
    # /api/mcp/oauth/client-metadata.json as client_id when the authorization
    # server supports it. Derived from PUBLIC_BASE_URL (or the browser origin)
    # when that is a public HTTPS host; MCP_CLIENT_ID_METADATA_URL overrides
    # it; MCP_CIMD_ENABLED=false turns it off (DCR / pre-registered ids only).
    mcp_cimd_enabled: bool = True
    mcp_client_id_metadata_url: str = ""

    # Telegram
    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: str = ""

    # Discord
    discord_bot_token: str = ""
    discord_allowed_guild_ids: str = ""

    # Slack
    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_allowed_channel_ids: str = ""

    # Matrix
    matrix_homeserver_url: str = ""
    matrix_user_id: str = ""
    matrix_access_token: str = ""
    matrix_allowed_room_ids: str = ""

    # Mattermost
    mattermost_url: str = ""
    mattermost_bot_token: str = ""
    mattermost_scheme: str = "https"
    mattermost_port: int = 443
    mattermost_allowed_channel_ids: str = ""

    # Application
    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: str = "http://localhost:8000,http://localhost:5173,http://localhost:80"

    # Host-execution tools (run_command, code_execute, git_*) run shell on the
    # host. Content the agent reads (web pages, transcripts, recalled memory)
    # can carry prompt-injected instructions, so these are only offered where
    # a human is driving:
    #   interactive — web UI chat + coding_task jobs (default)
    #   always      — also autonomous/scheduled jobs and messaging bots
    #   never       — disabled everywhere
    agent_host_exec: str = "interactive"
    # Builds (builder/, the run_build tool): a project folder's build and
    # tests run in a throwaway container with no network. "" = off (run_build
    # is hidden); "kubernetes" = a pod per build in builder_namespace, through
    # the in-cluster API (deploy/kubernetes/builder.yaml, docs/builds.md).
    pantheon_builder: str = ""
    builder_namespace: str = "pantheon-builds"
    # JSON merged over builder.backend.DEFAULT_TOOLCHAINS, e.g.
    # {"swift": {"image": "registry.local/swift:6.4"}, "zig": {"image": "...", "command": "zig build test"}}
    builder_toolchains: str = ""
    builder_cpu: str = "2"
    builder_memory: str = "4Gi"
    builder_disk: str = "4Gi"
    builder_timeout_seconds: int = 900
    # Time allowed for the pod to start (the first pull of an image, ~1.3 GB for Swift).
    builder_pull_timeout_seconds: int = 900
    builder_max_concurrent: int = 2
    builder_max_source_mb: int = 8
    # Builds are refused unless the namespace has a deny-all-egress NetworkPolicy.
    builder_allow_network: bool = False
    # Ask the AGENT-class model to reason before acting (sends chat_template_kwargs
    # {"enable_thinking": true}; only for backends that accept it, e.g. llama.cpp /
    # vLLM serving Qwen-family models). Measured on a 9B model: tool use for
    # current-fact questions 8/14 -> 10/10. Off by default: other OpenAI-compatible
    # providers may reject the extra field.
    agent_thinking: bool = False
    # With AGENT_THINKING: keep thinking on for rounds after tool results too.
    # Off by default - answer rounds think little of value and were where the
    # answer got stuck in the reasoning (extra non-streamed finalize call).
    agent_thinking_after_tools: bool = False
    # Time-sensitive questions (agent/freshness.py) must be looked up: if the
    # first round made no web search, its answer is dropped and the user's
    # question is searched (so "who is the president" isn't answered from
    # training data).
    agent_force_search: bool = True
    # For those questions, run the search BEFORE the first model round (with the
    # user's words / "What is <name>?") instead of letting round 1 decide.
    agent_pre_search: bool = True
    # A URL in the user's message is fetched before the first model round.
    agent_prefetch_urls: bool = True
    # presence_penalty sent with the agent loop's model calls (0 = not sent).
    # Small local models can loop on long lists ("Greg Landsman" in nine Ohio
    # districts); Qwen recommends 0-2 for its quantized models. Providers that
    # reject the field: leave at 0.
    agent_presence_penalty: float = 0.0
    # Interactive chats: after this many web_search/web_fetch calls in one turn the
    # agent must answer from what it has (0 = no limit). Background tasks are exempt.
    agent_web_budget: int = 12
    # Let agent tools / source adapters fetch private, loopback and
    # link-local addresses (intranet ingest). Off by default: SSRF guard.
    allow_private_fetch: bool = False
    # Serve non-local clients even while VAULT_MASTER_KEY / SECRET_KEY /
    # AUTH_PASSWORD are public defaults or .env.example placeholders.
    allow_insecure_defaults: bool = False

    # Search
    # web_search appends endoflife.date's release table when a query asks for
    # a product's version (agent/release_facts.py); sends the product name there.
    search_release_facts: bool = True
    # An answer built on web results that cites nothing gets a "Sources:" list
    # of the result URLs whose text contains the answer's key facts (agent/sources.py).
    answer_sources: bool = True
    # URL of the SearXNG provider in the web-search chain (agent/search_providers.py),
    # e.g. http://localhost:8888. Empty = that provider's configured/default URL.
    search_url: str = ""

    # ChromaDB
    # Empty = embedded ChromaDB under data/chroma; set a host for a Chroma server
    chroma_host: str = ""
    chroma_port: int = 8001

    # Active Memory settings
    # Auto-extraction: run LLM extraction after this many messages (0 = disabled, only on consolidation)
    extraction_interval: int = 0

    # Conversation behaviour tuning
    # Personality presence: how prominently soul.md identity is injected.
    #   "minimal"  = tone only, never reference identity in analytical content
    #   "balanced" = light personality, focus on the task (default)
    #   "strong"   = freely express identity and values in responses
    personality_weight: str = "balanced"
    # Context focus: how aggressively recent messages are favoured over older context.
    #   "broad"    = full history weighted equally (good for brainstorming)
    #   "balanced" = moderate recency boost (default)
    #   "focused"  = strong recency boost, older turns compressed (good for debugging)
    context_focus: str = "balanced"
    # Pre-recall: total seconds a chat turn waits for memory recall (search +
    # rerank) before answering without memory context.
    pre_recall_timeout_seconds: float = 4.0
    # Rerank: seconds to wait for the reranker before keeping the original
    # order. Must stay well under pre_recall_timeout_seconds — a reranker that
    # is still loading (15-20 s cold) would otherwise blow the pre-recall budget
    # and the turn would lose ALL recalled memories, not just the ordering.
    # memory.manager caps it at pre_recall_timeout_seconds - 1.5.
    rerank_timeout_seconds: float = 2.5
    # Pre-recall: drop recalled items the reranker scores below this
    # relevance (0-1; raw reranker logits are mapped through a sigmoid).
    # Measured with bge-reranker-v2-m3: relevant memories 0.14-0.997, unrelated
    # ones < 0.05, small talk matches nothing. 0 disables. Only applies when the
    # rerank succeeded, and not to the agent's own recall tool.
    recall_min_relevance: float = 0.05
    # Conversation history sent per turn, in tokens: >0 fixed, 0 auto (a
    # quarter of the agent model's context window, 2K-24K), <0 no limit.
    # Older turns are dropped in blocks (agent/history.py) and stay
    # reachable through recall.
    history_token_budget: int = 0
    # Turns of the CURRENT conversation dropped by that budget come back
    # through recall when their embedding similarity to the message is at
    # least this (the reranker scores "did I mention X earlier?" far too low
    # to pass RECALL_MIN_RELEVANCE). Measured: relevant 0.49-0.75, unrelated
    # <= 0.40. 0 disables.
    recall_session_min_similarity: float = 0.45
    # File indexing: auto-index uploaded files (true/false)
    auto_index_uploads: bool = True
    # File indexing: chunk size in tokens
    file_chunk_size: int = 500
    # File indexing: chunk overlap in tokens
    file_chunk_overlap: int = 50
    # File indexing: chunking strategy (headings, paragraphs, fixed)
    file_chunk_strategy: str = "headings"


    # Paths
    data_dir: Path = Path("/app/data")

    @property
    def db_dir(self) -> Path:
        return self.data_dir / "db"

    @property
    def personality_dir(self) -> Path:
        return self.data_dir / "personality"

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / "projects"

    @property
    def workspace_dir(self) -> Path:
        return self.data_dir / "workspace"

    @property
    def episodic_db_path(self) -> str:
        return str(self.db_dir / "episodic.db")

    @property
    def graph_db_path(self) -> str:
        return str(self.db_dir / "graph.db")

    @property
    def vault_db_path(self) -> str:
        return str(self.db_dir / "vault.db")

    @property
    def scheduler_db_path(self) -> str:
        return str(self.db_dir / "scheduler.db")

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def telegram_allowed_ids(self) -> list[int]:
        if not self.telegram_allowed_chat_ids:
            return []
        return [int(x.strip()) for x in self.telegram_allowed_chat_ids.split(",") if x.strip()]

    def ensure_dirs(self) -> None:
        """Create all required data directories."""
        for d in [self.db_dir, self.personality_dir, self.projects_dir, self.workspace_dir]:
            d.mkdir(parents=True, exist_ok=True)

    # Env var = field name upper-cased (case-insensitive), e.g. LLM_BASE_URL.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@lru_cache()
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
