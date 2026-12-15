"""One fetcher per recruiting platform. Each returns a list of raw jobs:
{"key", "title", "location", "url", "posted"} — "key" is unique within the source.
"""
import hashlib
import time
import html as htmllib
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

from .http import get_json, get_text, post_json

# Used on big boards (thousands of jobs) instead of downloading everything.
SEARCH_TERMS = ["intern", "internship", "summer", "spring", "insight", "off-cycle", "stage", "placement"]
WD_FULL_SCAN_MAX = 400  # below this many postings, fetch the whole board


def _clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", htmllib.unescape(s)).strip()


def _iso_from_ms(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).date().isoformat()
    except Exception:
        return None


def _date(s):
    return (s or "")[:10] or None


def _dmy(s):
    """'12 Oct 2026' -> '2026-10-12'"""
    try:
        return datetime.strptime((s or "").strip()[:11].strip(), "%d %b %Y").date().isoformat()
    except ValueError:
        return None


def workday_posted(url):
    """Exact publication date of one Workday posting (detail endpoint)."""
    m = re.match(r"https://(([^.]+)\.wd\d+\.myworkdayjobs\.com)/en-US/([^/]+)(/.+)", url)
    if not m:
        return None
    host, tenant, site, path = m.groups()
    d = get_json(f"https://{host}/wday/cxs/{tenant}/{site}{path}")
    return _date((d.get("jobPostingInfo") or {}).get("startDate"))


# ---------------------------------------------------------------- Workday
def _wd_posted(txt):
    txt = (txt or "").lower()
    today = datetime.now(timezone.utc).date()
    if "today" in txt:
        return today.isoformat()
    if "yesterday" in txt:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+? days", txt)
    if m:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    return None


def workday(src):
    """source_id: tenant.wdN/SiteA|SiteB"""
    host_part, sites = src["source_id"].split("/", 1)
    tenant = host_part.split(".")[0]
    host = f"{host_part}.myworkdayjobs.com"
    jobs = {}
    for site in sites.split("|"):
        api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"

        def page(term, offset):
            return post_json(api, {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term})

        def collect(term, max_items):
            offset, total = 0, None
            while True:
                d = page(term, offset)
                if total is None:
                    total = d.get("total", 0)
                posts = d.get("jobPostings", [])
                for p in posts:
                    path = p.get("externalPath")
                    if not path or path in jobs:
                        continue
                    jobs[path] = {
                        "key": path,
                        "title": p.get("title", ""),
                        "location": p.get("locationsText", ""),
                        "url": f"https://{host}/en-US/{site}{path}",
                        "posted": _wd_posted(p.get("postedOn")),
                    }
                offset += 20
                if not posts or offset >= min(total, max_items):
                    return total

        first = page("", 0)
        if first.get("total", 0) <= WD_FULL_SCAN_MAX:
            collect("", WD_FULL_SCAN_MAX)
        else:
            for term in SEARCH_TERMS:
                collect(term, 100)
    return list(jobs.values())


# ---------------------------------------------------------------- Oracle Cloud (JPMorgan, Lazard...)
def oracle(src):
    """source_id: host/siteNumber"""
    host, site = src["source_id"].split("/", 1)
    base = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            f"?onlyData=true&expand=requisitionList&finder=findReqs;siteNumber={site},limit=50,sortBy=POSTING_DATES_DESC")
    jobs = {}

    def collect(keyword, max_items):
        offset, total = 0, 0
        while offset < max_items:
            url = base + f",offset={offset}" + (f",keyword={quote(keyword)}" if keyword else "")
            item = get_json(url)["items"][0]
            total = total or item.get("TotalJobsCount", 0)
            reqs = item.get("requisitionList", [])
            for r in reqs:
                jobs[str(r["Id"])] = {
                    "key": str(r["Id"]),
                    "title": r.get("Title", ""),
                    "location": r.get("PrimaryLocation", ""),
                    "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r['Id']}",
                    "posted": _date(r.get("PostedDate")),
                }
            offset += 50
            if len(reqs) < 50 or offset >= total:
                break
        return total

    total = collect("", 50)
    if total > 300:
        for term in SEARCH_TERMS:
            collect(term, 150)
    elif total > 50:
        collect("", 300)
    return list(jobs.values())


# ---------------------------------------------------------------- Public JSON boards
def greenhouse(src):
    out = []
    for slug in src["source_id"].split("|"):
        for j in get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")["jobs"]:
            out.append({"key": f"{slug}-{j['id']}", "title": j["title"], "location": (j.get("location") or {}).get("name", ""),
                        "url": j["absolute_url"], "posted": _date(j.get("first_published") or j.get("updated_at"))})
    return out


