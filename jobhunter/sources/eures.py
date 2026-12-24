"""EURES (official EU job mobility portal) -- public JSON API, no auth.

Reverse-engineered (no official docs), but confirmed live: no API key, no
referer check, robots.txt doesn't mention /eures -- same risk profile as this
repo's WTTJ integration. Its terms reportedly restrict programmatic use to
recognised EURES partners; nothing technically enforces that.

`locationCodes: ["fr"]` is an exact server-side country filter (like WTTJ's
Algolia facet), not a text heuristic. Confirmed live NOT recency-sorted (a
July posting appeared in a September top 20) -- neither this fetcher nor the
deeper weekly backfill (see pipeline.backfill_eures) can guarantee catching
every new posting; no sort-override param exists.
"""
from __future__ import annotations

import base64
import html
import json
import re
import subprocess
import time
from datetime import datetime, timezone

import httpx

from .. import fetch_diag
from ..models import Job
from .ats import _UA, _strip_html

SEARCH_URL = "https://europa.eu/eures/api/jv-searchengine/public/jv-search/search"
DETAIL_API_URL = "https://europa.eu/eures/api/jv-searchengine/public/jv/id/{id}"
DETAIL_URL = "https://europa.eu/eures/portal/jv-se/jv-details/{id}?lang=fr"
DETAIL_URL_EN = "https://europa.eu/eures/portal/jv-se/jv-details/{id}?lang=en"
FRANCE_TRAVAIL_URL = "https://candidat.francetravail.fr/offres/recherche/detail/{ref}"
THROTTLE_SECONDS = 0.3
PAGE_SIZE = 50   # the API rejects resultsPerPage > 50 (HTTP 400)

_COUNTRY_NAMES = {
    "FR": "France",
    "BE": "Belgium",
    "NL": "Netherlands",
    "DE": "Germany",
    "LU": "Luxembourg",
    "IE": "Ireland",
}

# Eurostat NUTS3 codes -> place names match.geo_tier() actually recognizes (IDF
# departments + curated hubs, search.yaml's major_cities / relocation_cities).
_KNOWN_NUTS = {
    "FR101": "Paris, Île-de-France",
    "FR102": "Île-de-France",
    "FR103": "Île-de-France",
    "FR104": "Île-de-France",
    "FR105": "Île-de-France",
    "FR106": "Île-de-France",
    "FR107": "Île-de-France",
    "FR108": "Île-de-France",
    "FRK26": "Lyon",
    "FRJ23": "Toulouse",
    "FRK24": "Grenoble",
    "FRL03": "Nice",
    "FRE11": "Lille",
    "FRG01": "Nantes",
    "FRI12": "Bordeaux",
    "FRH03": "Rennes",
    "FRJ13": "Montpellier",
    "FRF11": "Strasbourg",
    "BE100": "Brussels, Belgium",
    "NL329": "Amsterdam, Netherlands",
    "NL414": "Eindhoven, Netherlands",
    "DE300": "Berlin, Germany",
    "DE212": "Munich, Germany",
    "LU000": "Luxembourg",
    "IE061": "Dublin, Ireland",
}


def _location(location_map: dict, country: str = "fr") -> str:
    cc = country.upper()
    fallback = _COUNTRY_NAMES.get(cc, cc)
    codes = location_map.get(cc) or []
    if not codes:
        return fallback
    parts: list[str] = []
    for code in codes:
        name = _KNOWN_NUTS.get(code, fallback)
        if name not in parts:
            parts.append(name)
    return "; ".join(parts)


def detail_url(jid: str, country: str = "fr") -> str:
    """Link to the posting. For France, the EURES id is base64 of '<France Travail ref> 9';
    the portal page redirects to its home when opened from a click, so link to France Travail instead."""
    if country.lower() != "fr":
        return DETAIL_URL_EN.format(id=jid)
    try:
        ref = base64.b64decode(jid + "=" * (-len(jid) % 4)).decode().split()[0]
    except (ValueError, IndexError):
        return DETAIL_URL.format(id=jid)
    return FRANCE_TRAVAIL_URL.format(ref=ref) if ref.isalnum() else DETAIL_URL.format(id=jid)


