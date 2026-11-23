from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REM_", env_file=".env", extra="ignore")

    DATABASE_URL: str = "sqlite:///./data/rem.db"
    SECRET_KEY: str = "change-me"
    TILE_URL: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    # Credit shown on every map (HTML). Set it to what your tile provider's terms require.
    TILE_ATTRIBUTION: str = (
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    )
    TILE_CACHE_DIR: str = "./data/tiles"
    TILE_PRECACHE_RATE: float = 4.0  # max upstream tile requests per second while pre-caching
    TILE_PRECACHE_MAX_TILES: int = 100_000  # refuse pre-cache jobs bigger than this
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org"
    CONTACT_URL: str = ""
    PORTAL_SYNC_URL: str = ""
    PORTAL_SYNC_SECRET: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