def lever(src):
    return [{"key": j["id"], "title": j["text"], "location": (j.get("categories") or {}).get("location", ""),
             "url": j["hostedUrl"], "posted": _iso_from_ms(j.get("createdAt")),
             "description": (j.get("descriptionPlain") or "") + "\n" + " ".join(x.get("content", "") for x in j.get("lists", []))}
            for j in get_json(f"https://api.lever.co/v0/postings/{src['source_id']}?mode=json")]


def ashby(src):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{src['source_id']}")
    return [{"key": j["id"], "title": j["title"], "location": j.get("location", ""), "url": j["jobUrl"],
             "posted": _date(j.get("publishedAt"))} for j in d["jobs"]]


def smartrecruiters(src):
    """source_id: company slug, or "Board|Firm" for agency boards (e.g. "Wiser|Evercore")."""
    slug, _, only = src["source_id"].partition("|")
    out, offset = [], 0
    while True:
        d = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}")
        for j in d["content"]:
            if only and only.lower() not in json.dumps(j).lower():
                continue
            loc = j.get("location") or {}
            out.append({"key": j["id"], "title": j["name"], "location": ", ".join(x for x in [loc.get("city"), loc.get("country", "").upper()] if x),
                        "url": f"https://jobs.smartrecruiters.com/{slug}/{j['id']}", "posted": _date(j.get("releasedDate"))})
        offset += 100
        if offset >= d.get("totalFound", 0) or offset >= 1000:
            return out


def recruitee(src):
    d = get_json(f"https://{src['source_id']}.recruitee.com/api/offers/")
    return [{"key": str(j["id"]), "title": j["title"], "location": j.get("location") or j.get("city", ""),
             "url": j["careers_url"], "posted": _date(j.get("published_at")),
             "description": (j.get("description") or "") + (j.get("requirements") or "")} for j in d["offers"]]


def workable(src):
    d = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{src['source_id']}")
    return [{"key": j["shortcode"], "title": j["title"], "location": ", ".join(x for x in [j.get("city"), j.get("country")] if x),
             "url": j.get("url") or j.get("shortlink"), "posted": _date(j.get("published_on"))} for j in d["jobs"]]


def pinpoint(src):
    d = get_json(f"https://{src['source_id']}.pinpointhq.com/postings.json")
    return [{"key": str(j["id"]), "title": j["title"], "location": (j.get("location") or {}).get("name", ""),
             "url": j["url"], "posted": None} for j in d["data"]]


def rss(src):
    """source_url: any RSS feed (Teamtailor /jobs.rss, SuccessFactors /services/rss/job/...)."""
    url = src["source_url"] or f"https://{src['source_id']}.teamtailor.com/jobs.rss"
    root = ET.fromstring(get_text(url).encode())
    out = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        title = _clean(it.findtext("title"))
        loc = ""
        for child in it:
            if child.tag.endswith("location") or child.tag.endswith("city"):
                loc = _clean("".join(child.itertext())) or loc
        out.append({"key": it.findtext("guid") or link, "title": title, "location": loc, "url": link,
                    "posted": None})
    return out


# ---------------------------------------------------------------- Bespoke APIs
GS_QUERY = ("query GetCampusRoles($searchQueryInput: RoleSearchQueryInput!) { roleSearch(searchQueryInput: $searchQueryInput) "
            "{ totalCount items { roleId jobTitle descriptionHtml locations { city country } } } }")


def goldman(src):
    out, page = [], 0
    while True:
        d = post_json("https://api-higher.gs.com/gateway/api/v1/graphql", {
            "operationName": "GetCampusRoles", "query": GS_QUERY,
            "variables": {"searchQueryInput": {"page": {"pageSize": 100, "pageNumber": page},
                                               "sort": {"sortStrategy": "POSTED_DATE", "sortOrder": "DESC"},
                                               "filters": [], "experiences": ["CAMPUS"], "searchTerm": ""}}},
            headers={"Origin": "https://higher.gs.com", "Referer": "https://higher.gs.com/"})["data"]["roleSearch"]
        for r in d["items"]:
            num = r["roleId"].split("_")[0]
            locs = ", ".join(sorted({(l.get("city") or l.get("country") or "") for l in r.get("locations") or []} - {""}))
            out.append({"key": r["roleId"], "title": r["jobTitle"], "location": locs,
                        "url": f"https://higher.gs.com/roles/{num}", "posted": None, "description": r.get("descriptionHtml") or ""})
        page += 1
        if page * 100 >= d["totalCount"] or not d["items"]:
            return out


