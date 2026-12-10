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
    skip_browser: bool = False

    # Google AI Mode
    google_ai_home_url: str = "https://www.google.com/search?udm=50"
    target_model_name: str = "4 Hydrogen"
    lens_model_arv: int | None = 3
    lens_direct_upload: bool = True
    auto_attach_long_prompt: bool = True
    openai_model_aliases: list[str] = Field(
        default_factory=lambda: ["4 Hydrogen", "gemini-4-hydrogen", "google-ai-mode", "4-hydrogen"]
    )

    # Streaming & Timeouts (seconds)
    max_wait: float = 120.0
    post_complete_grace: float = 2.0
    stable_for: float = 2.4
    max_turn_chars: int = 7500

    # Attachments
    max_attachments: int = 10
    max_attachment_bytes: int = 20 * 1024 * 1024
    file_upload_settle: float = 1.2
    lens_max_image_side: int = 2048


settings = Settings()
