"""Application configuration loaded from environment variables and `.env`."""

from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the minimal Gemini Proxy server."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server
    host: str = "0.0.0.0"
    port: int = 5000
    proxy_api_key: str = ""
    max_request_bytes: int = 64 * 1024 * 1024

    # Browser / Stealth
    headless: bool = False
    chrome_channel: str = "chrome"
    chrome_bin: str | None = None
    chrome_profile_dir: Path = Path("./chrome_profile")
    xvfb_display: str = ":99"
    max_warm_pages: int = 2
    max_thread_pages: int = 3
    max_thread_turns: int = 25
    thread_ttl_seconds: float = 1200.0
    max_queue_size: int = 512
    health_check_restart: bool = True
    circuit_breaker_threshold: int = 3
    circuit_breaker_cooldown: float = 60.0
    allow_user_as_thread_id: bool = True
    skip_browser: bool = False

    # Google AI Mode
    google_ai_home_url: str = "https://www.google.com/search?udm=50"
    target_model_name: str = "4 Hydrogen"
    lens_api_key: str = "AIzaSyBwQcjgmXUAsw5r4FZXO5t8_EZ_aUm_TGE"
    lens_locale: str = "en-US"
    lens_region: str = "US"
    lens_timezone: str = "America/New_York"
    lens_model_arv: int | None = 3
    lens_direct_upload: bool = True
    auto_attach_long_prompt: bool = True
    auto_followup_on_web_fallback: bool = True
    web_fallback_followup_prompt: str = "Please answer my previous message directly."
    openai_model_aliases: list[str] = Field(
        default_factory=lambda: ["4 Hydrogen", "gemini-4-hydrogen", "google-ai-mode", "4-hydrogen"]
    )

    # Streaming & Timeouts (seconds)
    max_wait: float = 45.0
    post_complete_grace: float = 0.7
    stable_for: float = 1.4
    parse_min_interval: float = 0.08
    max_turn_chars: int = 7500

    # Attachments
    max_attachments: int = 10
    max_attachment_bytes: int = 20 * 1024 * 1024
    file_upload_settle: float = 1.2
    lens_max_image_side: int = 2048
    lens_max_image_pixels: int = 40_000_000

    # Diagnostics
    debug_snapshot_dir: Path | None = None


settings = Settings()