def eightfold(src):
    """source_id: subdomain.eightfold.ai|domain (Morgan Stanley)."""
    host, domain = src["source_id"].split("|")
    out = {}
    for term in SEARCH_TERMS:
        for start in (0, 10, 20, 30, 40):
            d = get_json(f"https://{host}/api/pcsx/search?domain={domain}&query={quote(term)}&start={start}&sort_by=timestamp")
            pos = (d.get("data") or {}).get("positions") or []
            for p in pos:
                out[str(p["id"])] = {"key": str(p["id"]), "title": p["name"], "location": "; ".join(p.get("locations") or []),
                                     "url": f"https://{host}{p.get('positionUrl') or '/careers/job/' + str(p['id'])}",
                                     "posted": _iso_from_ms((p.get("postedTs") or 0) * 1000)}
            if len(pos) < 10:
                break
    return list(out.values())


def beesite(src):
    """Deutsche Bank (and other beesite.de tenants). source_id: api host, e.g. api-deutschebank.beesite.de"""
    out = {}
    for term in SEARCH_TERMS:
        q = {"LanguageCode": "en", "SearchParameters": {"FirstItem": 1, "CountItem": 100,
             "Sort": [{"Criterion": "PublicationStartDate", "Direction": "DESC"}],
             "MatchedObjectDescriptor": ["PositionTitle", "PositionLocation.CityName", "PositionURI", "PublicationStartDate"]},
             "SearchCriteria": [{"CriterionName": "PositionFormattedDescription.Content", "CriterionValue": [term]}]}
        d = get_json(f"https://{src['source_id']}/search/?data={quote(json.dumps(q))}")
        for it in d["SearchResult"]["SearchResultItems"]:
            m = it["MatchedObjectDescriptor"]
            jid = it["MatchedObjectId"]
            out[jid] = {"key": jid, "title": m.get("PositionTitle", ""),
                        "location": ", ".join(l.get("CityName", "") for l in m.get("PositionLocation") or []),
                        "url": f"https://careers.db.com/professionals/search-roles/#/professional/job/{jid}",
                        "posted": _date(m.get("PublicationStartDate"))}
    return list(out.values())


def oleeo(src):
    """Oleeo / TalentLink boards (*.tal.net) used by Morgan Stanley, Evercore, Jefferies...
    Each site has several boards (events, students, experienced hires...): read boards 1 to 6."""
    out = {}
    for board in range(1, 7):
        base = f"https://{src['source_id']}.tal.net/vx/candidate/jobboard/vacancy/{board}/adv/"
        start = 0
        while start < 500:
            try:
                html = get_text(f"{base}?start={start}")
            except Exception:
                if board == 1 and start == 0:
                    raise
                break
            if "Quick Check Needed" in html:
                raise ValueError("vérification anti-robot Oleeo (réessai au prochain scan)")
            if "jobboard" not in html and board == 1 and start == 0:
                raise ValueError("page Oleeo inattendue")
            time.sleep(1)  # be gentle: Oleeo shows a bot check when hit too fast
            fresh = 0
            for block in re.split(r'<(?:li|tr)\b[^>]*class="[^"]*(?:opp-container|opp_\d+)', html)[1:]:  # list or table layout
                m = re.search(r'<a class="subject" href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
                if not m:
                    continue
                href, title = m.groups()
                title = _clean(title)
                slug = re.search(r"/opp/\d+-([^/]+)", href)
                if slug and len(slug.group(1)) > len(title) + 5:  # table layouts show a shortened title
                    title = slug.group(1).replace("-", " ")
                key = re.search(r"/opp/(\d+)", href)
                key = key.group(1) if key else href
                if key in out:
                    continue
                fresh += 1
                fields = {_clean(k).rstrip(":").lower(): _clean(v) for k, v in
                          re.findall(r'candidate-opp-field-label">([^<]+)</span>(.*?)</div>', block, re.S)}
                deadline = _dmy(fields.get("application deadline") or fields.get("registration deadline") or fields.get("closing date"))
                url = re.sub(r"/xf-[0-9a-f]+", "", href)  # drop the per-session token so the URL is stable
                out[key] = {"key": key, "title": title, "location": fields.get("location", ""), "url": url,
                            "posted": None, "deadline": deadline, "event": _dmy(fields.get("event date"))}
            if not fresh or 'href="?start=' + str(start + 50) not in html:
                break
            start += 50
    return list(out.values())


# ---------------------------------------------------------------- Generic HTML
_A = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)


