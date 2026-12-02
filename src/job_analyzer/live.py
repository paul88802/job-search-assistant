"""Live job sources: official, machine-readable feeds instead of search-engine results.

Why: search engines keep job pages indexed long after a job is filled, and many job sites
block automated page reading. In real runs most search hits were closed (404) or blocked
(403/429). The sources below are published for automated use and list jobs open NOW:

  - company job boards (ATS public APIs and feeds): Greenhouse, Lever, Ashby, SmartRecruiters,
    Workable, Recruitee, Teamtailor, Personio
  - remote job sites: Remote OK, Remotive, Himalayas, Jobicy (APIs) and We Work Remotely (RSS).
    Their terms ask to link back to them and credit them as the source: we keep their URLs.

Boards are DISCOVERED from search results: a search hit on jobs.lever.co/qover/... tells us
the company "qover" uses Lever, so all of Qover's current openings can be fetched, even if
the hit itself was a stale, closed posting.

All fetching is plain code (no AI). The full job text is saved locally, so analysts read a
file instead of fetching pages (no timeouts, no JavaScript-rendered pages).
"""

import html
import json
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

from job_analyzer import clock
from job_analyzer import paths
from job_analyzer.jobs import normalize_url, url_id
from job_analyzer.profile import Profile
from job_analyzer.search import (
    ATS_NAMES,
    SearchBatch,
    SearchError,
    SearchResult,
    board_from_url,
    location_ok,
    too_old,
)

USER_AGENT = "job-search-assistant/0.1 (personal job search; +https://github.com/)"
Getter = Callable[[str], bytes]


def http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---- one live job ----

@dataclass
class LiveJob:
    url: str
    title: str
    company: str | None
    location: str | None
    posted_date: str | None
    text: str
    site: str
    source: str  # e.g. "lever:qover", "remoteok", "wwr:remote-devops-sysadmin-jobs"


def html_to_text(raw: str) -> str:
    s = html.unescape(html.unescape(raw or ""))  # Greenhouse content is double-escaped
    s = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "- ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def _iso_date(value) -> str | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            ts = float(value)
            ts = ts / 1000 if ts > 1e11 else ts  # Lever uses milliseconds
            return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" UTC", "+00:00")).date().isoformat()
    except (ValueError, OverflowError):
        try:
            return parsedate_to_datetime(str(value)).date().isoformat()  # RSS dates
        except (TypeError, ValueError):
            return None


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


# ---- fetchers (each takes an injectable `get`, so tests run offline) ----

def fetch_greenhouse(token: str, get: Getter) -> list[LiveJob]:
    data = json.loads(get(f"https://boards-api.greenhouse.io/v1/boards/{quote(token)}/jobs?content=true"))
    return [LiveJob(url=j["absolute_url"], title=j["title"], company=j.get("company_name"),
                    location=(j.get("location") or {}).get("name"),
                    posted_date=_iso_date(j.get("first_published") or j.get("updated_at")),
                    text=html_to_text(j.get("content", "")), site=_site(j["absolute_url"]),
                    source=f"greenhouse:{token}")
            for j in data.get("jobs", [])]


def fetch_lever(token: str, get: Getter, eu: bool = False) -> list[LiveJob]:
    api = "https://api.eu.lever.co" if eu else "https://api.lever.co"  # EU accounts: jobs.eu.lever.co
    data = json.loads(get(f"{api}/v0/postings/{quote(token)}?mode=json"))
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        loc = "; ".join(cats.get("allLocations") or []) or cats.get("location")  # every place it's open to
        if j.get("workplaceType") in ("remote", "hybrid") and loc:
            loc = f"{loc} ({j['workplaceType']})"
        lists = "\n".join(f"{li.get('text', '')}\n{html_to_text(li.get('content', ''))}" for li in j.get("lists", []))
        text = "\n\n".join(p for p in (j.get("descriptionPlain"), lists, j.get("additionalPlain")) if p)
        jobs.append(LiveJob(url=j["hostedUrl"], title=j["text"], company=token, location=loc,
                            posted_date=_iso_date(j.get("createdAt")), text=text,
                            site=_site(j["hostedUrl"]), source=f"lever{'-eu' if eu else ''}:{token}"))
    return jobs


