"""Enrich a target startup: resolve website, fetch homepage/careers, find email & ATS."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import httpx

from ..sources import ats_discovery
from ..sources.ats import _UA, _strip_html
from .match import extract_domain

_CAREER_PATH_RE = re.compile(r"/(?:careers?|jobs?|join(?:-us)?|nous-rejoindre|recrutement|hiring|team|work-with-us)\b", re.I)
_EMAIL_RE = re.compile(r"\b(?:jobs|careers|talent|recrutement|hiring|founders|contact|hello)@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
_HREF_RE = re.compile(r'href=["\']([^"\'#]+)["\']', re.I)
_SKIP_DOMAINS = {
    "linkedin.com", "twitter.com", "x.com", "facebook.com", "instagram.com", "youtube.com",
    "crunchbase.com", "techcrunch.com", "eu-startups.com", "siliconcanals.com", "maddyness.com",
    "tech.eu", "sifted.eu", "google.com", "apple.com", "github.com", "wikipedia.org",
    "mailto", "wordpress.org", "wp.com", "vimeo.com", "medium.com",
}


def _clean_html(raw: str) -> str:
    stripped = re.sub(r"(?is)<(script|style|noscript|svg).*?</\1>", " ", raw or "")
    return re.sub(r"\s+", " ", _strip_html(stripped)).strip()


def _find_website_in_article(article_url: str, startup_name: str, client: httpx.Client) -> str:
    """If the RSS snippet didn't include the startup's website, scan outbound links
    on the funding article for a domain containing a word from the startup's name."""
    if not article_url:
        return ""
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", startup_name.lower()) if t not in {"the", "labs", "tech", "bio", "med", "health"}]
    if not tokens:
        return ""
    try:
        r = client.get(article_url)
        r.raise_for_status()
    except Exception:
        return ""
    pub_domain = extract_domain(article_url)
    for href in _HREF_RE.findall(r.text):
        if not href.startswith("http"):
            continue
        dom = extract_domain(href)
        if not dom or dom == pub_domain or any(dom == s or dom.endswith("." + s) for s in _SKIP_DOMAINS):
            continue
        if any(tok in dom for tok in tokens):
            p = urlparse(href)
            return f"{p.scheme}://{p.netloc}"
    return ""


def enrich_startup(name: str, website: str = "", source_url: str = "",
                   probe_ats: bool = True) -> dict:
    """Fetch homepage + careers page text, extract recruiting email, and probe ATS."""
    careers_url = ""
    contact_email = ""
    detected_ats = ""
    texts: list[str] = []

    with httpx.Client(timeout=12, follow_redirects=True, headers=_UA) as client:
        if not website and source_url:
            website = _find_website_in_article(source_url, name, client)

        if website:
            base = website if "://" in website else "https://" + website
            try:
                r = client.get(base)
                r.raise_for_status()
                html_text = r.text
                texts.append(_clean_html(html_text)[:5000])
                m_email = _EMAIL_RE.search(html_text)
                if m_email:
                    contact_email = m_email.group(0).lower()
                # Look for a /careers or /jobs link on the homepage
                for href in _HREF_RE.findall(html_text):
                    if _CAREER_PATH_RE.search(href):
                        careers_url = urljoin(str(r.url), href)
                        break
            except Exception:
                pass

            if careers_url:
                try:
                    rc = client.get(careers_url)
                    rc.raise_for_status()
                    texts.append("CAREERS PAGE:\n" + _clean_html(rc.text)[:4000])
                    if not contact_email:
                        m_email = _EMAIL_RE.search(rc.text)
                        if m_email:
                            contact_email = m_email.group(0).lower()
                except Exception:
                    pass

        if probe_ats:
            try:
                hit = ats_discovery.probe(name, client=client)
                if hit:
                    detected_ats = f"{hit.ats}:{hit.token}"
            except Exception:
                pass

    return {
        "website": website,
        "domain": extract_domain(website),
        "careers_url": careers_url,
        "detected_ats": detected_ats,
        "contact_email": contact_email,
        "site_text": "\n\n".join(texts)[:10000],
    }
