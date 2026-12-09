"""Configuration management for SEPHIROTH."""

import ipaddress
import logging
from typing import Literal, Optional

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

DEFAULT_JWT_SECRET = "dev-secret-change-in-production-0000"
_INSECURE_JWT_SECRETS = {
    DEFAULT_JWT_SECRET.lower(),
    "change-me-in-production",
    "secret",
    "changeme",
}

# A real Fernet key (not a placeholder string) so dev/test can encrypt/decrypt
# PHI columns with zero setup — same "insecure but functional by default,
# blocked outside dev/test" posture as DEFAULT_JWT_SECRET. Committing a known
# key is fine precisely because it's rejected in staging/production below;
# anyone using it there would already have every other insecure default too.
DEFAULT_PHI_ENCRYPTION_KEY = "unLzHmKnvSSq0IvsBYQHmAATciMLh7_30c7bVMCnoKk="

# The single definition of "runs entirely on this machine / this
# deployment's own Ollama; no third-party API call for any capability".
# Adding a provider to the `llm_provider` Literal below requires deciding
# membership here — every other site in the codebase that needs to answer
# "is this provider local?" must go through `is_local_llm_provider()`
# rather than re-testing membership itself.
LOCAL_LLM_PROVIDERS: frozenset[str] = frozenset({"ollama", "split"})


def is_local_llm_provider(provider: object) -> bool:
    """True when `provider` is one of `LOCAL_LLM_PROVIDERS`. Takes `object`,
    not `str`, so defensive `getattr(settings, "llm_provider", "gemini")`
    call sites can pass whatever they read without a cast."""
    return provider in LOCAL_LLM_PROVIDERS


def database_host(url: str) -> Optional[str]:
    """The host a SQLAlchemy URL connects to; None for file/in-memory SQLite."""
    from sqlalchemy.engine import make_url  # noqa: PLC0415 -- config must import cheaply

    try:
        return make_url(url).host
    except Exception:  # noqa: BLE001 -- an unparsable URL is judged by the caller
        return None


def is_local_database_host(host: Optional[str]) -> bool:
    """True when `host` is this machine or its own container network.

    Loopback, private addresses, `host.docker.internal`, `.local`/`.internal`
    names, and a bare name with no dot (a compose service such as `postgres`,
    or `smoke-pg` in CI). A name with a dot that is none of those -- a managed
    Postgres like Supabase -- is remote.
    """
    if not host:
        return True
    h = host.lower().rstrip(".")
    if h in {"localhost", "host.docker.internal"} or h.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return "." not in h
    return ip.is_loopback or ip.is_private


def assert_local_database(*urls: Optional[str]) -> None:
    """Raise if any of `urls` is on a remote host, whatever `ALLOW_REMOTE_DB`
    says. The test suite calls this: a test run has no business on a remote
    database, and the escape hatch exists for a person at a keyboard, not for
    a fixture."""
    remote = remote_database_hosts(*urls)
    if remote:
        raise RuntimeError(
            f"the test suite would connect to a remote database ({', '.join(remote)}); refusing."
        )


def remote_database_hosts(*urls: Optional[str]) -> list[str]:
    """The distinct remote hosts among `urls` (unset ones are skipped)."""
    hosts = {database_host(u) for u in urls if u}
    return sorted(h for h in hosts if h and not is_local_database_host(h))