def fetch_ashby(token: str, get: Getter) -> list[LiveJob]:
    data = json.loads(get(f"https://api.ashbyhq.com/posting-api/job-board/{quote(token)}"))
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        places = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
        loc = "; ".join(p for p in places if p) or None  # every place it's open to
        if j.get("isRemote") and loc and "remote" not in loc.lower():
            loc = f"Remote - {loc}"
        jobs.append(LiveJob(url=j["jobUrl"], title=j["title"], company=token, location=loc,
                            posted_date=_iso_date(j.get("publishedAt")),
                            text=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
                            site=_site(j["jobUrl"]), source=f"ashby:{token}"))
    return jobs


def _host_token(token: str) -> str:
    """A company token used as a subdomain (acme.recruitee.com): letters, digits and dashes only."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", token):
        raise ValueError(f"not a valid board name: {token!r}")
    return token


def _remote(place: str | None) -> str:
    return f"Remote - {place}" if place else "Remote"


def fetch_smartrecruiters(token: str, get: Getter, want: Callable[[str], bool] | None = None) -> list[LiveJob]:
    """SmartRecruiters Posting API. The list has no job text, so details are fetched only for
    postings `want` accepts (relevant titles), to keep the number of requests small."""
    base = f"https://api.smartrecruiters.com/v1/companies/{quote(token)}/postings"
    jobs, offset = [], 0
    while True:
        data = json.loads(get(f"{base}?limit=100&offset={offset}"))
        content = data.get("content", [])
        for p in content:
            loc = p.get("location") or {}
            place = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
            if loc.get("remote"):
                place = _remote(place)
            elif loc.get("hybrid") and place:
                place = f"{place} (hybrid)"
            text = ""
            if want is None or want(p.get("name", "")):
                detail = json.loads(get(f"{base}/{quote(str(p['id']))}"))
                sections = (detail.get("jobAd") or {}).get("sections") or {}
                text = "\n\n".join(f"{s.get('title', '')}\n{html_to_text(s.get('text', ''))}".strip()
                                   for s in sections.values() if isinstance(s, dict) and s.get("text"))
            url = f"https://jobs.smartrecruiters.com/{token}/{p['id']}"
            jobs.append(LiveJob(url=url, title=p["name"], company=(p.get("company") or {}).get("name") or token,
                                location=place or None, posted_date=_iso_date(p.get("releasedDate")), text=text,
                                site="jobs.smartrecruiters.com", source=f"smartrecruiters:{token}"))
        offset += len(content)
        if not content or offset >= data.get("totalFound", 0) or offset >= 1000:
            return jobs


def fetch_workable(token: str, get: Getter) -> list[LiveJob]:
    data = json.loads(get(f"https://apply.workable.com/api/v1/widget/accounts/{quote(token)}?details=true"))
    jobs = []
    for j in data.get("jobs", []):
        locs = [l for l in j.get("locations") or [] if not l.get("hidden")] or [j]
        place = "; ".join(", ".join(x for x in (l.get("city"), l.get("country")) if x) for l in locs).strip("; ")
        url = f"https://apply.workable.com/{token}/j/{j['shortcode']}"  # the form search results use
        jobs.append(LiveJob(url=url, title=j["title"], company=data.get("name") or token,
                            location=_remote(place) if j.get("telecommuting") else (place or None),
                            posted_date=_iso_date(j.get("published_on") or j.get("created_at")),
                            text=html_to_text(j.get("description", "")), site="apply.workable.com",
                            source=f"workable:{token}"))
    return jobs


def fetch_recruitee(token: str, get: Getter) -> list[LiveJob]:
    host = f"{_host_token(token)}.recruitee.com"
    data = json.loads(get(f"https://{host}/api/offers/"))
    jobs = []
    for o in data.get("offers", []):
        if o.get("status") not in (None, "published"):
            continue
        place = o.get("location") or ", ".join(x for x in (o.get("city"), o.get("country")) if x)
        loc = _remote(place) if o.get("remote") else (f"{place} (hybrid)" if o.get("hybrid") and place else place)
        text = "\n\n".join(html_to_text(o[k]) for k in ("description", "requirements") if o.get(k))
        jobs.append(LiveJob(url=o.get("careers_url") or f"https://{host}/o/{o.get('slug')}", title=o["title"],
                            company=o.get("company_name") or token, location=loc or None,
                            posted_date=_iso_date(o.get("published_at") or o.get("created_at")),
                            text=text, site=host, source=f"recruitee:{token}"))
    return jobs


def fetch_teamtailor(token: str, get: Getter) -> list[LiveJob]:
    host = f"{_host_token(token)}.teamtailor.com"
    root = ET.fromstring(get(f"https://{host}/jobs.rss"))
    ns = {"tt": "https://teamtailor.com/locations"}
    company = root.findtext("channel/title") or token
    jobs = []
    for item in root.iter("item"):
        places = [", ".join(x for x in (l.findtext("tt:city", namespaces=ns), l.findtext("tt:country", namespaces=ns)) if x)
                  for l in item.findall("tt:locations/tt:location", ns)]
        place = "; ".join(p for p in places if p)
        status = (item.findtext("remoteStatus") or "").casefold()  # none / hybrid / temporary / fully
        loc = _remote(place) if status == "fully" else (f"{place} (hybrid)" if status == "hybrid" and place else place)
        jobs.append(LiveJob(url=item.findtext("link", ""), title=item.findtext("title", ""), company=company,
                            location=loc or None, posted_date=_iso_date(item.findtext("pubDate")),
                            text=html_to_text(item.findtext("description", "")), site=host,
                            source=f"teamtailor:{token}"))
    return jobs


def fetch_personio(token: str, get: Getter) -> list[LiveJob]:
    """Personio's XML feed; companies live on jobs.personio.de or jobs.personio.com."""
    raw, host = None, None
    for host in (f"{_host_token(token)}.jobs.personio.de", f"{token}.jobs.personio.com"):
        try:
            raw = get(f"https://{host}/xml?language=en")
            break
        except urllib.error.HTTPError as e:
            if e.code != 404 or host.endswith(".com"):
                raise
    root = ET.fromstring(raw)
    jobs = []
    for p in root.iter("position"):
        offices = [p.findtext("office")] + [o.text for o in p.findall("additionalOffices/office")]
        text = "\n\n".join(f"{d.findtext('name') or ''}\n{html_to_text(d.findtext('value') or '')}".strip()
                           for d in p.findall("jobDescriptions/jobDescription"))
        jobs.append(LiveJob(url=f"https://{host}/job/{p.findtext('id')}", title=p.findtext("name", ""),
                            company=p.findtext("subcompany") or token,
                            location="; ".join(o for o in offices if o) or None,
                            posted_date=_iso_date(p.findtext("createdAt")), text=text, site=host,
                            source=f"personio:{token}"))
    return jobs