def html_links(src):
    """source_url: page listing jobs; source_id: regex matching job-detail URLs."""
    page = get_text(src["source_url"])
    rx = re.compile(src["source_id"])
    titles = {}
    for attrs, inner in _A.findall(page):
        m = re.search(r'href=["\']([^"\']+)', attrs)
        if m and rx.search(m.group(1)):
            t = re.search(r'title=["\']([^"\']+)', attrs)
            titles.setdefault(htmllib.unescape(m.group(1)), _clean(inner) or (t and _clean(t.group(1))) or "")
    for m in rx.finditer(page):  # links hidden in onclick="location.href=..."
        titles.setdefault(htmllib.unescape(m.group(0)), "")
    out = []
    for href, title in titles.items():
        url = urljoin(src["source_url"], href)
        if not title:
            slug = re.sub(r"(_\d+)?\.aspx$|/job$|\?.*$", "", href.rstrip("/").split("/")[-1])
            title = re.sub(r"^emploi-+", "", slug).replace("-", " ").strip()
        title = re.sub(r"^\d+ - ", "", title)  # iCIMS "1234 - Title"
        out.append({"key": url.split("?")[0], "title": title, "location": "", "url": url, "posted": None})
    return out


_WATCH_WORDS = re.compile(
    r"\bintern(ship)?s?\b|stagiaire|\bstages? (de|d.|en|M&A|analyst|au sein|chez|-|–)|summer (analyst|intern|program)"
    r"|spring (week|insight|program)|insight (day|week|program)|off[- ]cycle|graduate (programme|program)"
    r"|c[ée]sure|vacation scheme|campus recruit|student programme", re.I)


def watch(src):
    """No ATS: watch the careers page and report new internship-related lines of text."""
    page = get_text(src["source_url"])
    page = re.sub(r"<(script|style|noscript|svg|head)\b.*?</\1>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<(br|p|/p|div|/div|li|/li|h\d|/h\d|/a|td|/td|tr|/tr|section|/section)\b[^>]*>", "\n", page, flags=re.I)
    page = re.sub(r"<[^>]*>", " ", page)
    out = []
    for l in {_clean(x) for x in page.split("\n")}:
        if 10 <= len(l) <= 160 and _WATCH_WORDS.search(l) and "<" not in l:
            out.append({"key": hashlib.sha1(l.lower().encode()).hexdigest()[:16], "title": l, "location": "",
                        "url": src["source_url"], "posted": None, "watch": True})
    return out


def join(src):
    """JOIN (join.com): the company page embeds its job list as JSON (island-page-data), 5 per page."""
    out, page = [], 1
    while page <= 20:
        html = get_text(f"https://join.com/companies/{src['source_id']}" + (f"?page={page}" if page > 1 else ""))
        m = re.search(r'id="island-page-data"[^>]*>(.*?)</script>', html, re.S)
        jobs = json.loads(m.group(1))["pageData"]["jobs"]
        for j in jobs["items"]:
            city = j.get("city") or {}
            out.append({"key": str(j["id"]), "title": j["title"],
                        "location": ", ".join(x for x in [city.get("cityName"), city.get("countryName")] if x),
                        "url": f"https://join.com/companies/{src['source_id']}/{j['idParam']}", "posted": _date(j.get("createdAt"))})
        if page >= (jobs.get("pagination") or {}).get("pageCount", 1):
            break
        page += 1
    return out


def bpce(src):
    """BPCE group careers sites (recrutement.natixis.com, recrutement.bpce.fr…): WordPress JSON search, internships only.
    source_id: site host. Flat body (their app's {"params": …} wrapper ignores filters and paging)."""
    host = src["source_id"]
    out, start, total = {}, 0, 1
    while start < total and start < 900:
        d = post_json(f"https://{host}/app/wp-json/bpce/v1/search/jobs",
                      {"lang": "fr", "keyword": "", "external": False, "tax_contract": "stage", "from": start, "size": 100})["data"]
        total, items = int(d.get("total") or 0), d.get("items") or []
        if not items:
            break
        for j in items:
            link = re.search(r"'url': '([^']+)'", str(j.get("link") or ""))
            if not link:
                continue
            out[str(j.get("job_number") or j["post_id"])] = {
                "key": str(j.get("job_number") or j["post_id"]), "title": _clean(htmllib.unescape(j["title"])),
                "location": ", ".join(x for x in [j.get("localisation"), "France" if "france" in str(j.get("localisations")).lower() else ""] if x),
                "url": urljoin(f"https://{host}/", link.group(1)), "posted": _date(j.get("date")),
                "internship": True}
        start += len(items)
    return list(out.values())


