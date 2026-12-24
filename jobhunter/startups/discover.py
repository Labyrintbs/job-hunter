"""Discover newly funded European/French startups from public RSS feeds.

Two-stage extraction to keep LLM usage minimal:
  1. Fetch RSS XML and keep only unseen article URLs whose title/summary looks
     like a funding announcement (cheap regex gate).
  2. Batch those articles into one `provider.FAST_MODEL` JSON call per feed to
     extract structured startup records (company name, country, city, stage,
     amount, website, short summary).
"""
from __future__ import annotations

import html
import re
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

import httpx

from ..llm import provider
from ..sources.ats import _UA, _strip_html
from .match import extract_domain

DEFAULT_FEEDS = [
    {"name": "siliconcanals", "url": "https://siliconcanals.com/feed/"},
    {"name": "maddyness", "url": "https://www.maddyness.com/feed/", "default_country": "France"},
    {"name": "tech-eu", "url": "https://tech.eu/feed/"},
    {"name": "frenchweb", "url": "https://www.frenchweb.fr/feed", "default_country": "France"},
]

_FUNDING_RE = re.compile(
    r"\b(?:raises?|raised|raising|secures?|secured|bags?|nabs?|lands?|closes?|closed|"
    r"funding|seed|pre-?seed|series\s*[a-c]|l[eè]ve|lev[ée]e|boucle|amor[cç]age|s[ée]rie\s*[a-c]|"
    r"million|€\s*\d|\$\s*\d|\d+\s*m€|\d+\s*m\$)\b",
    re.I,
)

EXTRACT_SYSTEM = (
    "You extract European startup funding records from news article titles and snippets. "
    "For each article that is about a specific startup raising funding (or launching a tech product), "
    "extract the startup's name, country, city, funding stage (pre-seed/seed/series_a/series_b/series_c/other), "
    "funding amount (e.g. '€4.5M'), website URL if mentioned (empty string if not stated -- never guess), "
    "and a 1-sentence technical summary of what the startup builds. "
    "Skip roundups/opinion articles that are not about a specific startup."
)

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "startups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "article_idx": {"type": "integer"},
                    "name": {"type": "string"},
                    "country": {"type": "string"},
                    "city": {"type": "string"},
                    "funding_stage": {"type": "string"},
                    "funding_amount": {"type": "string"},
                    "website": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["article_idx", "name", "country", "city", "funding_stage",
                             "funding_amount", "website", "summary"],
            },
        }
    },
    "required": ["startups"],
}


def _parse_pubdate(raw: str) -> str:
    if not raw:
        return ""
    try:
        return parsedate_to_datetime(raw.strip()).strftime("%Y-%m-%d")
    except Exception:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
        return m.group(1) if m else ""


def parse_rss(xml_text: str) -> list[dict]:
    """Parse RSS 2.0 or Atom XML into [{title, url, published, snippet}]."""
    root = ElementTree.fromstring(xml_text)
    items: list[dict] = []
    # RSS 2.0
    for item in root.findall(".//item"):
        title = html.unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        pub = _parse_pubdate(item.findtext("pubDate") or "")
        desc = _strip_html(item.findtext("description") or "")[:600]
        if title and link:
            items.append({"title": title, "url": link, "published": pub, "snippet": desc})
    if items:
        return items
    # Atom fallback
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//a:entry", ns):
        title = html.unescape((entry.findtext("a:title", default="", namespaces=ns) or "").strip())
        link_el = entry.find("a:link", ns)
        link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        pub = _parse_pubdate(entry.findtext("a:updated", default="", namespaces=ns) or "")
        desc = _strip_html(entry.findtext("a:summary", default="", namespaces=ns) or "")[:600]
        if title and link:
            items.append({"title": title, "url": link, "published": pub, "snippet": desc})
    return items


def fetch_feed(url: str, timeout: float = 20.0) -> list[dict]:
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=_UA) as c:
        resp = c.get(url)
        resp.raise_for_status()
        return parse_rss(resp.text)


def is_funding_article(item: dict) -> bool:
    blob = f"{item.get('title', '')} {item.get('snippet', '')}"
    return bool(_FUNDING_RE.search(blob))