def fetch_remoteok(get: Getter) -> list[LiveJob]:
    data = json.loads(get("https://remoteok.com/api"))
    jobs = []
    for j in data:
        if "position" not in j or "url" not in j:
            continue  # the first element is the API's legal notice
        loc = j.get("location") or "Remote"
        if "remote" not in loc.lower():
            loc = f"Remote - {loc}"
        jobs.append(LiveJob(url=j["url"], title=j["position"], company=j.get("company"), location=loc,
                            posted_date=_iso_date(j.get("date")), text=html_to_text(j.get("description", "")),
                            site="remoteok.com", source="remoteok"))
    return jobs


def fetch_wwr(category: str, get: Getter) -> list[LiveJob]:
    root = ET.fromstring(get(f"https://weworkremotely.com/categories/{category}.rss"))
    jobs = []
    for item in root.iter("item"):
        raw_title = item.findtext("title", "")
        company, _, title = raw_title.partition(": ")
        if not title:
            company, title = None, raw_title
        region = item.findtext("region") or "Remote"
        jobs.append(LiveJob(url=item.findtext("link", ""), title=title, company=company,
                            location=region if "remote" in region.lower() or "anywhere" in region.lower()
                            else f"Remote - {region}",
                            posted_date=_iso_date(item.findtext("pubDate")),
                            text=html_to_text(item.findtext("description", "")),
                            site="weworkremotely.com", source=f"wwr:{category}"))
    return jobs


