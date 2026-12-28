#!/usr/bin/env python3
"""Refresh scholar-stats.json (OpenAlex) and data/publications.json
(curated list + ORCID/Crossref + Google Scholar).

data/publications-manual.json is the curated source of truth (categories, first-author
flag, under-review / in-preparation items) and always wins. Works found on ORCID, then on
the Google Scholar profile (conference papers, theses, reports, ...), are appended.

type is one of: journal, conference, thesis, preprint, book, report.
If a work is classified wrongly, add it to publications-manual.json with the right type.

Google Scholar has no API and may block GitHub's servers. The last good read is kept in
data/scholar-cache.json and reused then, so works never vanish from the site.
"""
import datetime, html, json, re, sys, time, urllib.error, urllib.parse, urllib.request

ORCID = "0000-0002-8024-9062"
FAMILY = "zarbipour"
SCHOLAR = "V5aIzssAAAAJ"
SCHOLAR_CACHE = "data/scholar-cache.json"
UA = {"User-Agent": "publications-updater/1.0",
      "Accept": "application/json"}

def get(url, tries=3):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 429 or tries <= 1:
            raise
    time.sleep(5)  # rate limited
    return get(url, tries - 1)

def update_stats():
    a = get(f"https://api.openalex.org/authors/orcid:{ORCID}")
    stats = {
        "citations": a["cited_by_count"],
        "h_index": a["summary_stats"]["h_index"],
        "works": a["works_count"],
        "source": "OpenAlex",
        "updated": datetime.date.today().isoformat(),
    }
    json.dump(stats, open("scholar-stats.json", "w"), indent=1)
    print("stats:", stats)

ORCID_TYPES = {
    "journal-article": "journal", "conference-paper": "conference",
    "conference-abstract": "conference", "conference-poster": "conference",
    "conference-presentation": "conference", "conference-output": "conference",
    "conference-proceedings": "conference", "lecture-speech": "conference",
    "dissertation": "thesis", "dissertation-thesis": "thesis",
    "preprint": "preprint", "working-paper": "preprint",
    "book": "book", "book-chapter": "book", "edited-book": "book",
}
# ResearchGate, Zenodo, figshare: registered with DataCite, so Crossref does not know them
DATACITE = ("10.13140/", "10.5281/", "10.6084/")
CROSSREF_TYPES = {
    "journal-article": "journal", "proceedings-article": "conference", "proceedings": "conference",
    "dissertation": "thesis", "posted-content": "preprint", "book": "book", "book-chapter": "book",
    "monograph": "book", "edited-book": "book",
}

def dig(d, *path):
    for k in path:
        d = (d or {}).get(k)
    return d or ""

def join_names(names):
    return ", ".join(names[:-1]) + (" & " if len(names) > 1 else "") + names[-1] if names else ""

def orcid_works():
    """One entry per ORCID work, with or without a DOI."""
    d = get(f"https://pub.orcid.org/v3.0/{ORCID}/works")
    works = []
    for g in d.get("group", []):
        w = g["work-summary"][0]
        ids = dig(g, "external-ids", "external-id") or []
        doi = next((norm_doi(e["external-id-value"]) for e in ids if e.get("external-id-type") == "doi"), "")
        works.append({
            "type": ORCID_TYPES.get(w.get("type"), "report"),
            "year": dig(w, "publication-date", "year", "value"),
            "title": dig(w, "title", "title", "value"),
            "venue": dig(w, "journal-title", "value"),
            "authors": "",
            "doi": "https://doi.org/" + doi if doi else None,
            "url": dig(w, "url", "value") or None,
            "status": "published",
            "cats": "",
            "first": False,
        })
    return works

def crossref(doi):
    m = get("https://api.crossref.org/works/" + urllib.parse.quote(doi))["message"]
    authors = [x.get("family", "") for x in m.get("author", [])]
    parts = (m.get("issued", {}).get("date-parts") or [[None]])[0]
    return {
        "type": CROSSREF_TYPES.get(m.get("type"), "report"),
        "year": str(parts[0] or ""),
        "title": re.sub(r"<[^>]+>", "", (m.get("title") or [""])[0]),
        "venue": (m.get("container-title") or [""])[0],
        "authors": join_names(authors),
        "doi": "https://doi.org/" + doi,
        "status": "published",
        "cats": "",
        "first": bool(authors) and authors[0].lower() == FAMILY,
    }

def norm_doi(v):
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", (v or "").strip().lower())

def words(t):
    return set(re.findall(r"[a-z0-9]{3,}", t.lower()))

def similar(a, b):
    wa, wb = words(a), words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.6

def classify(venue):
    """Guess the publication type from the venue line Google Scholar shows."""
    v = venue.lower()
    if re.search(r"\bthesis\b|dissertation", v):
        return "thesis"
    if re.search(r"arxiv|ssrn|preprint|rxiv|research square|authorea", v):
        return "preprint"
    # journals whose name starts with "Proceedings of the ..."
    if re.search(r"proceedings of the (institution|national academy|royal society)", v):
        return "journal"
    if re.search(r"conference|\bmeeting\b|symposium|congress|workshop|proceedings|seminar|\bagu\b|\begu\b", v):
        return "conference"
    if not v or re.search(r"10\.13140/|zenodo|github|technical report|\bmanual\b|\bpatent\b", v):
        return "report"
    return "journal"