def extract_startups_from_articles(articles: list[dict], source_name: str) -> list[dict]:
    """Extract structured startup dicts from pre-filtered RSS articles in one LLM call."""
    if not articles:
        return []
    lines = []
    for idx, a in enumerate(articles):
        lines.append(
            f"[{idx}] Date: {a['published']} | Title: {a['title']}\n"
            f"Snippet: {a['snippet']}"
        )
    prompt = "ARTICLES:\n\n" + "\n\n".join(lines)
    data = provider.generate_json(
        prompt,
        system=EXTRACT_SYSTEM,
        json_schema=EXTRACT_SCHEMA,
        model=provider.FAST_MODEL,
        max_tokens=2000,
        step="startup extract",
    )
    out: list[dict] = []
    for rec in data.get("startups") or []:
        idx = rec.get("article_idx")
        name = (rec.get("name") or "").strip()
        if not name or not isinstance(idx, int) or not (0 <= idx < len(articles)):
            continue
        art = articles[idx]
        website = (rec.get("website") or "").strip()
        out.append({
            "name": name,
            "country": (rec.get("country") or "").strip(),
            "city": (rec.get("city") or "").strip(),
            "funding_stage": (rec.get("funding_stage") or "").strip().lower(),
            "funding_amount": (rec.get("funding_amount") or "").strip(),
            "funded_at": art.get("published", ""),
            "website": website,
            "domain": extract_domain(website),
            "source": f"rss:{source_name}",
            "source_url": art.get("url", ""),
            "summary": (rec.get("summary") or art.get("snippet") or "").strip(),
        })
    return out


_BREEGA_AT_RE = re.compile(r"@([A-Za-z0-9][A-Za-z0-9 &._-]{1,40})")


def fetch_breega_portfolio(url: str = "https://jobs.breega.com/jobs.json", timeout: float = 15.0) -> list[dict]:
    """Pull portfolio startups directly from Breega's Teamtailor JSON feed (no LLM)."""
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=_UA) as c:
        resp = c.get(url)
        resp.raise_for_status()
        items = resp.json().get("items") or []
    seen: set[str] = set()
    out: list[dict] = []
    for item in items:
        title = (item.get("title") or "").strip()
        jp = item.get("_jobposting") or {}
        org = ((jp.get("hiringOrganization") or {}).get("name") or "").strip()
        m = _BREEGA_AT_RE.search(title)
        name = m.group(1).strip(" -|") if m else org
        if not name or name.lower() == "breega" or name.lower() in seen:
            continue
        seen.add(name.lower())
        places = jp.get("jobLocation") or []
        if isinstance(places, dict):
            places = [places]
        city = country = ""
        for p in places:
            addr = (p or {}).get("address") or {}
            city = city or (addr.get("addressLocality") or "")
            country = country or (addr.get("addressCountry") or "")
        desc = _strip_html(jp.get("description") or "")[:500]
        out.append({
            "name": name,
            "country": country or "France",
            "city": city,
            "funding_stage": "seed",
            "funding_amount": "",
            "funded_at": "",
            "website": "",
            "domain": "",
            "source": "vc:breega",
            "source_url": item.get("url") or url,
            "summary": f"{title}. {desc}".strip()[:600],
        })
    return out


_STATIONF_QUERIES = ("machine learning", "llm", "computer vision", "ai engineer", "nlp", "data scientist")


def fetch_stationf_small_startups(queries: tuple[str, ...] = _STATIONF_QUERIES,
                                  max_employees: int = 150,
                                  hits_per_query: int = 20) -> list[dict]:
    """Pull <=max_employees AI/ML startups from WelcomeKit/Station F's public Algolia
    careers index (no LLM extraction needed)."""
    from ..sources import wttj
    url = f"https://{wttj.APP_ID.lower()}-dsn.algolia.net/1/indexes/wk_cms_jobs_production_careers/query"
    headers = {
        "x-algolia-application-id": wttj.APP_ID,
        "x-algolia-api-key": wttj.API_KEY,
        "referer": "https://www.welcometothejungle.com/",
    }
    seen: set[str] = set()
    out: list[dict] = []
    with httpx.Client(timeout=15.0, headers=headers) as c:
        for q in queries:
            resp = c.post(url, json={
                "query": q,
                "hitsPerPage": hits_per_query,
                "numericFilters": [f"organization.nb_employees<={max_employees}",
                                   "organization.nb_employees>=1"],
            })
            resp.raise_for_status()
            for h in resp.json().get("hits") or []:
                org = h.get("organization") or {}
                name = (org.get("name") or "").strip()
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                office = h.get("office") or {}
                website = (org.get("website_organization") or "").strip()
                slug = (org.get("slug") or "").strip()
                emp = org.get("nb_employees")
                role_title = (h.get("name") or "").strip()
                out.append({
                    "name": name,
                    "country": (office.get("country") or "").strip() or "France",
                    "city": (office.get("city") or "").strip(),
                    "funding_stage": "seed" if (emp and emp <= 50) else "series_a",
                    "funding_amount": f"~{emp} emp" if emp else "",
                    "funded_at": "",
                    "website": website,
                    "domain": extract_domain(website),
                    "source": "vc:stationf",
                    "source_url": f"https://www.welcometothejungle.com/en/companies/{slug}" if slug else "https://jobs.stationf.co",
                    "summary": f"Small team ({emp or '?'} employees) hiring {role_title} ({q}).",
                })
    return out
