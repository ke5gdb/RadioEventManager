"""Nominatim place search (T20): proxied, rate limited, cached, and tolerant of being offline.

Policy (ARCHITECTURE §6): at most 1 request/second with an identifying User-Agent, results cached in
SQLite. Nominatim does not allow search-as-you-type, so callers must only ask for places on an
explicit "search" action, never per keystroke.

Intersections: Nominatim has no real intersection support. We try the free-text form
``"A & B, city"`` first and, if that finds nothing, a structured query with ``street="A & B"``
and the city part (if any). Expect it to work for some intersections and miss others; when it
misses, pick the spot on the map or use a route + mile instead.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta
from typing import Any

import anyio
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rem.config import Settings
from rem.db import utcnow
from rem.models import GeocodeCache
from rem.tiles import RateLimiter, user_agent

TIMEOUT_S = 3.0
RATE_PER_S = 1.0
CACHE_TTL = timedelta(days=30)
OFFLINE_BACKOFF_S = 30.0  # after a failed request, don't make the operator wait on every search
MAX_RESULTS = 5

# (min_lat, min_lon, max_lat, max_lon)
Viewbox = tuple[float, float, float, float]

_INTERSECTION = re.compile(r"\s(?:&|and|at)\s|\s*/\s*", re.IGNORECASE)


def is_intersection(query: str) -> bool:
    street_part = query.split(",", 1)[0]
    return bool(_INTERSECTION.search(street_part))


def normalize_query(query: str) -> str:
    return " ".join(query.split())


def intersection_text(query: str) -> str:
    """``"Main and 1st, Plano"`` -> ``"Main & 1st, Plano"``."""
    street, sep, rest = query.partition(",")
    street = _INTERSECTION.sub(" & ", f" {street} ").strip()
    return f"{street}{sep}{rest}"


def cache_key(query: str, viewbox: Viewbox | None) -> str:
    box = ",".join(f"{v:.2f}" for v in viewbox) if viewbox else "-"
    return f"{normalize_query(query).casefold()}|{box}"[:400]


class Geocoder:
    """One per app (``app.state.geocoder``)."""

    def __init__(
        self,
        settings: Settings,
        sessions: sessionmaker[Session],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = settings.NOMINATIM_URL.rstrip("/")
        self.user_agent = user_agent(settings.CONTACT_URL)
        self.sessions = sessions
        self.transport = transport  # tests inject httpx.MockTransport before first use
        self.limiter = RateLimiter(RATE_PER_S)
        self._client: httpx.AsyncClient | None = None
        self._offline_until = 0.0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self.transport,
                timeout=httpx.Timeout(TIMEOUT_S),
                headers={"User-Agent": self.user_agent},
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # cache ---------------------------------------------------------------------------------

    def _cache_get(self, key: str) -> list[dict[str, Any]] | None:
        with self.sessions() as s:
            row = s.scalar(select(GeocodeCache).where(GeocodeCache.key == key))
            if row is None or utcnow() - row.created_at > CACHE_TTL:
                return None
            return list(row.results_json)

    def _cache_put(self, key: str, results: list[dict[str, Any]]) -> None:
        with self.sessions() as s, s.begin():
            row = s.scalar(select(GeocodeCache).where(GeocodeCache.key == key))
            if row is None:
                s.add(GeocodeCache(key=key, results_json=results))
            else:
                row.results_json = results
                row.created_at = utcnow()

    # upstream ------------------------------------------------------------------------------

    async def _request(self, params: dict[str, str]) -> list[dict[str, Any]]:
        await self.limiter.acquire()
        resp = await self._http().get(
            f"{self.base_url}/search",
            params={"format": "jsonv2", "limit": str(MAX_RESULTS), **params},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError("unexpected Nominatim response")
        return data

    @staticmethod
    def _parse(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            try:
                out.append(
                    {
                        "label": str(r["display_name"]),
                        "lat": float(r["lat"]),
                        "lon": float(r["lon"]),
                        "place_type": r.get("type") or r.get("category"),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def search(
        self, query: str, viewbox: Viewbox | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return ``(places, online)``. ``online`` is False when Nominatim couldn't be reached;
        the places are then empty (a cached answer is returned without calling out at all)."""
        query = normalize_query(query)
        if not query:
            return [], True
        key = cache_key(query, viewbox)
        cached = await anyio.to_thread.run_sync(self._cache_get, key)
        if cached is not None:
            return cached, True
        if time.monotonic() < self._offline_until:
            return [], False

        extra: dict[str, str] = {}
        if viewbox:
            min_lat, min_lon, max_lat, max_lon = viewbox
            # Nominatim wants left,top,right,bottom; "bounded" stays 0 so it only biases results.
            extra["viewbox"] = f"{min_lon:.5f},{max_lat:.5f},{max_lon:.5f},{min_lat:.5f}"
        try:
            places = await self._lookup(query, extra)
        except (TimeoutError, httpx.HTTPError, ValueError):
            self._offline_until = time.monotonic() + OFFLINE_BACKOFF_S
            return [], False
        self._offline_until = 0.0
        await anyio.to_thread.run_sync(self._cache_put, key, places)
        return places, True

    async def _lookup(self, query: str, extra: dict[str, str]) -> list[dict[str, Any]]:
        if not is_intersection(query):
            return self._parse(await self._request({"q": query, **extra}))
        places = self._parse(await self._request({"q": intersection_text(query), **extra}))
        if places:
            return places
        street, _, city = intersection_text(query).partition(",")
        structured = {"street": street.strip()}
        if city.strip():
            structured["city"] = city.strip()
        return self._parse(await self._request({**structured, **extra}))