def _csod_req(corp, site, n):
    page = get_text(f"https://{corp}.csod.com/ux/ats/careersite/{site}/home/requisition/{n}?c={corp}")
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    if not m:
        return None  # closed or never used: the page is an empty shell
    d = json.loads(m.group(1))
    addr = ((d.get("jobLocation") or [{}])[0].get("Address") or {}) if isinstance(d.get("jobLocation"), list) else {}
    country = (addr.get("addressCountry") or {}).get("Name", "") if isinstance(addr.get("addressCountry"), dict) else ""
    where = ", ".join(x for x in [addr.get("addressLocality") or addr.get("AddressLocality"), country] if x)
    title = _clean(htmllib.unescape(d.get("Title") or d.get("title") or ""))
    city = re.search(r"\b(PARIS|LONDON|MUNICH|MILAN|MADRID|LUXEMBOURG|NEW YORK|FRANKFURT|SEOUL|SINGAPORE|SHANGHAI)\b", title)
    return {"key": str(n), "title": title, "location": where or (city.group(1).title() if city else ""),
            "url": f"https://{corp}.csod.com/ux/ats/careersite/{site}/home/requisition/{n}?c={corp}",
            "posted": _date(d.get("DatePosted") or d.get("datePosted"))}


def csod(src):
    """Cornerstone OnDemand career site. Its search API needs a session token, but each posting has a public page
    with JSON-LD, and requisition numbers are sequential: read from a floor up to 60 unused numbers past the last
    open one. source_id: "corp|site|floor" (raise the floor from time to time)."""
    corp, site, floor = (src["source_id"].split("|") + ["1", "1"])[:3]
    out, n, top, gap = [], int(floor), int(floor), 0
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(6) as ex:
        while gap < 60 and n < int(floor) + 2000:
            batch = list(range(n, n + 6))
            for k, r in zip(batch, ex.map(lambda k: _csod_req(corp, site, k), batch)):
                if r:
                    out.append(r)
                    top = k
            n += 6
            gap = n - 1 - top
    return out


def altays(src):
    """Altays recruiting sites (recrutement.altays-progiciels.com/<client>/fr/offres.html?page=N). source_id: client."""
    base = f"https://recrutement.altays-progiciels.com/{src['source_id']}/fr/offres"
    out = {}
    for page_no in range(1, 41):
        page = get_text(f"{base}.html?page={page_no}")
        found = 0
        for block in page.split('class="jobs__detail__title"')[1:]:
            a = _A.search(block)
            if not a:
                continue
            href, text = a.groups()
            where = re.search(r'badges--color-2"[^>]*>\s*([^<]+?)\s*<', block.split("</li>")[0])
            m = re.search(r'href="(/' + re.escape(src["source_id"]) + r'/fr/offres/([\w-]+)-(\d+)\.html)(\?[^"]*)?"', href)
            if not m or m.group(3) in out:
                continue
            title = _clean(re.sub(r"<[^>]+>", " ", text)) or m.group(2).replace("-", " ")
            out[m.group(3)] = {"key": m.group(3), "title": title[:200], "location": _clean(where.group(1)) if where else "", "posted": None,
                               "url": "https://recrutement.altays-progiciels.com" + m.group(1)}
            found += 1
        if not found:
            break
    return list(out.values())


# ---------------------------------------------------------------- Aggregators (one row = one search, many firms)
# Each job carries its own "company". Searches are listed in searches.csv: source,query,location,label.
def _ago(txt):
    """'il y a 3 jours' / '2 weeks ago' -> ISO date."""
    txt, today = (txt or "").lower(), datetime.now(timezone.utc).date()
    m = re.search(r"(\d+)\s*(minute|heure|hour|jour|day|semaine|week|mois|month)", txt)
    if not m:
        return today.isoformat() if re.search(r"aujourd|today|instant|now", txt) else None
    n, unit = int(m.group(1)), m.group(2)
    days = n * {"minute": 0, "heure": 0, "hour": 0, "jour": 1, "day": 1, "semaine": 7, "week": 7, "mois": 30, "month": 30}[unit]
    return (today - timedelta(days=days)).isoformat()