def parse_scholar(page):
    strip = lambda t: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", t))).strip()
    works = []
    for row in re.findall(r'<tr class="gsc_a_tr">.*?</tr>', page, re.S):
        link = re.search(r'<a href="([^"]*)"[^>]*class="gsc_a_at"[^>]*>(.*?)</a>', row, re.S)
        if not link:
            continue
        gray = re.findall(r'<div class="gs_gray">(.*?)</div>', row, re.S) + ["", ""]
        year = re.search(r'class="gsc_a_h[^"]*">(\d{4})<', row)
        venue = strip(re.sub(r'<span class="gs_oph">.*?</span>', "", gray[1]))
        cid = re.search(r"citation_for_view=([\w:-]+)", link.group(1))
        # "MR Nikoo" -> "Nikoo"
        names = [re.sub(r"^(?:[A-Z]+\s+)+(?=\S)", "", n.strip()) for n in strip(gray[0]).split(",") if n.strip()]
        more = bool(names) and names[-1] in ("...", "…")
        names = names[:-1] if more else names
        kind = classify(venue)
        doi = re.search(r"10\.\d{4,9}/\S+", venue)
        if doi:
            venue = "ResearchGate" if doi.group().startswith("10.13140/") else ""
        works.append({
            "type": kind,
            "year": year.group(1) if year else "",
            "title": strip(link.group(2)),
            "venue": venue,
            "authors": ", ".join(names) + " et al." if more else join_names(names),
            "doi": "https://doi.org/" + doi.group() if doi else None,
            "url": "https://scholar.google.com/citations?view_op=view_citation&hl=en"
                   f"&user={SCHOLAR}&citation_for_view={cid.group(1)}" if cid else None,
            "status": "published",
            "cats": "",
            "first": bool(names) and names[0].lower() == FAMILY,
        })
    return works

def scholar_works():
    """Works on the Scholar profile page; the cached copy when Scholar cannot be read."""
    try:
        url = f"https://scholar.google.com/citations?user={SCHOLAR}&hl=en&oe=utf8&pagesize=100"
        req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
        with urllib.request.urlopen(req, timeout=30) as r:
            page = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
        works = parse_scholar(page)
        if not works:
            raise ValueError("no works on the page (blocked, or the page layout changed)")
    except Exception as e:
        # "::warning::" shows up on the GitHub Actions run page
        print("::warning::Google Scholar not read, using the cached copy:", e)
        try:
            with open(SCHOLAR_CACHE, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return []
    save(SCHOLAR_CACHE, works)
    print("google scholar:", len(works))
    return works

def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)

def find_twin(pubs, new):
    """The entry for the same work, if listed. A talk or a thesis may share its title with a
    journal article, so those only match entries of their own type."""
    doi = norm_doi(new.get("doi"))
    hit = next((p for p in pubs if doi and norm_doi(p.get("doi")) == doi), None)
    if hit:
        return hit
    group = lambda p: p["type"] if p["type"] in ("conference", "thesis") else "other"
    return next((p for p in pubs if group(p) == group(new) and similar(p["title"], new["title"])), None)

# used only for works that have no hand-written "cats"
CATEGORIES = {
    "ml": r"machine learning|deep learning|neural|xg ?boost|transformer|quantum",
    "causal": r"causal",
    "reliability": r"reliability|probabilistic|uncertainty|bayesian|extreme value",
    "coastal": r"coast|\bwave|breakwater|\bberm|ocean|\bsea\b|seawater|gulf|marine|offshore|outfall|desalination",
}

def update_publications():
    with open("data/publications-manual.json", encoding="utf-8") as f:
        pubs = json.load(f)
    for new in orcid_works():
        doi = norm_doi(new["doi"])
        if doi and any(norm_doi(p.get("doi")) == doi for p in pubs):
            continue
        if doi and not doi.startswith(DATACITE):
            try:
                new = crossref(doi)
            except Exception as e:
                # 404: DOI registered elsewhere, keep what ORCID knows
                if getattr(e, "code", None) != 404:
                    print("skip", doi, e)
                    continue
        twin = find_twin(pubs, new)
        if twin is None:
            pubs.append(new)
            print("added from ORCID:", new["title"])
        elif doi and not twin.get("doi"):
            # curated entry without a DOI (under review / in preparation) is now published
            for k in ("doi", "venue", "year", "title"):
                twin[k] = new[k] or twin.get(k)
            twin["status"] = "published"
            print("published, merged into curated entry:", doi)
        else:
            print("duplicate of existing entry, skipped:", new["title"])
    for new in scholar_works():
        twin = find_twin(pubs, new)
        if twin is None:
            pubs.append(new)
            print("added from Google Scholar:", f"[{new['type']}]", new["title"])
        elif not twin.get("authors"):
            twin["authors"], twin["first"] = new["authors"], new["first"]
    for p in pubs:
        if not p.get("cats"):
            p["cats"] = " ".join(c for c, rx in CATEGORIES.items() if re.search(rx, p["title"].lower()))
    pubs.sort(key=lambda p: p.get("year") or "", reverse=True)
    save("data/publications.json", pubs)
    print("publications:", len(pubs))

def main():
    ok = True
    for fn in (update_stats, update_publications):
        try:
            fn()
        except Exception as e:
            ok = False
            print(fn.__name__, "failed:", e, file=sys.stderr)
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
