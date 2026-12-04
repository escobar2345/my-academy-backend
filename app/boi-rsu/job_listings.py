"""Job-offer feed: stable ids, freshness window, and per-card images.

`GET /api/jobs` returns objects with this shape. `imageUrl` is a company
logo when the Apify item has one, otherwise a landscape Pexels or Unsplash
photo, otherwise null. `imageCredit` is set only for stock photos, whose
terms require photographer attribution.

```json
{
  "id": "apify:1f0c9b2e4a6d8831",
  "title": "Data Analyst",
  "company": "Example Analytics",
  "location": "Remote, United States",
  "type": "Full-time",
  "price": "USD 85000-105000",
  "description": "Turn operational data into reports.",
  "responsibilities": "",
  "requiredSkills": ["SQL", "Excel"],
  "experienceLevel": "Entry level",
  "category": "Data Analysis",
  "applyUrl": "https://careers.example.com/jobs/data-analyst",
  "url": "https://careers.example.com/jobs/data-analyst",
  "postedAt": "2026-12-01T00:00:00Z",
  "imageUrl": "https://images.pexels.com/photos/1/landscape.jpg",
  "imageCredit": {
    "name": "Ada Lovelace",
    "url": "https://www.pexels.com/@ada",
    "source": "Pexels",
    "sourceUrl": "https://www.pexels.com/photo/1"
  }
}
```
"""

import hashlib
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

# The act id in api_server is job-search/job-search. Its public store page
# currently 404s, so these are the logo fields published by the job-search
# actors that take the same input (searchTerms, country, maxResults,
# includeDescription / includeSalary) plus the names the product asked for:
#   companyLogo       silentflow/all-jobs-scraper-ppe, deepmine/career-site-jobs,
#                     LinkedIn job scrapers
#   company_logo      truefetch/job-search
#   company.logo      hirebase/job-search (nested company object)
#   logo, image       other board scrapers
_LOGO_KEYS = (
    "companyLogo",
    "company_logo",
    "companyLogoUrl",
    "company_logo_url",
    "logo",
    "logoUrl",
    "logo_url",
    "image",
    "imageUrl",
    "image_url",
    "thumbnail",
    "employerLogo",
    "employer_logo",
)
_LOGO_NESTS = ("company", "employer", "organization", "companyInfo")
_POSTED_KEYS = (
    "postedAt",
    "posted_at",
    "postedDate",
    "posted_date",
    "datePosted",
    "date_posted",
    "postedAtDate",
    "publishedAt",
    "published_at",
)
_PROVIDER_ID_KEYS = (
    "jobId",
    "job_id",
    "platformId",
    "platform_id",
    "recordId",
    "record_id",
    "id",
)
_RELATIVE_AGE = re.compile(
    r"(\d+)\s*(minute|hour|day|week|month|year)s?\s*ago",
    re.IGNORECASE,
)
_TITLE_NOISE = re.compile(
    r"\b(senior|junior|lead|staff|principal|intern|associate|entry[- ]level)\b",
    re.IGNORECASE,
)
_SCENE_HINTS = (
    (re.compile(r"\b(ui|ux|designer|design)\b", re.IGNORECASE), "laptop"),
    (re.compile(r"\b(data|analyst|analytics)\b", re.IGNORECASE), "office"),
    (re.compile(r"\b(mobile|ios|android)\b", re.IGNORECASE), "smartphone"),
    (re.compile(r"\b(market|seo|content|writer)\b", re.IGNORECASE), "workspace"),
    (re.compile(r"\b(ai|ml|automation|machine)\b", re.IGNORECASE), "technology"),
    (re.compile(r"\b(developer|engineer|frontend|backend|software|programmer)\b", re.IGNORECASE), "laptop"),
)
_QUERY_STOP = {
    "a", "an", "the", "and", "or", "of", "for", "with", "to", "in", "on", "at",
    "jr", "sr",
}
_IMAGE_TIMEOUT = (2, 4)
_UNSPLASH_UTM = "utm_source=boi_academy&utm_medium=referral"

_image_cache = {}
_image_cache_lock = threading.Lock()