def linkedin(src):
    """LinkedIn public job search (no login). source_id: "keywords|location". Last 30 days, newest first.
    LinkedIn pads thin results with unrelated jobs and ignores its own job-type filter then: titles must say
    "intern / stage / off-cycle" themselves (no "internship" flag here, unlike JobTeaser and WTTJ)."""
    keywords, _, location = src["source_id"].partition("|")
    out = {}
    for start in (0, 10, 20, 30, 40):
        url = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
               f"keywords={quote(keywords)}&location={quote(location)}&f_TPR=r2592000&f_JT=I&sortBy=DD&start={start}")
        page = get_text(url)
        cards = page.split("<li")[1:]
        for c in cards:
            jid = re.search(r"urn:li:jobPosting:(\d+)", c) or re.search(r"/jobs/view/[^\"?]*?-(\d{6,})", c)
            title = re.search(r'base-search-card__title">(.*?)<', c, re.S)
            if not jid or not title:
                continue
            comp = re.search(r'base-search-card__subtitle">(.*?)</h4>', c, re.S)
            loc = re.search(r'job-search-card__location">(.*?)<', c, re.S)
            posted = re.search(r'datetime="([\d-]+)"', c)
            out[jid.group(1)] = {"key": jid.group(1), "title": _clean(title.group(1)), "company": _clean(comp.group(1)) if comp else "",
                                 "location": _clean(loc.group(1)) if loc else "", "posted": posted.group(1) if posted else None,
                                 "url": f"https://www.linkedin.com/jobs/view/{jid.group(1)}/"}
        if len(cards) < 10:
            break
        time.sleep(1.5)  # gentle: LinkedIn answers 429 when hit too fast
    return list(out.values())


def jobteaser(src):
    """JobTeaser public search (internships). source_id: "keywords"."""
    out = {}
    for page_no in (1, 2, 3):
        page = get_text(f"https://www.jobteaser.com/fr/job-offers?q={quote(src['source_id'])}&contract=internship&page={page_no}")
        cards = page.split('data-testid="jobad-card"')[1:]
        for c in cards:
            link = re.search(r'href="(/fr/job-offers/([0-9a-f-]{36})[^"]*)"[^>]*>(.*?)</a>', c, re.S)
            if not link:
                continue
            field = lambda t: _clean((re.search(rf'data-testid="{t}"[^>]*>(.*?)</(?:p|div|span)>', c, re.S) or [None, ""])[1])
            ago = re.search(r"(il y a [^<]{1,25})", c)
            out[link.group(2)] = {"key": link.group(2), "title": _clean(link.group(3)), "company": field("jobad-card-company-name"),
                                  "location": field("jobad-card-location"), "posted": _ago(ago.group(1)) if ago else None,
                                  "url": "https://www.jobteaser.com" + link.group(1), "internship": True}
        if len(cards) < 10:
            break
        time.sleep(1)
    return list(out.values())


_WTTJ = {}


def _wttj_query(query, filters, pages=5):
    """All hits (newest first), 100 per page: one page alone silently missed older postings on busy searches."""
    d = _wttj_page(query, filters, 0)
    for p in range(1, min(d.get("nbPages") or 1, pages)):
        d["hits"] += _wttj_page(query, filters, p)["hits"]
    return d


def _wttj_page(query, filters, page):
    if not _WTTJ:
        env = get_text("https://www.welcometothejungle.com/api/env")
        _WTTJ.update(re.findall(r'"(PUBLIC_ALGOLIA_APPLICATION_ID|PUBLIC_ALGOLIA_API_KEY_CLIENT)"\s*:\s*"([^"]+)"', env))
    app, key = _WTTJ["PUBLIC_ALGOLIA_APPLICATION_ID"], _WTTJ["PUBLIC_ALGOLIA_API_KEY_CLIENT"]
    return post_json(f"https://{app.lower()}-dsn.algolia.net/1/indexes/wttj_jobs_production_fr_published_at_desc/query",
                     {"query": query, "hitsPerPage": 100, "page": page, "filters": filters},
                     headers={"X-Algolia-Application-Id": app, "X-Algolia-API-Key": key,
                              "Origin": "https://www.welcometothejungle.com", "Referer": "https://www.welcometothejungle.com/"})


def wttj_company(src):
    """One firm's Welcome to the Jungle page (all its postings). source_id: WTTJ company slug."""
    return _wttj_hits(_wttj_query("", f'organization.slug:"{src["source_id"]}"'))


def wttj(src):
    """Welcome to the Jungle (Algolia search used by their site), internships only. source_id: "keywords"."""
    return _wttj_hits(_wttj_query(src["source_id"], "contract_type:internship"))