def _posted_at(creation_date_ms) -> str:
    try:
        return datetime.fromtimestamp(int(creation_date_ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def fetch(query: str, max_hits: int = 200, country: str = "fr") -> list[Job]:
    jobs: list[Job] = []
    page = 1
    total = 0
    with httpx.Client(timeout=30, headers=_UA) as c:
        while len(jobs) < max_hits:
            body = {
                "keywords": [{"keyword": query, "specificSearchCode": "EVERYWHERE"}],
                "locationCodes": [country],
                "resultsPerPage": PAGE_SIZE,
                "page": page,
            }
            resp = c.post(SEARCH_URL, json=body)
            resp.raise_for_status()
            data = resp.json()
            total = data.get("numberRecords", 0)
            jvs = data.get("jvs", [])
            if not jvs:
                break
            for jv in jvs:
                jid = jv.get("id", "")
                jobs.append(Job(
                    source="eures",
                    external_id=str(jid),
                    title=(jv.get("title") or "").strip(),
                    company=(jv.get("employer") or {}).get("name", "") or "",
                    location=_location(jv.get("locationMap") or {}, country=country),
                    url=detail_url(str(jid), country=country),
                    description=_strip_html(jv.get("description", "") or "")[:5000],
                    posted_at=_posted_at(jv.get("creationDate")),
                ))
            page += 1
            time.sleep(THROTTLE_SECONDS)
            if len(jvs) < PAGE_SIZE:
                break
    if len(jobs) >= max_hits and (page - 1) * PAGE_SIZE < total:
        fetch_diag.track("eures", "pagination_cap_hit", detail=f"{query!r}: total={total} max_hits={max_hits}")
    return jobs[:max_hits]


_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_LOW_PRIO_APPLY = ("arbeitsagentur.de", "europa.eu", "data.europa.eu", "francetravail.fr", "pole-emploi.fr")


def extract_apply_url(detail_json: dict) -> str:
    """Extract the real external application URL from EURES's jv/id detail JSON.
    Prefers direct employer / job-board links from applicationInstructions over
    national-portal fallbacks (e.g. arbeitsagentur.de)."""
    profiles = detail_json.get("jvProfiles") or {}
    preferred: list[str] = []
    fallback: list[str] = []
    for prof in profiles.values():
        if not isinstance(prof, dict):
            continue
        chunks: list[str] = []
        for instr in prof.get("applicationInstructions") or []:
            if isinstance(instr, str):
                chunks.append(instr)
        for key in ("applicationUri", "uri"):
            val = prof.get(key)
            if isinstance(val, str):
                chunks.append(val)
        for text in chunks:
            for raw in _URL_RE.findall(html.unescape(text)):
                u = raw.rstrip(".,;:")
                if any(lp in u.lower() for lp in _LOW_PRIO_APPLY):
                    if u not in fallback:
                        fallback.append(u)
                else:
                    if u not in preferred:
                        preferred.append(u)
    return preferred[0] if preferred else (fallback[0] if fallback else "")


def _extract_detail_description(detail_json: dict) -> str:
    profiles = detail_json.get("jvProfiles") or {}
    for prof in profiles.values():
        if isinstance(prof, dict) and prof.get("description"):
            return _strip_html(str(prof["description"]))[:16000]
    return ""


def fetch_detail(external_id: str, timeout: float = 15.0) -> dict:
    """Fetch EURES jv/id detail JSON to retrieve the external apply_url and full description."""
    url = DETAIL_API_URL.format(id=external_id)
    data = None
    try:
        resp = httpx.get(url, timeout=timeout, headers=_UA)
        resp.raise_for_status()
        data = resp.json()
    except httpx.ConnectError:
        # europa.eu occasionally serves an incomplete intermediate cert chain that
        # macOS SecureTransport (curl) resolves via AIA while OpenSSL rejects it.
        try:
            out = subprocess.check_output(["curl", "-sf", "--max-time", str(int(timeout)), url], text=True)
            data = json.loads(out)
        except Exception:
            return {"apply_url": "", "description": ""}
    except Exception:
        return {"apply_url": "", "description": ""}
    if not isinstance(data, dict):
        return {"apply_url": "", "description": ""}
    return {
        "apply_url": extract_apply_url(data),
        "description": _extract_detail_description(data),
    }