class Settings(BaseSettings):
    """Application settings (overridable via environment / .env)."""

    # API
    api_title: str = "SEPHIROTH"
    api_version: str = "0.1.0"
    debug: bool = False
    environment: Literal["development", "test", "staging", "production"] = "development"

    # Database (async driver; host port 5433 — see docker-compose.yml). This
    # is the connection the running app uses for every request — point it at
    # a least-privilege role (no DDL, no ALTER/DROP; see migrations/roles.sql)
    # once one exists, rather than the schema-owning role migrations run as.
    database_url: str = "postgresql+asyncpg://clinical_ai:clinical_ai_password@localhost:5433/clinical_ai_db"

    # AB#18: development and test never talk to a remote database by accident.
    # A `database_url` (or `migration_database_url`) on a remote host is refused
    # at startup unless `environment` is staging/production or this is set on
    # purpose. It exists for the rare, deliberate case; the safe way to look at
    # production is `scripts/inspect_db.py` with a read-only role.
    allow_remote_db: bool = False

    # Optional: a separate, schema-owning connection string used ONLY for
    # `alembic upgrade head` (`core/db.py::init_db`, `migrations/env.py`).
    # Unset (default) means migrations run as `database_url`'s role, same as
    # before this setting existed — set this once `database_url` has been
    # narrowed to a least-privilege app role, so DDL still has an owner
    # connection to run as. See docs/04-development/setup.md's "Database
    # roles" section.
    migration_database_url: Optional[str] = None

    # Auth
    jwt_secret: str = DEFAULT_JWT_SECRET  # >=32 bytes for HS256
    jwt_expires_minutes: int = 1440

    # Column-level PHI encryption (core/crypto.py) for ClinicalNote.content
    # and Patient.{conditions,medications,allergies,lab_results}. Must be a
    # Fernet key (`Fernet.generate_key()` — 32 url-safe base64 bytes), never
    # a plain passphrase. Rotating it makes every already-encrypted row
    # unreadable — there is no key-rotation/re-encryption tool yet; changing
    # it means a full re-encrypt migration first.
    phi_encryption_key: str = DEFAULT_PHI_ENCRYPTION_KEY

    # POST /api/auth/register is clinician-only once a clinician account
    # exists (a patient account is created only via the invite/claim
    # flow — see PatientInvite). This flag lets an account be created without
    # being signed in. Unset, it follows the environment: open in
    # development/test so local setup and the test suite need no bootstrap
    # step, closed in staging/production, where a clinician who already exists
    # creates the next account (AB#22, ADR-021). It used to default open and
    # rely on the deployment file to close it, which made a missing variable
    # an open door. An explicit value always wins.
    allow_bootstrap_registration: Optional[bool] = None

    # LLM — Google Gemini API (AI Studio free tier). PHI leaves the machine;
    # see README's privacy notice. Requests are unauthenticated/degraded
    # gracefully when GEMINI_API_KEY is unset (health() returns False).
    gemini_api_key: Optional[str] = None
    # "gemini-flash-latest" is a Google-maintained alias for the current
    # recommended flash model — pinned model names (e.g. "gemini-2.5-flash")
    # get deprecated/blocked for new API keys over time; the alias tracks
    # whatever replaces them automatically.
    gemini_model: str = "gemini-flash-latest"
    # Multimodal override for medical image description; None -> gemini_model.
    gemini_vision_model: Optional[str] = None
    gemini_max_output_tokens: int = 2048
    gemini_timeout_seconds: int = 60
    gemini_max_retries: int = 3
    # Free-tier requests-per-minute budget shared by all agents + vision.
    gemini_rpm_limit: int = 10
    llm_max_tool_rounds: int = 6

    # OpenAI API (for data generation, testing, etc.)
    openai_api_key: Optional[str] = None

    # Which provider `get_llm_client()` builds as primary. "gemini" (default)
    # preserves all pre-Phase-1 behavior, including Groq fallback below.
    # "groq" returns a bare GroqClient, never wrapped the other way around.
    # "ollama" returns a bare OllamaClient — local dev only, no fallback.
    # "meta" is Meta's hosted Model API (Muse Spark): remote, OpenAI-compatible,
    # chat + image description, built on the same client as "ollama" but never "local".
    # "split" does chat/tool-calling on one local Ollama model, vision on
    # another local Ollama model (`ollama_vision_model`), with an optional
    # Groq fallback for chat only — see `VisionChatSplitClient` and the
    # runtime audit's model comparison.
    llm_provider: Literal["gemini", "groq", "ollama", "split", "meta"] = "gemini"

    # May patient-derived content reach a provider outside the deployment?
    #
    # Off by default, and inert while the provider is local -- nothing leaves,
    # so there is nothing to gate. It bites exactly when someone points the
    # stack at a remote model without deciding, separately and explicitly, that
    # patient data may go there.
    #
    # The gate is an enumerated list of call sites, not a payload classifier:
    # a query reading "56-year-old on warfarin, INR 4.8, is the dose safe"
    # carries no name and no identifier, and any detector tuned to catch it
    # also refuses the guideline lookups that are fine to send. The call
    # sites it guards are enumerated in `src/sephiroth/models/egress.py`.
    ai_allow_phi: bool = False

    # AB#17: automatic grading of a sample of consultations by a second model.
    # Off by default: when on, a sampled consultation's question, answer and
    # retrieved evidence are sent to the grading model, so that model is
    # held to the same egress gate as every other patient-content seam
    # (`models/egress.py`): a remote grader needs `ai_allow_phi`.
    enable_auto_grading: bool = False
    # Share of consultations graded, 0..1. Deterministic per trace id.
    auto_grading_sample_rate: float = 0.0
    # Which leaf client grades ("gemini", "groq" or "ollama") and with which
    # model. It must not be the model that answered the consultation.
    auto_grading_provider: Optional[Literal["gemini", "groq", "ollama"]] = None
    auto_grading_model: Optional[str] = None
    # A mean score below this opens a review-queue item.
    auto_grading_low_score: float = 3.0
    # Spend ceiling: gradings attempted in the last hour / day.
    auto_grading_max_per_hour: int = 20
    auto_grading_max_per_day: int = 100
    auto_grading_timeout_seconds: float = 60.0

    # How long a signed encounter may be amended (SPEC-023). Matches the task
    # reopen window in later phases, so a clinician meets one number, not several.
    encounter_amend_window_days: int = 30

    # How long a closed result may be reopened (SPEC-024). Matches the
    # encounter amend window, so a clinician meets one number, not two.
    result_reopen_window_days: int = 30

    # Fallback LLM — Groq (OpenAI-compatible API), free tier. Used only for
    # text/tool-calling when Gemini is unavailable (rate-limited or its
    # daily request quota is exhausted — a real constraint observed on
    # the free tier). Fallback is active only when GROQ_API_KEY is set.
    groq_api_key: Optional[str] = None
    groq_model: str = "llama-3.3-70b-versatile"
    # Vision fallback is opt-in and OFF by default (None) — Groq's vision
    # models have historically churned (Llama 4 Scout/Maverick both
    # deprecated in favor of text-only replacements as of this setting's
    # introduction; only older "-preview" vision models remain, which can
    # be pulled with little notice). Set this to a vision-capable Groq
    # model id (e.g. "llama-3.2-90b-vision-preview") to accept that
    # instability in exchange for imaging staying up when Gemini's vision
    # quota is exhausted, instead of degrading to "unavailable."
    groq_vision_model: Optional[str] = None
    groq_max_retries: int = 3
    # Defaults match the values the factory borrowed from Gemini/GroqClient
    # before these existed, so default behavior is unchanged.
    groq_timeout_seconds: int = 60
    groq_max_output_tokens: int = 2048
    # 0 disables rate limiting entirely — Groq had no throttle before Phase 1.
    groq_rpm_limit: int = 0
    llm_enable_fallback: bool = True

    # Local dev via Ollama (`llm_provider="ollama"`) — free, no rate limits,
    # no key required by default. `ollama_base_url` can also point at
    # OpenRouter's OpenAI-compatible endpoint (with `ollama_api_key` set) to
    # run the same client against a hosted version of the same model.
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "qwen2.5:14b"
    ollama_vision_model: Optional[str] = None
    ollama_api_key: Optional[str] = None
    ollama_max_retries: int = 3
    ollama_timeout_seconds: int = 120
    ollama_max_output_tokens: int = 2048
    ollama_rpm_limit: int = 0

    # Meta Model API (`llm_provider="meta"`) — hosted, OpenAI-compatible. A
    # reasoning model: it spends output tokens thinking before it answers, so
    # a low cap (e.g. 600) can return an empty answer. Keep this >= 2048.
    meta_api_key: Optional[str] = None
    meta_base_url: str = "https://api.meta.ai/v1"
    meta_model: str = "muse-spark-1.3"
    # Image description goes to the same multimodal model; None turns vision off.
    meta_vision_model: Optional[str] = "muse-spark-1.3"
    meta_max_output_tokens: int = 2048
    meta_timeout_seconds: int = 120
    meta_max_retries: int = 3
    meta_rpm_limit: int = 0

    # docker-compose.yml (AB#70) passes these through as
    # `${OLLAMA_TIMEOUT_SECONDS:-}` so a bare `docker compose up` (no
    # profile, Gemini-only — the default) still works: unset means "", not
    # absent, which int parsing would otherwise reject outright and crash
    # every boot regardless of provider. Blank -> field default instead.
    @field_validator("ollama_timeout_seconds", "ollama_max_output_tokens", "ollama_rpm_limit", mode="before")
    @classmethod
    def _blank_env_uses_default(cls, v: object, info) -> object:
        if v == "":
            return cls.model_fields[info.field_name].default
        return v

    # Medical AI model weights (optional — features degrade gracefully)
    medcat_model_path: Optional[str] = None
    monai_model_path: Optional[str] = None

    # RAG — dense retrieval (Gemini embeddings), fused with keyword scoring.
    # A cached, committed artifact backs offline/CI use; see data/embeddings/.
    embedding_model: str = "gemini-embedding-001"
    gemini_embedding_model: str = "gemini-embedding-001"
    embedding_dimension: int = 768
    # Cosine-similarity floor below which a dense hit is dropped entirely —
    # keeps adversarial/off-topic queries returning zero results, since
    # dense embeddings (unlike keyword overlap) almost never score exactly 0.
    #
    # 0.636, measured against the committed nomic-embed-text artifact
    # (Gemini quota is reserved for vision here — see data/embeddings/ollama.py;
    # 0.70 was calibrated for Gemini's distribution and silently dropped real
    # matches under Ollama's). Two independent measurements put it there:
    #
    #   * Aggregate, over all 101 golden cases: recall@1 0.873 -> 0.895 and
    #     MRR 0.917 -> 0.928 versus the previous 0.60, for recall@5
    #     0.975 -> 0.967. All four eval gates still pass. The metrics are flat
    #     across 0.63-0.6375, so this is a plateau, not a spike.
    #   * The two bounds that pin it: the strongest off-topic adversarial hit
    #     scores 0.6334 and must stay below the floor, and the weakest genuinely
    #     relevant compound-query match (ada-2024-ckd) scores 0.6380 and must
    #     stay above it. Both are asserted in tests/test_embeddings_matching.py.
    #
    # That second pair leaves a ~0.005 window, so this value is specific to the
    # current artifact: rebuilding embeddings means re-measuring it. The two
    # tests above fail loudly if it drifts, which is the point of pinning them.
    #
    # `RAGPipeline.__init__`'s default mirrors this; keep the two in step.
    # The live cache-miss embedding provider (`data/embeddings/__init__.py::
    # get_embedding_provider`) is now derived from the committed artifact's
    # own `model_id`, never from `llm_provider`, so this calibration and the
    # runtime model it was measured against can no longer drift apart.
    retrieval_min_similarity: float = 0.636
    retrieval_mode: Literal["hybrid", "keyword_only"] = "hybrid"
    # Floor for `api/fast_path.py`'s guideline branch, which skips citation
    # guard and verification entirely (see that module's docstring) — a weak
    # top-1 hit must never become the final answer unchecked. NOT a cosine
    # similarity like `retrieval_min_similarity` above: `RAGPipeline.retrieve`'s
    # "score" is the RRF-fused value from `data/rag/__init__.py::_fuse`
    # (RRF_K=60, dense weight 2.0, keyword weight 1.0), whose whole range sits
    # under ~0.05 — a rank-0 dense-only hit scores ~0.0328, a rank-0
    # keyword-only hit (no embedding signal at all) scores ~0.0164. 0.02 sits
    # between those two: it requires at least a real embedding-corroborated
    # match, rejecting a hit that only coincidentally shares a keyword.
    # Calibrated against the seed corpus at write time (see
    # `data/rag/corpus_primary_care.py`); recalibrate against the rebuilt
    # embeddings artifact if the corpus changes materially.
    fast_path_min_score: float = 0.02
    # Second, independent gate alongside `fast_path_min_score` above — the
    # raw cosine similarity (`dense_similarity` in `_fuse`'s output), not the
    # RRF-fused score. RRF only encodes *rank*, so a dense hit that barely
    # cleared `retrieval_min_similarity` (0.636, tuned for the full
    # pipeline's recall) and a near-perfect one score identically if both are
    # rank-0 — confirmed live: a query about IV vancomycin dosing in renal
    # impairment fast-pathed onto a Surviving Sepsis Campaign guideline
    # (dense_similarity just above 0.636, RRF score 0.0328, comfortably over
    # `fast_path_min_score`) because nothing upstream of this value ever
    # distinguished "barely relevant" from "clearly relevant." The full
    # pipeline tolerates that at 0.636 because an LLM still reads the
    # evidence and the verification/abstention gate catches an unsupported
    # claim; fast_path has neither, so it needs real precision, not just
    # recall, and gets a stricter floor than the pipeline's. No golden-set
    # calibration exists for this value yet (unlike `retrieval_min_similarity`
    # above, pinned by `tests/test_embeddings_matching.py` against 101 cases)
    # — 0.75 is a conservative placeholder until the eval harness (`/eval`)
    # is run against fast_path specifically; narrow it from there; a hit
    # missing `dense_similarity` entirely (keyword-only, or the
    # `EmbeddingUnavailable` fallback) always fails this gate.
    fast_path_min_dense_similarity: float = 0.75

    # Feature flags
    # Enforce each agent's `allowed_tools` whitelist at dispatch time, not just
    # when advertising schemas to the model. Set False to run permissively
    # (denials are logged, execution proceeds) when diagnosing whether a
    # specialist relies on a tool outside its declared scope.
    enforce_tool_authorization: bool = True

    # Bounds a single tool dispatch (intelligence/mcp -> FastMCP call). Two
    # tools perform real I/O (search_pubmed over the network, describe_medical_image
    # via a model call) and could otherwise hang a consultation indefinitely.
    tool_call_timeout_seconds: float = 30.0

    # Character-count budget (approximate, not a real tokenizer) for the
    # coordinator's assembled specialist sections (src/sephiroth/context/budget.py) —
    # bounds what was previously an unbounded concatenation of up to 4
    # specialist answers.
    max_context_chars: int = 4000

    # SPEC-006 (ADR-009): when False, sephiroth.telemetry.traced_span is a
    # pure no-op — a run must produce an identical RunState with tracing
    # disabled vs. enabled, apart from the (then-empty) .spans list.
    enable_tracing: bool = True

    # Claim extraction and claim verification are two strictly sequential
    # `generate_json` calls (the second needs the first's claim ids).
    # Measured on a local model they were 47s of a 74s consultation — more
    # than producing the answer. When True, `verification.combined`
    # does both in one call. Every guarantee is preserved: same claim
    # fields, the same deterministic low-overlap downgrade from
    # `verify.py`, contradictions, and the same degrade-to-empty on any
    # failure. Set False to restore the two-call path.
    enable_combined_verification: bool = True

    # Attachment byte storage (platform/core/storage.py). "postgres"
    # (default) keeps today's behavior unchanged; "s3" requires
    # s3_bucket plus standard AWS credentials (env vars or IAM role —
    # never hardcoded here). Switching backends does not migrate
    # already-stored bytes.
    storage_backend: Literal["postgres", "s3"] = "postgres"
    s3_bucket: Optional[str] = None
    s3_region: str = "us-east-1"

    # No production frontend origin is deployed yet -- add it here (and in
    # render.yaml) once one exists, rather than hardcoding it in main.py.
    cors_allow_origins: list[str] = ["http://localhost:3000", "http://localhost:3100"]

    enable_image_analysis: bool = True
    enable_vision_analysis: bool = True
    enable_rag: bool = True
    enable_rag_embeddings: bool = True
    enable_agents: bool = True

    # SPEC-009: the workflow-automation substrate. Off by default -- there
    # is no worker process, so a cron (cron-job.org, free tier) POSTs to
    # POST /internal/tick, authenticated by internal_tick_token. False
    # keeps the endpoint a harmless 200 {"status":"disabled"} rather than
    # a 404, so pointing cron at a not-yet-enabled deploy is a no-op, not
    # an error.
    enable_workflow_engine: bool = False
    internal_tick_token: Optional[str] = None
    # AB#15: read-only review endpoint (`/api/review/*`). Unset = the routes
    # answer 404, so nothing is exposed by default. A reader holds this token
    # and nothing else: it opens no other route.
    review_token: Optional[str] = None
    workflow_tick_batch_size: int = 25
    # Daily synthetic-data pipeline (sephiroth.safety.synthetic_daily) --
    # every patient in this database is confirmed synthetic (portfolio MVP),
    # so this nudges their labs forward each day to keep dashboard trend
    # views from looking permanently frozen. Same shared-secret trust model
    # as the tick above -- reuses internal_tick_token rather than minting a
    # second secret. Off by default; POST /internal/simulate-day returns a
    # harmless {"status": "disabled"} rather than a 404 when unset, same
    # "flip-off breaks nothing else" posture as enable_workflow_engine.
    enable_daily_simulation: bool = False
    workflow_step_timeout_seconds: float = 5.0
    workflow_tick_budget_seconds: float = 20.0
    workflow_step_lease_seconds: int = 120

    @property
    def is_local_provider(self) -> bool:
        """Derived from `llm_provider`, never a pydantic field — must never
        be settable from the environment."""
        return is_local_llm_provider(self.llm_provider)

    class Config:
        env_file = ".env"
        # A startup error must never echo the values that failed (a database
        # URL carries its password, JWT_SECRET is a secret).
        hide_input_in_errors = True

    @model_validator(mode="after")
    def _check_jwt_secret(self) -> "Settings":
        if self.environment in ("development", "test"):
            if self.jwt_secret.lower() in _INSECURE_JWT_SECRETS:
                logger.warning(
                    "jwt_secret is using an insecure default value; this is only "
                    "acceptable in development/test environments."
                )
            return self
        if self.jwt_secret.lower() in _INSECURE_JWT_SECRETS:
            raise ValueError(
                f"jwt_secret must not be a known insecure default in "
                f"environment={self.environment!r}. Set JWT_SECRET to a random "
                "value >=32 chars, e.g. `openssl rand -hex 32`."
            )
        if len(self.jwt_secret) < 32:
            raise ValueError(
                f"jwt_secret must be >=32 chars in environment={self.environment!r} "
                "(HS256 requires a sufficiently long key)."
            )
        return self

    @model_validator(mode="after")
    def _check_phi_encryption_key(self) -> "Settings":
        if self.environment in ("development", "test"):
            if self.phi_encryption_key == DEFAULT_PHI_ENCRYPTION_KEY:
                logger.warning(
                    "phi_encryption_key is using the built-in dev default; this is only "
                    "acceptable in development/test environments."
                )
            return self
        if self.phi_encryption_key == DEFAULT_PHI_ENCRYPTION_KEY:
            raise ValueError(
                f"phi_encryption_key must not be the built-in dev default in "
                f"environment={self.environment!r}. Generate one with "
                '`python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"`.'
            )
        try:
            from cryptography.fernet import Fernet

            Fernet(self.phi_encryption_key.encode())
        except Exception as exc:
            raise ValueError(
                f"phi_encryption_key is not a valid Fernet key ({exc}). Generate one with "
                '`python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"`.'
            ) from exc
        return self

    @model_validator(mode="after")
    def _resolve_bootstrap_registration(self) -> "Settings":
        if self.allow_bootstrap_registration is None:
            self.allow_bootstrap_registration = self.environment in ("development", "test")
        return self

    @model_validator(mode="after")
    def _check_database_is_local(self) -> "Settings":
        if self.environment in ("staging", "production") or self.allow_remote_db:
            return self
        remote = remote_database_hosts(self.database_url, self.migration_database_url)
        if remote:
            raise ValueError(
                f"database_url points at a remote host ({', '.join(remote)}) while "
                f"environment={self.environment!r}. Point DATABASE_URL at the local database "
                "(docker compose up -d postgres), or set ALLOW_REMOTE_DB=true if you really "
                "mean to run this process against it. To inspect production, use "
                "scripts/inspect_db.py with a read-only role."
            )
        return self

    @model_validator(mode="after")
    def _check_auto_grading(self) -> "Settings":
        if not self.enable_auto_grading:
            return self
        if not 0.0 <= self.auto_grading_sample_rate <= 1.0:
            raise ValueError("auto_grading_sample_rate must be between 0 and 1.")
        if not self.auto_grading_provider or not self.auto_grading_model:
            raise ValueError("enable_auto_grading needs auto_grading_provider and auto_grading_model.")
        return self

    @model_validator(mode="after")
    def _check_review_token(self) -> "Settings":
        if (
            self.review_token
            and self.environment in ("staging", "production")
            and len(self.review_token) < 32
        ):
            raise ValueError("review_token must be a random value >=32 chars, e.g. `openssl rand -hex 32`.")
        return self

    @model_validator(mode="after")
    def _check_tick_token(self) -> "Settings":
        needs_token = self.enable_workflow_engine or self.enable_daily_simulation
        if not needs_token or self.environment not in ("staging", "production"):
            return self
        if not self.internal_tick_token or len(self.internal_tick_token) < 32:
            raise ValueError(
                "internal_tick_token must be set to a random value >=32 chars "
                f"when enable_workflow_engine or enable_daily_simulation is True in "
                f"environment={self.environment!r}, e.g. `openssl rand -hex 32`."
            )
        return self


settings = Settings()