def _wttj_hits(d):
    out = []
    for h in d.get("hits", []):
        org = h.get("organization") or {}
        offices = h.get("offices") or [{}]
        loc = ", ".join(x for x in [offices[0].get("city"), offices[0].get("country")] if x)
        out.append({"key": h.get("reference") or h["objectID"], "title": h.get("name", ""), "company": org.get("name", ""),
                    "internship": h.get("contract_type") == "internship",
                    "location": loc, "posted": _date(h.get("published_at")),
                    "url": f"https://www.welcometothejungle.com/fr/companies/{org.get('slug')}/jobs/{h.get('slug')}",
                    "description": " ".join(filter(None, [h.get("summary"), h.get("key_missions") and " ".join(h["key_missions"]),
                                                          h.get("profile")])) if isinstance(h.get("key_missions"), list) else h.get("summary") or ""})
    return out


def trackr(src):
    """TrackR (app.the-trackr.com) public tracker API. source_id: "region|industry|season|type",
    e.g. "UK|Finance|2027|spring-weeks". Returns only programmes that are open now (opening date passed,
    closing date not passed): a programme appearing here = it just opened."""
    region, industry, season, kind = src["source_id"].split("|")
    d = get_json(f"https://api.the-trackr.com/programmes?region={quote(region)}&industry={quote(industry)}"
                 f"&season={quote(season)}&type={quote(kind)}")
    today = datetime.now(timezone.utc).date().isoformat()
    out = []
    for p in d.get("programmes", []):
        opens, closes = _date(p.get("openingDate")), _date(p.get("closingDate"))
        if not opens or opens > today or (closes and closes < today):
            continue
        company = (p.get("company") or {}).get("name") or p.get("companyId") or ""
        url = re.sub(r"[?&]utm_[^&]+", "", p.get("url") or "") or "https://app.the-trackr.com/uk-finance/" + kind
        out.append({"key": p["id"], "title": p.get("name", ""), "company": company,
                    "location": ", ".join(p.get("locations") or []) or ("London, UK" if region == "UK" else region),
                    "url": url, "posted": opens, "deadline": closes, "internship": True,
                    "spring": kind == "spring-weeks", "restriction": p.get("eligibility") or None,
                    "categories": p.get("categories") or []})
    return out


def avature(src):
    """Avature career portals (Macquarie, Deloitte UK...). source_url: the portal's SearchJobs page,
    e.g. https://recruitment.macquarie.com/en_US/careers/SearchJobs/. Few results per page: search by keyword."""
    base = src["source_url"].split("?")[0]
    out = {}
    for term in SEARCH_TERMS:
        offset = 0
        while offset < 60:
            page = get_text(f"{base}?search={quote(term)}&jobOffset={offset}")
            fresh, seen_page = 0, set()
            for m in re.finditer(r'<a[^>]+href="([^"]*JobDetail[^"]*)"[^>]*>(.*?)</a>(?=(.{0,1500}))', page, re.S):
                url, title, after = htmllib.unescape(m.group(1)), _clean(m.group(2)), m.group(3)
                jid = re.search(r"jobId=(\d+)|/(\d+)/?(?:[?#]|$)", url)
                if not jid or not title or re.match(r"(view|apply|see|more|email|share)\b", title, re.I):
                    continue
                jid = jid.group(1) or jid.group(2)
                seen_page.add(jid)
                if jid in out:
                    continue
                loc = re.search(r'(?:location|subtitle)[^>]*>\s*([^<]{3,90})<', after, re.I)
                out[jid] = {"key": jid, "title": title, "location": _clean(loc.group(1)) if loc else "", "url": url, "posted": None}
                fresh += 1
            if not fresh or len(seen_page) < 6:
                break
            offset += len(seen_page)
            time.sleep(0.5)
    return list(out.values())

def brassring(src):
    """BrassRing Talent Gateway (UBS). source_url: the gateway home page. The page embeds the most recently
    updated postings ("HotJobs"): enough to catch new ones when read every few minutes."""
    page = get_text(src["source_url"])
    m = re.search(r'id="searchResults" type="hidden" value="([^"]*)"', page)
    if not m:
        raise ValueError("page BrassRing inattendue")
    d = json.loads(htmllib.unescape(m.group(1)))
    out = []
    for job in ((d.get("Jobs") or d.get("HotJobs") or {}).get("Job") or []):
        q = {x["QuestionName"]: x.get("Value") or "" for x in job.get("Questions", [])}
        try:
            posted = datetime.strptime(q.get("lastupdated", ""), "%d-%b-%Y").date().isoformat()
        except ValueError:
            posted = None
        out.append({"key": q.get("reqid") or job.get("Link"), "title": _clean(q.get("jobtitle")), "location": _clean(q.get("formtext23")),
                    "url": job.get("Link") or src["source_url"], "posted": posted})
    return out