def clear_image_cache():
    """Drop memoized stock-photo lookups. Tests use this."""
    with _image_cache_lock:
        _image_cache.clear()


def jobs_max():
    """Newest jobs kept after each refresh. JOBS_MAX, default 20."""
    return _positive_int(os.environ.get("JOBS_MAX", ""), default=20)


def jobs_refresh_seconds():
    """Cache lifetime. JOBS_REFRESH_HOURS, default 12. Zero refreshes every call."""
    raw = (os.environ.get("JOBS_REFRESH_HOURS", "") or "").strip()
    if not raw:
        return 12 * 60 * 60
    try:
        hours = float(raw)
    except ValueError:
        return 12 * 60 * 60
    if hours < 0:
        return 12 * 60 * 60
    return hours * 60 * 60


def stock_photos_configured():
    return bool(_pexels_key() or _unsplash_key())


def normalize_title(title):
    text = re.sub(r"[^a-z0-9\s]", " ", (title or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def image_search_query(title, category):
    """Short stock-photo query, e.g. 'data analyst office' or 'ui designer laptop'."""
    cleaned = _TITLE_NOISE.sub(" ", re.sub(r"\([^)]*\)", " ", title or ""))
    cleaned = re.sub(r"[^A-Za-z0-9\s]", " ", cleaned)
    words = []
    for word in cleaned.lower().split():
        if word in _QUERY_STOP or len(word) < 2:
            continue
        words.append(word)
        if len(words) >= 4:
            break
    blob = "%s %s" % (title or "", category or "")
    scene = "office"
    for pattern, hint in _SCENE_HINTS:
        if pattern.search(blob):
            scene = hint
            break
    if scene not in words:
        words.append(scene)
    return " ".join(words) or "office work"


def company_image_url(item):
    """Company logo/image on an Apify (or NVIDIA) item, if the payload has one."""
    if not isinstance(item, dict):
        return None
    for key in _LOGO_KEYS:
        found = _first_http_url(item.get(key))
        if found:
            return found
    for nest in _LOGO_NESTS:
        block = item.get(nest)
        if not isinstance(block, dict):
            continue
        for key in _LOGO_KEYS:
            found = _first_http_url(block.get(key))
            if found:
                return found
    return None


def assemble_jobs(ai_jobs, apify_jobs, previous=None, *, now=None, limit=None):
    """Normalize a fresh provider batch, sort newest first, and keep `limit` jobs.

    Each refresh replaces the catalog with this batch. Jobs from the previous
    cache that are not in the batch are dropped. A job that shows up again
    keeps its id and, when the new payload has no posted date, its postedAt.
    """
    moment = _as_utc(now)
    cap = jobs_max() if limit is None else limit
    try:
        cap = int(cap)
    except (TypeError, ValueError):
        cap = jobs_max()
    if cap < 1:
        cap = jobs_max()

    previous_posted = {}
    for job in previous or []:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        reused = _reuse_posted(job.get("postedAt"), moment)
        if reused:
            previous_posted[str(job["id"])] = reused

    chosen = []
    seen_ids = set()
    seen_content = set()
    for source, batch in (("apify", apify_jobs or []), ("ai", ai_jobs or [])):
        if not isinstance(batch, list):
            continue
        for item in batch:
            if not isinstance(item, dict):
                continue
            job = _public_job(item, source, moment, previous_posted)
            if not job["title"] and not job["company"] and not job["applyUrl"]:
                continue
            if job["id"] in seen_ids or job["_content"] in seen_content:
                continue
            seen_ids.add(job["id"])
            seen_content.add(job["_content"])
            chosen.append(job)

    chosen.sort(key=lambda job: job["postedAt"], reverse=True)
    trimmed = chosen[:cap]
    for job in trimmed:
        job.pop("_content", None)
    return trimmed


def attach_job_images(jobs):
    """Set imageUrl and imageCredit on each job. Never raises.

    Company logos win. Otherwise one stock lookup is shared by every job
    with the same normalized title. Missing keys, timeouts, and empty
    results leave imageUrl null.
    """
    if not isinstance(jobs, list):
        return
    needs = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        try:
            # A url already chosen (company logo copied by assemble_jobs, or a
            # previous stock photo) stays. Credit is kept only for stock photos.
            existing = _http_url(job.get("imageUrl"))
            if existing:
                if not isinstance(job.get("imageCredit"), dict):
                    job["imageCredit"] = None
                continue
            logo = company_image_url(job)
            if logo:
                job["imageUrl"] = logo
                job["imageCredit"] = None
                continue
            key = normalize_title(job.get("title") or "")
            with _image_cache_lock:
                hit = key in _image_cache
                cached = _image_cache.get(key) if hit else None
            if hit and isinstance(cached, dict):
                job["imageUrl"] = cached.get("imageUrl")
                job["imageCredit"] = cached.get("imageCredit")
                continue
            needs.setdefault(key, []).append(job)
        except Exception:
            job["imageUrl"] = None
            job["imageCredit"] = None

    if needs and not stock_photos_configured():
        for group in needs.values():
            for job in group:
                job["imageUrl"] = None
                job["imageCredit"] = None
        needs = {}

    if needs:
        def resolve(key):
            sample = needs[key][0]
            try:
                found = lookup_stock_image(sample.get("title"), sample.get("category"))
            except Exception:
                found = None
            payload = found or {"imageUrl": None, "imageCredit": None}
            return key, payload

        try:
            workers = min(4, len(needs))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(resolve, list(needs)))
        except Exception:
            results = [(key, {"imageUrl": None, "imageCredit": None}) for key in needs]
        for key, payload in results:
            with _image_cache_lock:
                _image_cache[key] = payload
            for job in needs.get(key, []):
                job["imageUrl"] = payload.get("imageUrl")
                job["imageCredit"] = payload.get("imageCredit")

    for job in jobs:
        if isinstance(job, dict):
            job.setdefault("imageUrl", None)
            job.setdefault("imageCredit", None)


def lookup_stock_image(title, category):
    """Landscape Pexels photo, then Unsplash. None when nothing usable comes back."""
    if not stock_photos_configured():
        return None
    query = image_search_query(title, category)
    pexels_key = _pexels_key()
    if pexels_key:
        try:
            hit = _pexels_search(query, pexels_key)
            if hit:
                return hit
        except (requests.RequestException, ValueError, TypeError):
            pass
    unsplash_key = _unsplash_key()
    if unsplash_key:
        try:
            hit = _unsplash_search(query, unsplash_key)
            if hit:
                return hit
        except (requests.RequestException, ValueError, TypeError):
            pass
    return None


def _public_job(item, source, now, previous_posted):
    title = _first_text(item, ("title", "jobTitle", "positionName", "position"))
    company = _company_name(item)
    location = _first_text(item, ("location", "locationName", "formattedLocation", "jobLocation"))
    apply_url = _first_text(item, (
        "applyUrl", "apply_url", "url", "jobUrl", "jobLink",
        "platformUrl", "platform_url", "officialUrl", "official_url",
    ))
    posted = _posted_at(item, now)
    job_id = _stable_id(source, item, title, company, location, apply_url)
    if posted is None:
        posted = previous_posted.get(job_id) or _format_dt(now)
    logo = company_image_url(item)
    return {
        "id": job_id,
        "title": title,
        "company": company,
        "location": location,
        "type": _first_text(item, ("type", "employmentType", "jobType", "job_type")),
        "price": _price(item),
        "description": _first_text(item, ("description", "jobDescription", "descriptionText")),
        "responsibilities": _joined_text(item.get("responsibilities") or item.get("roleDetails") or item.get("requirements")),
        "requiredSkills": _skills(item),
        "experienceLevel": _first_text(item, (
            "experienceLevel", "experience", "jobLevel", "job_level", "experience_range", "experienceRange",
        )),
        "category": _first_text(item, ("category", "jobCategory", "jobFunction", "job_function", "industry")) or "Technology",
        "applyUrl": apply_url,
        "url": apply_url,
        "postedAt": posted,
        "imageUrl": logo,
        "imageCredit": None,
        "_content": "|".join((
            normalize_title(title),
            normalize_title(company),
            normalize_title(location),
            apply_url.strip().lower(),
        )),
    }


def _stable_id(source, item, title, company, location, url):
    # Generated listings sometimes invent a fresh `id` on every response.
    # Apify ids (and explicit job/platform/record ids) are the stable ones.
    keys = _PROVIDER_ID_KEYS if source != "ai" else tuple(
        key for key in _PROVIDER_ID_KEYS if key != "id"
    )
    for key in keys:
        value = item.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if not isinstance(value, (str, int)):
            continue
        text = str(value).strip()
        if not text:
            continue
        if text.startswith("ai:") or text.startswith("apify:"):
            return text
        return "%s:%s" % (source, text)
    digest = hashlib.sha256("|".join((
        normalize_title(title),
        normalize_title(company),
        normalize_title(location),
        url.strip().lower(),
    )).encode("utf-8")).hexdigest()[:16]
    return "%s:%s" % (source, digest)


def _posted_at(item, now):
    for key in _POSTED_KEYS:
        parsed = parse_posted_at(item.get(key), now)
        if parsed:
            return _format_dt(parsed)
    return None


def parse_posted_at(value, now):
    moment = _as_utc(now)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _RELATIVE_AGE.search(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        deltas = {
            "minute": timedelta(minutes=amount),
            "hour": timedelta(hours=amount),
            "day": timedelta(days=amount),
            "week": timedelta(weeks=amount),
            "month": timedelta(days=30 * amount),
            "year": timedelta(days=365 * amount),
        }
        return moment - deltas[unit]
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _reuse_posted(value, now):
    parsed = parse_posted_at(value, now)
    if parsed is None:
        return None
    return _format_dt(parsed)


def _format_dt(value):
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_utc(value):
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _company_name(item):
    named = _first_text(item, ("companyName", "company_name", "employer"))
    if named:
        return named
    company = item.get("company")
    if isinstance(company, str):
        return company.strip()
    if isinstance(company, dict):
        return _first_text(company, ("name", "companyName", "title"))
    return ""


def _first_text(item, keys):
    if not isinstance(item, dict):
        return ""
    for key in keys:
        text = _as_text(item.get(key))
        if text:
            return text
    return ""


def _as_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, dict):
        for key in ("raw", "formatted", "name", "display"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        parts = []
        for key in ("locality", "region", "country"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        return ", ".join(parts)
    return ""


def _joined_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for entry in value:
            if isinstance(entry, str) and entry.strip():
                parts.append(entry.strip())
            elif isinstance(entry, dict):
                text = entry.get("description") or entry.get("title") or ""
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return " ".join(parts)
    return ""


def _skills(item):
    for key in ("requiredSkills", "required_skills", "skillRequirements", "skills"):
        value = item.get(key)
        if isinstance(value, list):
            names = []
            for skill in value:
                if isinstance(skill, str) and skill.strip():
                    names.append(skill.strip())
                elif isinstance(skill, dict):
                    label = skill.get("name") or skill.get("skill")
                    if isinstance(label, str) and label.strip():
                        names.append(label.strip())
            if names:
                return names
        if isinstance(value, str) and value.strip():
            parts = [part.strip() for part in re.split(r"[,;\n•]+", value) if part.strip()]
            if parts:
                return parts
    return []


def _price(item):
    for key in ("price", "salary", "salaryRange", "salary_range"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return _num_text(value)
    low = _number(item.get("salaryMin"))
    if low is None:
        low = _number(item.get("salary_minimum"))
    high = _number(item.get("salaryMax"))
    if high is None:
        high = _number(item.get("salary_maximum"))
    if low is None and high is None:
        return ""
    if low is not None and high is not None and low != high:
        span = "%s-%s" % (_num_text(low), _num_text(high))
    else:
        span = _num_text(low if low is not None else high)
    currency = _as_text(item.get("salaryCurrency") or item.get("salary_currency"))
    period = _as_text(item.get("salaryPeriod") or item.get("salary_period"))
    return " ".join(part for part in (currency, span, period) if part)


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if not cleaned:
            return None
        try:
            return float(cleaned) if "." in cleaned else int(cleaned)
        except ValueError:
            return None
    return None


def _num_text(value):
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _pexels_key():
    return (os.environ.get("PEXELS_API_KEY", "") or "").strip()


def _unsplash_key():
    return (os.environ.get("UNSPLASH_ACCESS_KEY", "") or "").strip()


def _positive_int(raw, default):
    text = (raw or "").strip()
    if not text:
        return default
    try:
        number = int(text)
    except ValueError:
        return default
    return number if number > 0 else default


def _http_url(value):
    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return None


def _first_http_url(value, depth=0):
    if depth > 3:
        return None
    found = _http_url(value)
    if found:
        return found
    if isinstance(value, dict):
        for key in ("url", "src", "href", "image", "logo", "original", "landscape", "large"):
            found = _first_http_url(value.get(key), depth + 1)
            if found:
                return found
    if isinstance(value, list):
        for entry in value[:5]:
            found = _first_http_url(entry, depth + 1)
            if found:
                return found
    return None


def _pexels_search(query, api_key):
    response = requests.get(
        "https://api.pexels.com/v1/search",
        headers={"Authorization": api_key},
        params={"query": query, "per_page": 5, "orientation": "landscape"},
        timeout=_IMAGE_TIMEOUT,
    )
    if not response.ok:
        return None
    photos = (response.json() or {}).get("photos") or []
    for photo in photos:
        if not isinstance(photo, dict) or _is_portrait(photo):
            continue
        src = photo.get("src") if isinstance(photo.get("src"), dict) else {}
        url = _http_url(src.get("landscape") or src.get("large") or src.get("large2x") or src.get("original"))
        if not url:
            continue
        name = photo.get("photographer") if isinstance(photo.get("photographer"), str) else ""
        profile = _http_url(photo.get("photographer_url"))
        page = _http_url(photo.get("url"))
        return _credit(url, name.strip() or "Pexels", profile or page or "https://www.pexels.com", "Pexels", page or "https://www.pexels.com")
    return None


def _unsplash_search(query, api_key):
    response = requests.get(
        "https://api.unsplash.com/search/photos",
        headers={"Authorization": "Client-ID %s" % api_key, "Accept-Version": "v1"},
        params={"query": query, "per_page": 5, "orientation": "landscape"},
        timeout=_IMAGE_TIMEOUT,
    )
    if not response.ok:
        return None
    results = (response.json() or {}).get("results") or []
    for photo in results:
        if not isinstance(photo, dict) or _is_portrait(photo):
            continue
        urls = photo.get("urls") if isinstance(photo.get("urls"), dict) else {}
        url = _http_url(urls.get("regular") or urls.get("full") or urls.get("small"))
        if not url:
            continue
        user = photo.get("user") if isinstance(photo.get("user"), dict) else {}
        name = user.get("name") if isinstance(user.get("name"), str) else ""
        links = user.get("links") if isinstance(user.get("links"), dict) else {}
        profile = _with_unsplash_utm(_http_url(links.get("html")))
        photo_links = photo.get("links") if isinstance(photo.get("links"), dict) else {}
        page = _with_unsplash_utm(_http_url(photo_links.get("html")))
        return _credit(
            url,
            name.strip() or "Unsplash",
            profile or page or _with_unsplash_utm("https://unsplash.com"),
            "Unsplash",
            page or _with_unsplash_utm("https://unsplash.com"),
        )
    return None


def _credit(image_url, name, profile_url, source, source_url):
    return {
        "imageUrl": image_url,
        "imageCredit": {
            "name": name,
            "url": profile_url,
            "source": source,
            "sourceUrl": source_url,
        },
    }


def _is_portrait(photo):
    width = photo.get("width")
    height = photo.get("height")
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
        return False
    if isinstance(width, bool) or isinstance(height, bool):
        return False
    return width < height


def _with_unsplash_utm(url):
    if not url:
        return url
    if "utm_source=" in url:
        return url
    separator = "&" if "?" in url else "?"
    return "%s%s%s" % (url, separator, _UNSPLASH_UTM)
