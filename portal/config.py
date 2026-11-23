from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """VPS relay settings, env prefix ``PORTAL_`` (the Pi app uses ``REM_``)."""

    model_config = SettingsConfigDict(env_prefix="PORTAL_", env_file=".env", extra="ignore")

    DATABASE_URL: str = "sqlite:///./data/portal.db"
    # Bearer secret the Pi sends on every /sync/* call (= REM_PORTAL_SYNC_SECRET on the Pi).
    # Empty disables the sync endpoints (503).
    SYNC_SECRET: str = ""
    # Browser tiles for the portal maps. The VPS has no tile cache; normal on-demand browsing of
    # tile.openstreetmap.org is within its usage policy.
    TILE_URL: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    TILE_ATTRIBUTION: str = (
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    )
    # Behind a reverse proxy (Caddy), take the client IP from the last X-Forwarded-For entry.
    TRUST_PROXY_HEADERS: bool = False
    RATE_LIMIT_COUNT: int = 3  # submissions per IP ...
    RATE_LIMIT_WINDOW_MIN: int = 10  # ... per this many minutes
    # Demo/test mode: skips the per-IP rate limit (many people behind one public IP). Bib dedupe
    # and the portal-open check stay on. Shows a banner on the pages and logs a warning at startup.
    TEST_MODE: bool = False
    PURGE_AFTER_HOURS: float = 24  # card details are removed this long after completion
    PURGE_INTERVAL_S: float = 600
    # Shown on the "portal not open" page when the link's token is unknown and no event is synced.
    FALLBACK_PHONE: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