def _region(text: str | None) -> str:
    """'Europe, Romania' -> 'Remote - Europe; Romania' (';' = several places, any may fit)."""
    region = re.sub(r"\s*,\s*", "; ", (text or "").strip()) or "Worldwide"
    return region if re.search(r"remote|anywhere", region, re.I) else f"Remote - {region}"


def fetch_remotive(category: str, get: Getter) -> list[LiveJob]:
    """Remotive's public API. Its terms: link back to the Remotive job URL and name Remotive as
    the source (we keep its URLs and site), and call it at most a few times a day (once per run)."""
    data = json.loads(get(f"https://remotive.com/api/remote-jobs?category={quote(category)}"))
    return [LiveJob(url=j["url"], title=j["title"], company=j.get("company_name"),
                    location=_region(j.get("candidate_required_location")),
                    posted_date=_iso_date(j.get("publication_date")), text=html_to_text(j.get("description", "")),
                    site="remotive.com", source=f"remotive:{category}")
            for j in data.get("jobs", []) if j.get("url") and j.get("title")]


def fetch_himalayas(query: str, get: Getter, country: str | None = None) -> list[LiveJob]:
    """Himalayas job search. Each job lists the exact countries it hires from."""
    url = f"https://himalayas.app/jobs/api/search?q={quote(query)}"
    if country:
        url += f"&country={quote(country)}"
    data = json.loads(get(url))
    jobs = []
    for j in data.get("jobs", []):
        countries = j.get("locationRestrictions") or []
        jobs.append(LiveJob(url=j.get("guid") or j["applicationLink"], title=j["title"], company=j.get("companyName"),
                            location="Remote - " + ("; ".join(countries) if countries else "Worldwide"),
                            posted_date=_iso_date(j.get("pubDate")),
                            text=html_to_text(j.get("description") or j.get("excerpt", "")),
                            site="himalayas.app", source=f"himalayas:{query}"))
    return jobs


def fetch_jobicy(industry: str, get: Getter, geo: str = "europe") -> list[LiveJob]:
    """Jobicy's public API. Its terms: credit Jobicy with a link and send applications to the
    original job URL (we keep its URLs)."""
    data = json.loads(get(f"https://jobicy.com/api/jobs?count=100&geo={quote(geo)}&industry={quote(industry)}"))
    return [LiveJob(url=j["url"], title=html.unescape(j.get("jobTitle", "")), company=j.get("companyName"),
                    location=_region(j.get("jobGeo")), posted_date=_iso_date(j.get("pubDate")),
                    text=html_to_text(j.get("jobDescription") or j.get("jobExcerpt", "")),
                    site="jobicy.com", source=f"jobicy:{industry}")
            for j in data.get("jobs", []) if j.get("url")]


def search_queries(profile: Profile) -> list[str]:
    """Target titles as search queries: 'Observability / Monitoring Engineer' ->
    'Observability Engineer', 'Monitoring Engineer'; '(AWS)' and similar notes dropped."""
    out: list[str] = []
    for title in profile.target_titles:
        parts = [p.strip() for p in re.sub(r"\(.*?\)", " ", title).split("/") if p.strip()]
        tail = parts[-1].split()[-1] if len(parts) > 1 else ""
        out += [p if not tail or p.split()[-1] == tail else f"{p} {tail}" for p in parts]
    return list(dict.fromkeys(" ".join(q.split()) for q in out))


# ---- relevance: does a live job title match what the user is looking for? ----

GENERIC_WORDS = {"engineer", "engineering", "senior", "junior", "lead", "staff", "principal",
                 "specialist", "medior", "aws", "and", "the", "of"}
