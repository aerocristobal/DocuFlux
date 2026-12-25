from datetime import timedelta
from typing import Optional, List, Literal
import json

from pydantic import Field, SecretStr, validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Centralized configuration management for the DocuFlux application using Pydantic Settings.

    Loads settings from environment variables, .env files, and provides type conversions and validation.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",  # Ignore extra environment variables not defined in the model
        case_sensitive=False,  # Environment variables are case-insensitive by default
    )

    # --- General Paths ---
    upload_folder: str = Field("data/uploads", validation_alias="UPLOAD_FOLDER")
    output_folder: str = Field("data/outputs", validation_alias="OUTPUT_FOLDER")

    # --- Storage Backend (Epic 5) ---
    storage_backend: str = Field("local", validation_alias="STORAGE_BACKEND")
    s3_bucket: Optional[str] = Field(None, validation_alias="S3_BUCKET")
    s3_endpoint_url: Optional[str] = Field(None, validation_alias="S3_ENDPOINT_URL")
    s3_access_key: Optional[SecretStr] = Field(None, validation_alias="S3_ACCESS_KEY")
    s3_secret_key: Optional[SecretStr] = Field(None, validation_alias="S3_SECRET_KEY")
    s3_region: str = Field("us-east-1", validation_alias="S3_REGION")
    s3_sse_algorithm: Optional[str] = Field(None, validation_alias="S3_SSE_ALGORITHM")

    # --- Redis/Celery URLs ---
    redis_metadata_url: str = Field("redis://redis:6379/1", validation_alias="REDIS_METADATA_URL")
    celery_broker_url: str = Field("redis://redis:6379/0", validation_alias="CELERY_BROKER_URL")
    celery_result_backend: str = Field("redis://redis:6379/0", validation_alias="CELERY_RESULT_BACKEND")

    # --- Redis Sentinel (Epic 7.2) ---
    redis_sentinel_hosts: Optional[str] = Field(None, validation_alias="REDIS_SENTINEL_HOSTS")
    redis_sentinel_service: str = Field("mymaster", validation_alias="REDIS_SENTINEL_SERVICE")
    redis_sentinel_password: Optional[SecretStr] = Field(None, validation_alias="REDIS_SENTINEL_PASSWORD")
    redis_sentinel_db_metadata: int = Field(1, validation_alias="REDIS_SENTINEL_DB_METADATA")
    redis_sentinel_db_broker: int = Field(0, validation_alias="REDIS_SENTINEL_DB_BROKER")

    # --- Flask/Session Settings ---
    flask_debug: bool = Field(False, validation_alias="FLASK_DEBUG")
    max_content_length: int = Field(200 * 1024 * 1024, validation_alias="MAX_CONTENT_LENGTH")  # 200MB default
    min_free_space: int = Field(500 * 1024 * 1024, validation_alias="MIN_FREE_SPACE")  # 500MB default
    session_cookie_secure: bool = Field(False, validation_alias="SESSION_COOKIE_SECURE")
    permanent_session_lifetime_days: int = Field(30, validation_alias="PERMANENT_SESSION_LIFETIME_DAYS")
    # Derived property for timedelta
    @property
    def permanent_session_lifetime(self) -> timedelta:
        return timedelta(days=self.permanent_session_lifetime_days)

    # --- Cloudflare ProxyFix Settings ---
    behind_proxy: bool = Field(False, validation_alias="BEHIND_PROXY")

    # --- Redis TLS Config ---
    redis_tls_ca_certs: Optional[str] = Field(None, validation_alias="REDIS_TLS_CA_CERTS")
    redis_tls_certfile: Optional[str] = Field(None, validation_alias="REDIS_TLS_CERTFILE")
    redis_tls_keyfile: Optional[str] = Field(None, validation_alias="REDIS_TLS_KEYFILE")

    # --- MCP Server URL ---
    mcp_server_url: str = Field("http://mcp-server:8080/execute", validation_alias="MCP_SERVER_URL")

    # --- Marker/SLM Specific ---
    # Story 1.2: minimum shared/quality.py score (0-100) Pandoc output must
    # meet for the hybrid engine to accept it; below this, falls back to Marker.
    hybrid_quality_threshold: int = Field(60, validation_alias="HYBRID_QUALITY_THRESHOLD")
    max_marker_pages: int = Field(600, validation_alias="MAX_MARKER_PAGES")
    # Only enforced by Celery's prefork pool; the solo pool ignores time limits.
    # The upper bound keeps the longest job (Marker+SLM, 300 s more) under the
    # 3600 s after which Redis redelivers an unacknowledged task.
    marker_time_limit_seconds: int = Field(1200, ge=120, le=3000, validation_alias="MARKER_TIME_LIMIT_SECONDS")
    max_slm_context: int = Field(2000, validation_alias="MAX_SLM_CONTEXT")  # Example token limit
    slm_model_path: Optional[str] = Field(None, validation_alias="SLM_MODEL_PATH")  # No default, as it might be dynamically loaded
    marker_enabled: bool = Field(False, validation_alias="MARKER_ENABLED") # Default to False if not specified
    # Marker conversion mode. Unset lets Marker choose: "balanced" with a local
    # CUDA device, otherwise "fast", which mostly skips the OCR model. Set it
    # when the GPU is on another host, where the worker cannot detect it.
    marker_mode: Optional[Literal["fast", "balanced"]] = Field(None, validation_alias="MARKER_MODE")
    build_gpu: bool = Field(False, validation_alias="BUILD_GPU") # Default to False if not specified
    # Story 6.2: preload Marker models in the Celery worker process at
    # startup instead of on the first PDF conversion. Opt-in (defaults to
    # today's lazy-loading behavior) since it adds real time/VRAM cost to
    # worker startup.
    eager_marker_warmup: bool = Field(False, validation_alias="EAGER_MARKER_WARMUP")

    # On-demand Surya VLM lifecycle (epic pfm). "cpu_only" never starts the
    # GPU Surya container (Marker formats are rejected, Tesseract is used);
    # "on_demand" starts it for Marker jobs and unloads it after idling.
    # ocr_mode and the idle timeout seed settings:ocr in Redis, where an
    # admin can override them at runtime (see shared/surya_state.py).
    ocr_mode: Literal["cpu_only", "on_demand"] = Field("on_demand", validation_alias="OCR_MODE")
    surya_idle_timeout_minutes: int = Field(15, ge=1, validation_alias="SURYA_IDLE_TIMEOUT_MINUTES")
    surya_cold_start_timeout_seconds: int = Field(600, ge=1, validation_alias="SURYA_COLD_START_TIMEOUT_SECONDS")

    # Story 4.3: default lifetime for newly-created API keys. Overridable
    # per-key via POST /api/v1/auth/keys's expires_in_days.
    api_key_default_ttl_days: int = Field(90, validation_alias="API_KEY_DEFAULT_TTL_DAYS")

    @validator('build_gpu', pre=True)
    def build_gpu_auto(cls, v):
        if isinstance(v, str) and v.lower() in ('auto', 'metal'):
            return False
        return v


    # --- Browser Extension Capture Settings ---
    capture_session_ttl: int = Field(86400, validation_alias="CAPTURE_SESSION_TTL")
    # "owner" scopes GET /api/captures to the identities the caller presents — the
    # extension's X-Client-ID, the UI session, or both, in which case it sees the union.
    # "global" restores the pre-scoping behaviour of returning every capture to any
    # caller — only appropriate on a single-user self-host where the capture list is not
    # sensitive. The full index is always available on /api/v1/admin/captures.
    capture_list_scope: Literal["owner", "global"] = Field("owner", validation_alias="CAPTURE_LIST_SCOPE")
    max_capture_pages: int = Field(500, validation_alias="MAX_CAPTURE_PAGES")
    capture_batch_size: int = Field(50, validation_alias="CAPTURE_BATCH_SIZE")
    capture_allowed_origins: List[str] = Field(
        ["chrome-extension://*", "moz-extension://*"],
        validation_alias="CAPTURE_ALLOWED_ORIGINS"
    )

    # --- Prometheus Metrics ---
    metrics_port: int = Field(9090, validation_alias="METRICS_PORT")

    # --- Flask-Limiter Defaults ---
    # Pydantic can parse JSON strings into Python types
    default_limits: List[str] = Field(["1000 per day", "200 per hour"], validation_alias="FLASK_LIMITER_DEFAULT_LIMITS")
    storage_uri: Optional[str] = Field(None, validation_alias="FLASK_LIMITER_STORAGE_URI") # Defaults to REDIS_METADATA_URL if None, handled below in settings instance creation
    # Story 4.2: Explicit, configurable rate limit for the conversion endpoints
    # (/convert and /api/v1/convert). Override via CONVERT_RATE_LIMIT, e.g.
    # "60 per minute" or "500 per hour;50 per minute".
    convert_rate_limit: str = Field("200 per hour", validation_alias="CONVERT_RATE_LIMIT")

    # --- Flask-SocketIO Settings ---
    socketio_async_mode: Literal["eventlet", "gevent", "threading", "fork"] = Field("eventlet", validation_alias="SOCKETIO_ASYNC_MODE")
    socketio_message_queue: Optional[str] = Field(None, validation_alias="SOCKETIO_MESSAGE_QUEUE") # Defaults to REDIS_METADATA_URL if None, handled below in settings instance creation
    socketio_cors_allowed_origins: Optional[str] = Field("*", validation_alias="SOCKETIO_CORS_ALLOWED_ORIGINS")

    # --- Secrets (handled by secrets_manager or directly if available) ---
    # These are usually handled by secrets_manager, but defining them here ensures Pydantic validation
    # and allows direct loading from env if secrets_manager is bypassed or for testing.
    secret_key: Optional[SecretStr] = Field(None, validation_alias="SECRET_KEY")
    master_encryption_key: Optional[SecretStr] = Field(None, validation_alias="MASTER_ENCRYPTION_KEY")
    cloudflare_tunnel_token: Optional[SecretStr] = Field(None, validation_alias="CLOUDFLARE_TUNNEL_TOKEN")
    celery_signing_key: Optional[SecretStr] = Field(None, validation_alias="CELERY_SIGNING_KEY")
    admin_api_secret: Optional[SecretStr] = Field(None, validation_alias="ADMIN_API_SECRET")

    # --- Webhook SSRF Protection ---
    webhook_require_https: bool = Field(False, validation_alias="WEBHOOK_REQUIRE_HTTPS")
    webhook_url_allowlist: Optional[str] = Field(None, validation_alias="WEBHOOK_URL_ALLOWLIST")
    webhook_url_blocklist: Optional[str] = Field(None, validation_alias="WEBHOOK_URL_BLOCKLIST")

settings = Settings()

# Post-initialization logic for defaults that depend on other settings
if settings.storage_uri is None:
    settings.storage_uri = settings.redis_metadata_url
if settings.socketio_message_queue is None:
    settings.socketio_message_queue = settings.redis_metadata_url