def wp_jobs(src):
    """WordPress sites that publish jobs as a post type (BNP Paribas UK). source_url: the REST endpoint,
    e.g. https://www.bnpparibas.co.uk/wp-json/wp/v2/jobs."""
    out = []
    for page in (1, 2, 3):
        try:
            d = get_json(f'{src["source_url"]}?per_page=100&page={page}&orderby=date&order=desc')
        except Exception:
            if page == 1:
                raise
            break
        for j in d:
            out.append({"key": str(j["id"]), "title": _clean((j.get("title") or {}).get("rendered")), "location": "",
                        "url": j.get("link", ""), "posted": _date(j.get("date"))})
        if len(d) < 100:
            break
    return out


def sf_xml(src):
    """SAP SuccessFactors public job feed (all postings). source_id: "host|company",
    e.g. "career5.successfactors.eu|PartnersGroup"."""
    host, company = src["source_id"].split("|")
    x = get_text(f"https://{host}/career?company={company}&career_ns=job_listing_summary&resultType=XML")
    out = []
    for job in x.split("<Job>")[1:]:
        cdata = lambda t: (re.search(rf"<{t}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{t}>", job, re.S) or [None, ""])[1]
        rid, title = cdata("ReqId").strip(), _clean(cdata("JobTitle"))
        if not rid or not title:
            continue
        out.append({"key": rid, "title": title, "location": "", "posted": None, "description": cdata("Job-Description"),
                    "url": f"https://{host}/career?company={company}&career_ns=job_application&career_job_req_id={rid}"})
    return out


def equitas(src):
    """Equitas Finance « Offres du jour »: a hand-curated daily list (M&A, PE, TS) that links to each original posting.
    Rows blurred for members only ("Entreprise · Ville", no link) are skipped."""
    page = get_text("https://www.equitasfinance.org/offres-du-jour")
    out = {}
    for row in page.split('class="row offer-row"')[1:]:
        title = re.search(r'class="offer-title" title="([^"]*)"', row)
        own = re.search(r'href="(/offres-du-jour/offre/([0-9a-f-]+))"', row)
        ext = re.search(r'class="lnk t-small" href="([^"]+)"', row)
        who = re.search(r'class="t-small c-2"[^>]*>(.*?)</span>', row, re.S)
        if not (title and own and ext and who):
            continue
        company, _, location = _clean(htmllib.unescape(re.sub(r"<!--.*?-->", "", who.group(1)))).partition(" · ")
        badges = re.findall(r'class="badge b-blue">([^<]*)<', row)
        out[own.group(2)] = {"key": own.group(2), "title": _clean(htmllib.unescape(title.group(1))), "company": company.strip(),
                             "location": location.strip(), "url": htmllib.unescape(ext.group(1)), "posted": None,
                             "internship": any(re.search(r"stage|intern|alternance", b, re.I) for b in badges)}
    return list(out.values())


def efc(src):
    """eFinancialCareers public search API. source_id: "keywords|countryCode2" (FR, GB, US). Titles must say
    internship themselves (the API ignores the contract filter)."""
    q, _, cc = src["source_id"].partition("|")
    out = {}
    for page_no in (1, 2, 3):
        d = get_json(f"https://job-search-api.efinancialcareers.com/v1/efc/jobs/search?q={quote(q)}&countryCode2={cc or 'FR'}"
                     f"&page={page_no}&pageSize=50&language=en")
        items = d.get("data") or []
        for j in items:
            loc = j.get("jobLocation") or {}
            out[j["id"]] = {"key": j["id"], "title": _clean(j["title"]), "company": j.get("companyName") or j.get("clientBrandName") or "",
                            "location": loc.get("displayName") or "", "posted": _date(j.get("postedDate")),
                            "url": "https://www.efinancialcareers.com" + j["detailsPageUrl"]}
        if len(items) < 50:
            break
    return list(out.values())


AGGREGATORS = {"equitas": equitas, "efc": efc, "linkedin": linkedin, "jobteaser": jobteaser, "wttj": wttj, "trackr": trackr}


FETCHERS = {
    "workday": workday, "oracle": oracle, "greenhouse": greenhouse, "lever": lever, "ashby": ashby,
    "smartrecruiters": smartrecruiters, "recruitee": recruitee, "workable": workable, "pinpoint": pinpoint,
    "rss": rss, "teamtailor": rss, "goldman": goldman, "eightfold": eightfold, "beesite": beesite,
    "oleeo": oleeo, "html": html_links, "watch": watch, "wttj_company": wttj_company, "avature": avature, "brassring": brassring, "wp_jobs": wp_jobs, "sf_xml": sf_xml, "join": join, "bpce": bpce, "csod": csod, "altays": altays,
    **AGGREGATORS,
}