# A title must also contain one of these, so "Marketing Manager, Google Cloud" doesn't match "cloud".
ROLE_WORDS = {"engineer", "engineering", "sre", "devops", "devsecops", "architect", "administrator",
              "admin", "reliability", "platform", "infrastructure", "operations", "ops", "cloudops",
              "sysops", "observability", "monitoring", "sysadmin"}


def title_terms(profile: Profile) -> list[str]:
    """'Cloud Operations Engineer' -> 'cloud operations'; 'Site Reliability Engineer' -> also 'sre'."""
    terms: list[str] = []
    for title in profile.target_titles:
        title = re.sub(r"\(.*?\)", " ", title.casefold())
        for part in re.split(r"[/,]", title):
            words = [w for w in re.findall(r"[a-z0-9]+", part) if w not in GENERIC_WORDS]
            if words:
                terms.append(" ".join(words))
    if any("site reliability" in t for t in terms):
        terms.append("sre")
    return list(dict.fromkeys(terms))


# Titles of a different kind of role, even when they contain a target word
# ("Engineering Manager, Platform", "Full Stack Engineer, AI Platform", "AI Model Evaluator").
OTHER_ROLES = ("manager", "director", "head of", "vp", "design", "designer", "sales", "account executive",
               "customer success", "recruiter", "marketing", "legal", "full stack", "fullstack", "frontend",
               "front end", "backend", "back end", "machine learning", "data scientist", "evaluator", "trainer", "ux")


def relevant(title: str, terms: list[str]) -> bool:
    t = " " + re.sub(r"[^a-z0-9]+", " ", title.casefold()) + " "
    has_term = any(f" {term} " in t for term in terms)
    has_role = any(f" {w} " in t for w in ROLE_WORDS)
    other_role = any(f" {w} " in t for w in OTHER_ROLES)
    return has_term and has_role and not other_role


def keyword_hits(text: str, keywords: list[str]) -> int:
    """How many of the profile's keywords (AWS, Terraform, Datadog...) a job text mentions."""
    t = " " + re.sub(r"[^a-z0-9/+#.]+", " ", text.casefold()) + " "
    return sum(1 for k in keywords if f" {k.casefold()} " in t)


# ---- one live collection run ----

@dataclass
class LiveResult:
    batch: SearchBatch
    texts: dict[str, str] = field(default_factory=dict)       # candidate id -> full job text
    boards_ok: set[str] = field(default_factory=set)          # boards fetched successfully
    live_urls: dict[str, dict] = field(default_factory=dict)  # every open job on those boards -> official location/date
    stats: dict = field(default_factory=dict)


def collect_live(profile: Profile, boards: list[str], get: Getter = http_get,
                 today: date | None = None, max_age_days: int = 60) -> LiveResult:
    today = today or clock.today()
    places = [p.casefold() for pl in profile.locations for p in (pl.city, pl.country) if p]
    terms = title_terms(profile)
    sources: list[tuple[str, Callable[[], list[LiveJob]]]] = []
    fetchers = {"greenhouse": fetch_greenhouse, "lever": fetch_lever,
                "lever-eu": lambda t, g: fetch_lever(t, g, eu=True), "ashby": fetch_ashby,
                "workable": fetch_workable, "recruitee": fetch_recruitee, "teamtailor": fetch_teamtailor,
                "personio": fetch_personio}
    for board in boards:
        ats, _, token = board.partition(":")
        if ats == "smartrecruiters":  # job text costs one request per posting: only relevant ones
            sources.append((board, lambda t=token: fetch_smartrecruiters(t, get, want=lambda x: relevant(x, terms))))
        elif fetcher := fetchers.get(ats):
            sources.append((board, lambda f=fetcher, t=token: f(t, get)))
    country = next((pl.country for pl in profile.locations if pl.country), None)
    for feed in profile.live_feeds:
        kind, _, arg = feed.partition(":")
        if feed == "remoteok":
            sources.append((feed, lambda: fetch_remoteok(get)))
        elif kind == "wwr":
            sources.append((feed, lambda c=arg: fetch_wwr(c, get)))
        elif kind == "remotive":
            sources.append((feed, lambda c=arg or "devops": fetch_remotive(c, get)))
        elif kind == "jobicy":
            sources.append((feed, lambda c=arg or "devops": fetch_jobicy(c, get)))
        elif kind == "himalayas":  # a search per target title, limited to the user's country
            for q in search_queries(profile):
                sources.append((f"himalayas:{q}", lambda q=q: fetch_himalayas(q, get, country)))

    result = LiveResult(batch=SearchBatch(site_group="Live sources", queries=[], results=[], errors=[]))
    stats = {"sources": len(sources), "jobs_seen": 0, "relevant": 0, "kept": 0}
    for name, fetch in sources:
        result.batch.queries.append(name)
        try:
            jobs = fetch()
        except Exception as e:  # noqa: BLE001  (any network/parse failure = a coverage gap, not a crash)
            result.batch.errors.append(SearchError(
                site=name, query=name, error_type="access_failure",
                detail=f"{type(e).__name__}: {str(e)[:120]}", retryable=True))
            continue
        if name.split(":")[0] in ATS_NAMES:
            result.boards_ok.add(name)
            result.live_urls.update({normalize_url(j.url): {"location": j.location, "posted_date": j.posted_date}
                                     for j in jobs})
        for j in jobs:
            stats["jobs_seen"] += 1
            if j.text:  # every open job with text: search hits can use it too
                result.texts[url_id(j.url)] = j.text
            if not relevant(j.title, terms):
                continue
            stats["relevant"] += 1
            if not location_ok(j.location, places) or too_old(j.posted_date, today, max_age_days):
                continue
            stats["kept"] += 1
            result.batch.results.append(SearchResult(
                url=j.url, title=j.title, company=j.company, site=j.site,
                posted_date=j.posted_date, location=j.location,
                snippet=f"via {'Remote OK' if j.source == 'remoteok' else j.source}"))
    # Several searches can return the same job: keep one. Then put the jobs that mention most
    # of the profile's keywords first, because only the top of the queue gets analyzed.
    unique = list({normalize_url(r.url): r for r in reversed(result.batch.results)}.values())[::-1]
    score = {r.url: keyword_hits(result.texts.get(url_id(r.url), ""), profile.keywords) for r in unique}
    result.batch.results = sorted(unique, key=lambda r: -score[r.url])
    stats["kept"] = len(unique)
    result.stats = stats
    return result


def discover_boards(batches: list[SearchBatch]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for b in batches:
        for r in b.results:
            board = board_from_url(r.url)
            if board and board.casefold() not in seen:  # 'lever:Qover' and 'lever:qover' are one board
                seen.add(board.casefold())
                found.append(board)
    return found


def save_live_run(result: LiveResult, out_batch) -> None:
    """Write the live batch, the job texts, and the index merge uses to drop stale links."""
    folder = paths.live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.txt"):
        old.unlink()
    for job_id, text in result.texts.items():
        (folder / f"{job_id}.txt").write_text(text, encoding="utf-8")
    out_batch.parent.mkdir(parents=True, exist_ok=True)
    out_batch.write_text(result.batch.model_dump_json(indent=2), encoding="utf-8")
    paths.live_index_file().write_text(json.dumps({
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "boards_ok": sorted(result.boards_ok),
        "live_urls": dict(sorted(result.live_urls.items())),
    }, indent=2), encoding="utf-8")


def load_live_index(max_age_hours: int = 6) -> tuple[set[str], dict[str, dict]]:
    """(boards fetched OK, open job URL -> official location/date) from a recent `live` run.

    Empty if none or too old. An index from an older version (a plain URL list) has no details.
    """
    f = paths.live_index_file()
    if not f.exists():
        return set(), {}
    data = json.loads(f.read_text(encoding="utf-8"))
    age = datetime.now(timezone.utc) - datetime.fromisoformat(data["created_at"])
    if age.total_seconds() > max_age_hours * 3600:
        return set(), {}
    urls = data["live_urls"]
    return set(data["boards_ok"]), urls if isinstance(urls, dict) else {u: {} for u in urls}
