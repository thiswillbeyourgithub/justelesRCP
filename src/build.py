# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "lxml>=5.0",
#   "brotli>=1.1",
#   "tqdm>=4.66",
# ]
# ///
"""Build the static justelesRCP site from the ANSM RCP dump.

Pipeline (id + raw ANSM html) -> (id + cleaned, reskinned static page):

  data/CIS_RCP.csv   TSV: Code_CIS <TAB> RCP_html (CSV-quoted, multi-line);
                     frozen 2022 baseline dump (see scripts/download-data.sh)
  data/rcp/<cis>.html  optional freshness overlay from scrape-rcp.py; wins over
                     the baseline cell for that CIS (empty file = "no RCP")
  data/CIS_bdpm.txt  official BDPM CIS -> drug name mapping (see scripts/download-data.sh)
        |
        v
  dist/
    index.html            instant-search homepage
    style.css  search.js  assets
    search-index.json     [{cis, name, slug}, ...] for client-side search
    rcp/<cis>-<slug>.html cleaned + reskinned RCP page (one per drug)
  + .br precompressed siblings for every text asset (Caddy serves these).

Run:  uv run build.py         (reads ./data, writes ./dist)
"""

from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import html as _stdhtml  # stdlib html.unescape (distinct from lxml's html, below)
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.parse
from datetime import date, datetime
from multiprocessing import Pool
from pathlib import Path

import brotli
from lxml import html as lxml_html

import bdpm  # shared, pure-stdlib BDPM tokenising + frequency scoring

__version__ = "0.71.1"  # single source of truth; bump patch/minor per change

# This script lives in ``src/`` (alongside the frontend templates it renders), so the
# repo root is its parent's parent; data/, src/ and dist/ all hang off that root. In the
# refresh/embed containers the file sits at ``/app/src/build.py`` with data/ + dist/
# mounted at ``/app/data`` + ``/app/dist``, so the same parent.parent anchoring holds.
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SRC = ROOT / "src"
DIST = ROOT / "dist"

CSV_PATH = DATA / "CIS_RCP.csv"
BDPM_PATH = DATA / "CIS_bdpm.txt"
# Optional BDPM joins + the frequency list, used ONLY to build the cross-drug
# backlink index (build_xref_index): the active-substance composition (to seed
# substance link terms and detect mono-substance drugs) and the frequency list
# (to pick, per term, the single most-prescribed target page). All optional; when
# absent the backlink index just covers fewer terms (or none). Same files
# scrape-rcp.py uses to order its scrape queue.
COMPO_PATH = DATA / "CIS_COMPO_bdpm.txt"
GENER_PATH = DATA / "CIS_GENER_bdpm.txt"
FREQUENCY_PATH = DATA / "drugs_frequency.jsonl"
# Freshness overlay written by scrape-rcp.py: one <cis>.html per drug re-fetched
# from the live ANSM site. The CSV above is a frozen 2022 baseline (the only bulk
# RCP dump that exists); the overlay lets us serve current RCPs without abandoning
# the static architecture. An overlay file ALWAYS wins over the CSV cell for the
# same CIS, and an intentionally empty overlay file means "scraped, but this drug
# has no RCP" (so we skip it rather than fall back to a stale baseline cell).
RCP_OVERLAY_DIR = DATA / "rcp"
# EMA overlays: converted product-information HTML for centrally-authorized drugs
# (scrape-ema.py writes data/eu/<cis>.html[.gz], wrapper carries data-ema-date).
# build_stubs renders these as full /eu/ pages; kept separate from data/rcp so
# records() never turns one into a /rcp/ page (the drug's ANSM RCP stays empty).
EU_OVERLAY_DIR = DATA / "eu"
# Per-drug semantic-search section vectors live in dist/<rcp|eu>/<slug>.vec.json,
# written by the embed service (runtime) or embed-rcp.py (offline), NOT baked here:
# build.py only prunes orphaned .vec.json when a slug is dropped (see _prune loops).
# Incremental-build cache. Lives inside dist/ (already gitignored) and records,
# per CIS, the hash of the inputs that produced its page so an unchanged record
# can be reused instead of re-parsed and re-compressed. See main().
MANIFEST_PATH = DIST / ".build-manifest.json"
# Which page template + build code rendered the drug pages in dist/rcp and dist/eu
# (see shell_key). Unlike the manifest it IS deployed, so the copy on the VPS says
# what the live pages were rendered from, and `deploy.sh --quick` (which never ships
# pages) can refuse when the tree's assets expect a different page.
SHELL_KEY_PATH = DIST / "rcp" / ".shell-key"
# Cache of which CIS have a NON-EMPTY baseline RCP cell in CIS_RCP.csv (i.e. would
# render a page). The bulk CSV is frozen (BASELINE_DATE), so this full ~18s parse
# runs once and is reused on every later build, keyed by the CSV's (size, mtime).
# Used by build_xref_index to only ever link to CIS that actually have a page. See
# _baseline_present_cis / _present_cis. Lives in dist/ (already gitignored).
PRESENT_CACHE_PATH = DIST / ".rcp-present.json"
# scrape-rcp.py's manifest: CIS -> {last_fetch (ISO UTC), ...}. Read here only to
# stamp each overlay-sourced page with a real "as of" date for the freshness
# banner (see _load_scrape_dates / _asof_html). Absent on a baseline-only build.
SCRAPE_MANIFEST_PATH = DATA / ".scrape-manifest.json"
# The frozen bulk RCP dump's date (data.gouv.fr upload). Every baseline-sourced
# page carries it as its "as of" date; overlay pages use their scrape date.
BASELINE_DATE = "2022-05-02"
# The site's public origin (no trailing slash). The one place the deployed domain
# lives: sitemap.xml, robots.txt, and every page's <link rel="canonical"> +
# Open Graph URL are built from it (see _abs_url / write_sitemap / _canonical_link).
# A hardcoded constant on purpose (not an env var): render_record / render_eu_page
# run BOTH in the batch build AND in the refresh-service container, and baking the
# origin into build.py's source keeps a re-rendered page's canonical identical to a
# batch-built one, with no env-var plumbing to forget. A self-hoster edits this line.
SITE_URL = "https://justelesrcp.olicorne.org"
# Official ANSM page for one drug (RCP + notice tabs). Each RCP page links it at
# the top so a reader who doubts our copy or spots a bug can check the source.
# Same URL scrape-rcp.py fetches from (PAGE_URL there); kept here to avoid a
# cross-import (build.py can't cheaply import scrape-rcp.py's httpx/click deps).
ANSM_PAGE_URL = "https://base-donnees-publique.medicaments.gouv.fr/medicament/{cis}/extrait"

# The other reader-facing tabs of the SAME ANSM/BDPM drug page, reached by a
# fragment anchor on ANSM_PAGE_URL: the patient Notice, the "Fiche info" and the
# "Bon usage" recommendations. Shown as pills next to BDPM on /rcp/ pages ONLY
# (ansm_tabs=True): a centrally-authorized /eu/ drug has no ANSM RCP, so its BDPM
# page carries no such tab content. (label, fragment) pairs.
ANSM_TABS = (
    ("Notice", "#tab-notice"),
    ("Fiche info", "#tab-fiche-info"),
    ("Bon usage", "#tab-bon-usage"),
)

# External-reference pill row shown at the top of every page (see _ref_links_html).
# BDPM reuses ANSM_PAGE_URL (keyed by CIS: the drug's official BDPM record). HAS,
# EMA, CRAT and Vidal are full-text searches on the drug's active substance (see
# load_substances); the EMA query template is the exact one the EMA site uses for a
# document search. CRAT (lecrat.fr, pregnancy/breastfeeding reference) uses the
# WordPress default search (?s=).
HAS_SEARCH_URL = "https://www.has-sante.fr/jcms/fc_2875171/fr/resultat-de-recherche?text={q}"
EMA_REF_URL = (
    "https://www.ema.europa.eu/en/search?keywords=allwords"
    "&search_api_fulltext={q}&f%5B0%5D=ema_search_entity_is_document%3ADocument"
)
CRAT_SEARCH_URL = "https://www.lecrat.fr/?s={q}"
VIDAL_SEARCH_URL = "https://www.vidal.fr/recherche.html?query={q}"

# The RCP HTML field can be very large; lift the csv field-size ceiling.
csv.field_size_limit(sys.maxsize)


def _code_fingerprint() -> bytes:
    """This build script's own source, minus the __version__ line.

    Any change to the build logic or templates should bust the whole incremental
    cache (outputs may now differ). We exclude the __version__ assignment on
    purpose: the version is decoupled from page content (served at runtime via
    app-version.js), so a version-only bump must NOT force a full rebuild.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    return re.sub(r"(?m)^__version__\s*=.*$", "", src).encode("utf-8")


def shell_key(page_tpl: str) -> str:
    """The page template + build code, without the data-dependent parts of _global_key
    (backlinks, substances). Those change a page's body; this changes its shell, i.e.
    which scripts it loads. On 2026-10-03 a --quick deploy shipped JS that needed
    util.js to pages whose shell predated it, and semantic search died silently."""
    h = hashlib.sha256(_code_fingerprint())
    h.update(b"\0")
    h.update(page_tpl.encode("utf-8"))
    return h.hexdigest()[:16]


def _global_key(
    page_tpl: str,
    xref: dict[str, tuple[str, str, str]],
    substances: dict[str, str] | None = None,
) -> str:
    """Cache key that invalidates every record when the build code, the template,
    the cross-drug backlink index, OR the active-substance link map change.

    The backlink dictionary must be folded in because a page's injected links
    depend on the WHOLE index, not just that record's own inputs (which
    _record_hash covers): adding a drug can introduce a new term that changes an
    unrelated page's body, so a changed index has to bust the whole cache. The
    substance map is folded in for the same reason: it feeds the external-reference
    pill row (_ref_links_html) but is NOT part of _record_hash, so a composition
    change that alters a drug's substance links must bust the cache too."""
    h = hashlib.sha256()
    h.update(_code_fingerprint())
    h.update(b"\0")
    h.update(page_tpl.encode("utf-8"))
    h.update(b"\0")
    h.update(
        json.dumps(sorted((substances or {}).items()), ensure_ascii=False).encode("utf-8")
    )
    h.update(b"\0")
    fp = sorted((term, slug) for term, (_, slug, _) in xref.items())
    h.update(json.dumps(fp, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()


def _record_hash(raw: str, mapped_name: str, asof: str, archived: bool = False) -> str:
    """Per-record cache key: the raw ANSM HTML, the CIS->name mapping value, the
    "as of" date baked into the page's freshness banner, and whether the drug is
    archived (delisted).

    The rendered page is a pure function of (raw, mapped_name, asof, archived,
    template, code); template/code are folded into the global key, so these four
    suffice here. asof is included so a re-scrape that refreshes the date without
    changing the HTML still re-renders the page with the new date. archived is
    included because a drug that gets delisted keeps serving the SAME baseline raw
    at the SAME BASELINE_DATE asof (iter_rcp_raw falls back to the 2022 cell), so
    only the archived flag changes; without it the retired banner would never
    appear (the record would look unchanged and reuse the cached non-archived
    page). The parsed denomination is derived from raw, so it needs no separate
    input.
    """
    h = hashlib.sha256()
    h.update(raw.encode("utf-8"))
    h.update(b"\0")
    h.update(mapped_name.encode("utf-8"))
    h.update(b"\0")
    h.update(asof.encode("utf-8"))
    h.update(b"\0")
    h.update(b"1" if archived else b"0")
    return h.hexdigest()


def _load_manifest() -> dict:
    try:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def slugify(text: str) -> str:
    """ASCII, lowercase, hyphenated slug suitable for a URL path segment."""
    text = bdpm.fold_ascii(text)
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:80] or "rcp"


def load_names() -> dict[str, str]:
    """CIS code -> official drug name, from CIS_bdpm.txt (tab-separated, latin-1).

    Parsed by the shared bdpm.read_catalog (the same reader the backlink index
    and the scrape queue use); a CIS with no name is left out so the caller falls
    back to the HTML denomination. {} if the file is absent, or is a stray
    directory left by a bad single-file bind mount (the refresh container).
    """
    if not BDPM_PATH.is_file():
        print(f"  ! {BDPM_PATH.name} missing; falling back to HTML denomination")
        return {}
    names = {cis: name for cis, name in bdpm.read_catalog(BDPM_PATH) if name}
    print(f"  loaded {len(names)} names from {BDPM_PATH.name}")
    return names


_FR_MONTHS = (
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
)


def _fr_date(iso: str) -> str:
    """'2022-05-02' -> '2 mai 2022' (human French date for the freshness banner)."""
    year, month, day = iso.split("-")
    return f"{int(day)} {_FR_MONTHS[int(month) - 1]} {year}"


# ANSM stamps every RCP body with its own revision date, e.g.
# <span class="DateNotif">ANSM - Mis à jour le : 07/02/2022</span>. All ~12k
# baseline pages and every live scrape carry it. We anchor on the class and grab
# the first DD/MM/YYYY in that element, tolerating extra classes/whitespace/
# entities without depending on the exact "Mis à jour le" wording.
_ANSM_DATE_RE = re.compile(
    r'class="[^"]*\bDateNotif\b[^"]*"[^>]*>[^<]*?(\d{1,2})/(\d{1,2})/(\d{4})'
)


def _ansm_date(html: str) -> str:
    """ANSM's own 'Mis à jour le' revision date (from the DateNotif element),
    as ISO 'YYYY-MM-DD', or '' if absent/unparseable.

    This is when the *official text* was last revised, which is distinct from our
    capture/scrape date (see _asof_html): a drug ANSM last touched in 2021 is
    still its current official text, so this is the meaningful headline date to
    show the reader. Parsed from the cleaned HTML so it matches what is on the
    page byte-for-byte."""
    m = _ANSM_DATE_RE.search(html)
    if not m:
        return ""
    day, month, year = (int(g) for g in m.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:  # a malformed date like 32/13/2022
        return ""


def _load_scrape_dates() -> dict[str, str]:
    """CIS -> 'YYYY-MM-DD' of its last successful scrape, from scrape-rcp.py's
    manifest. Used to stamp each overlay-sourced page with a real 'as of' date;
    returns {} when the manifest is absent (baseline-only build)."""
    dates: dict[str, str] = {}
    for cis, entry in _read_scrape_manifest().items():
        entry = entry or {}
        # An old-format error entry stamped last_fetch with the FAILED attempt's
        # time; it is not a capture date (new error entries keep the last success).
        if entry.get("status") == "error" and "last_error" not in entry:
            continue
        stamp = entry.get("last_fetch")
        if not stamp:
            continue
        try:
            dates[cis] = datetime.fromisoformat(stamp).date().isoformat()
        except ValueError:
            continue
    return dates


def _load_ema_links() -> dict[str, str]:
    """CIS -> direct EMA product-information PDF URL, from scrape-rcp.py's manifest.

    scrape-rcp.py's extract_ema_pdf harvests, from each scraped ANSM page, the
    real href to the EMA-published SmPC/notice PDF (present only on centrally-
    authorized, empty-RCP drugs). build_stubs prefers this exact link over the
    EMA brand search. Returns {} when the manifest is absent (baseline-only
    build); a CIS not yet re-scraped since this feature landed simply won't
    appear and its stub falls back to the search URL."""
    return bdpm.ema_links(_read_scrape_manifest())


def _load_aip_refs() -> dict[str, str]:
    """CIS of a parallel import (AIP, "autorisation d'importation parallèle") -> CIS of
    its reference spécialité, from the ``aip_ref`` field scrape-rcp.py's
    extract_aip_ref harvests off the AIP's ANSM page. An AIP has no RCP of its own (its
    ANSM page sends the reader to the reference's), so it renders no page; see
    aip_search_rows for how it stays findable."""
    return {cis: e["aip_ref"] for cis, e in _read_scrape_manifest().items()
            if isinstance(e, dict) and CIS_RE.match(str(e.get("aip_ref", "")))}


def aip_search_rows(refs: dict[str, str], names: dict[str, str],
                    index: list[dict]) -> list[dict]:
    """Search-index rows for parallel imports: ``{cis, name, slug, aip}`` where ``slug``
    is the REFERENCE's /rcp/ page and ``aip`` its name, so searching the import's name
    (e.g. VENTOLINE in a parallel-import pack) opens the RCP that applies to it and
    search.js says whose it is. No page of its own: it would duplicate the reference's
    text and add thin-content SEO surface. An import whose reference renders no page,
    or that renders a page itself, gets no row."""
    by_cis = {e["cis"]: e for e in index}
    rows = []
    for cis, ref in sorted(refs.items()):
        target = by_cis.get(ref)
        if target and cis not in by_cis and names.get(cis):
            rows.append({"cis": cis, "name": names[cis], "slug": target["slug"],
                         "aip": target["name"]})
    return rows


def _read_scrape_manifest() -> dict:
    """scrape-rcp.py's manifest, or {} when absent/unreadable (baseline-only build)."""
    try:
        raw = json.loads(SCRAPE_MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _overlay_path(cis: str, overlay_dir: Path | None = None) -> Path | None:
    """Return the overlay file for a CIS, or None if none exists.

    scrape-rcp.py stores each overlay either plain (``<cis>.html``) or gzipped
    (``<cis>.html.gz``), depending on RCP_OVERLAY_GZIP at scrape time, and keeps
    only one of the two. We read whichever is present transparently; if both
    somehow coexist (format flipped mid-cache), the newest by mtime wins.
    ``overlay_dir`` defaults to the ANSM overlays (resolved at CALL time from the
    module global, so a runtime override / test monkeypatch of RCP_OVERLAY_DIR is
    honored: a default argument would freeze the original at def time); build_stubs
    passes EU_OVERLAY_DIR for the converted EMA overlays.
    """
    if overlay_dir is None:
        overlay_dir = RCP_OVERLAY_DIR
    cands = [
        p for p in (overlay_dir / f"{cis}.html.gz", overlay_dir / f"{cis}.html")
        if p.exists()
    ]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


# Canonical CIS matcher (an 8-digit code): the one Python definition, shared by the
# overlay iterators and the embed service (which imports build).
CIS_RE = re.compile(r"^\d{8}$")


def _overlay_cis(overlay_dir: Path) -> set[str]:
    """The CIS that have an overlay file (plain or gzipped, any size) in
    ``overlay_dir``, read off the filenames: the CIS is the name up to the first dot.
    Empty when the directory is missing. Resolve one CIS's file with _overlay_path."""
    if not overlay_dir.is_dir():
        return set()
    names = (p.name.split(".", 1)[0]
             for p in (*overlay_dir.glob("*.html"), *overlay_dir.glob("*.html.gz")))
    return {cis for cis in names if CIS_RE.match(cis)}


def _read_overlay(path: Path) -> str:
    """Decode an overlay file to HTML text, transparently un-gzipping if needed.

    A zero-byte file is the "scraped, no RCP" sentinel and decodes to "" in
    either format (we never gzip an empty overlay), so the caller skips it
    without attempting to gunzip 0 bytes.
    """
    data = path.read_bytes()
    if not data:
        return ""
    if path.suffix == ".gz":
        return gzip.decompress(data).decode("utf-8")
    return data.decode("utf-8")


def _overlay_date(cis: str) -> str:
    """Fallback 'as of' date for an overlay with no manifest entry: the scrape time
    a gzip overlay carries in its header (``bdpm.overlay_stamp``), else the overlay
    file's own modification date. '' if it cannot be read."""
    path = _overlay_path(cis)
    if path is None:
        return ""
    try:
        stamp = bdpm.overlay_stamp(path)
        if stamp is not None:
            return stamp.date().isoformat()
        return date.fromtimestamp(path.stat().st_mtime).isoformat()
    except OSError:
        return ""


def rcp_archived(cis: str) -> bool:
    """True when this CIS has a ZERO-BYTE ANSM overlay: it was re-scraped and the
    live ANSM site no longer publishes an RCP, i.e. the drug was delisted/retired
    from BDPM. The page then falls back to serving the frozen 2022 baseline text,
    flagged as archived: a "retired" banner on the page (_retired_banner_html) and
    a [RETIRÉ] tag in the search results (the ``ret`` flag on its index row).

    This is the mechanical zero-byte test only (cheap ``st_size``; a zero-byte
    ``.html.gz`` is size 0 too, since we never gzip an empty overlay). A centrally
    authorized EU drug also has an empty ANSM RCP, but its baseline CSV cell is
    empty as well, so it renders under /eu/ and never reaches an RCP render/search
    row; callers that may be handed an EU CIS (the refresh service) still guard on
    _is_eu first. Shared by render_record, the search-index ``ret`` enrichment, and
    the refresh service's status endpoint so all three agree on what "archived" is.
    """
    path = _overlay_path(cis)
    if path is None:
        return False
    try:
        return path.stat().st_size == 0
    except OSError:
        return False


def _baseline_present_cis() -> set[str]:
    """CIS whose frozen baseline CSV cell has a non-empty RCP (would render a page).

    ~15% of CIS have an empty RCP field and are pageless; a cross-drug link must
    never target one (it would 404). The bulk CSV is frozen at BASELINE_DATE, so
    this ~18s full parse is memoised in PRESENT_CACHE_PATH keyed by the CSV's
    (size, mtime): the set is recomputed only if the CSV ever changes, keeping
    incremental rebuilds fast. Returns an empty set when there is no CSV (an
    overlay-only build); overlay presence is layered on in _present_cis.
    """
    if not CSV_PATH.exists():
        return set()
    st = CSV_PATH.stat()
    sig = [st.st_size, int(st.st_mtime)]
    try:
        cached = json.loads(PRESENT_CACHE_PATH.read_text(encoding="utf-8"))
        if cached.get("sig") == sig:
            return set(cached.get("cis", []))
    except (OSError, ValueError):
        pass
    present: set[str] = set()
    with CSV_PATH.open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        next(reader, None)  # header
        for row in reader:
            if len(row) >= 2 and row[0].strip() and row[1].strip():
                present.add(row[0].strip())
    try:
        PRESENT_CACHE_PATH.write_text(
            json.dumps({"sig": sig, "cis": sorted(present)}), encoding="utf-8"
        )
    except OSError:
        pass
    return present


def _present_cis() -> set[str]:
    """Set of CIS that will actually render a page this build.

    The cached baseline presence set, adjusted by overlays exactly as
    iter_rcp_raw resolves them: a non-empty overlay adds/keeps a CIS (including
    an overlay-only drug absent from the baseline), while an EMPTY overlay (the
    "scraped, no RCP" delisting sentinel) changes nothing: a delisted drug whose
    2022 baseline cell has text still renders as an ARCHIVED page (see
    rcp_archived), and one with an empty baseline was never present anyway.
    Emptiness is read off ``st_size`` (as rcp_archived does), so no overlay is
    decompressed here. build_xref_index restricts every link target to this set
    so no link 404s.
    """
    present = _baseline_present_cis()
    for cis in _overlay_cis(RCP_OVERLAY_DIR):
        path = _overlay_path(cis)
        try:
            if path is not None and path.stat().st_size > 0:
                present.add(cis)
        except OSError:
            continue
    return present


def page_cis_from_dist() -> set[str]:
    """Set of CIS that have a built page on disk (``dist/rcp/<cis>-<slug>.html``).

    Derived by globbing the rendered output rather than the source data, for
    callers that lack the ANSM source (the refresh service mounts ``dist/rcp`` but
    not ``CIS_RCP.csv``). The main build uses _present_cis instead, which is
    source-derived and correct even before any page has been rendered.
    """
    rcp_dir = DIST / "rcp"
    if not rcp_dir.is_dir():
        return set()
    return {p.name.split("-", 1)[0] for p in served_pages(rcp_dir)}


def iter_rcp_raw(scrape_dates: dict[str, str] | None = None, stats: dict | None = None):
    """Yield ``(cis, raw, asof)`` for every drug that renders an RCP page.

    Sources merged with the scraped ``data/rcp`` overlay winning over the 2022 CSV
    cell. An empty overlay means "scraped, no RCP" (delisted): the baseline cell is
    then kept as an ARCHIVED page if it has text (render_record adds the retired
    banner), else the CIS is skipped. Overlay-only CIS absent from the baseline are
    yielded afterwards. ``asof`` is the freshness date (scrape date for overlay data,
    else BASELINE_DATE). This is the importable core of main()'s ``records()`` (the
    semantic-search embedders use iter_overlay_raw instead: crawled pages only).
    ``stats``, if given, gets ``stats['empty']`` incremented for each skipped empty RCP.
    """
    if scrape_dates is None:
        scrape_dates = _load_scrape_dates()

    def _overlay(cis: str) -> str | None:
        # A present overlay always supersedes the CSV cell (fresher); an empty file
        # is a real "scraped, no RCP" value returned as "" so the caller skips it.
        if not RCP_OVERLAY_DIR.is_dir():
            return None
        path = _overlay_path(cis)
        return _read_overlay(path) if path is not None else None

    def _bump_empty() -> None:
        if stats is not None:
            stats["empty"] = stats.get("empty", 0) + 1

    seen: set[str] = set()
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh, delimiter="\t")
            next(reader, None)  # header: Code_CIS / RCP_html
            for row in reader:
                if len(row) < 2:
                    continue
                cis = row[0].strip()
                seen.add(cis)
                overlay = _overlay(cis)
                if overlay is None:
                    raw, asof = row[1], BASELINE_DATE
                elif not overlay.strip():
                    # Empty overlay = "scraped, no RCP" (the drug was delisted from
                    # BDPM). If the 2022 baseline still carries the text, KEEP serving
                    # it as an ARCHIVED page (render_record bakes the retired banner
                    # off rcp_archived(cis), keyed on this same zero-byte overlay); the
                    # asof stays BASELINE_DATE since that stale 2022 copy is what shows.
                    # Only truly drop the page when there is no baseline text either.
                    if not row[1].strip():
                        _bump_empty()
                        continue
                    raw, asof = row[1], BASELINE_DATE
                else:
                    raw, asof = overlay, scrape_dates.get(cis) or _overlay_date(cis)
                if not raw.strip():
                    _bump_empty()  # no published RCP (or empty overlay)
                    continue
                yield cis, raw, asof
    # Overlay-only drugs: scraped CIS that never existed in the 2022 baseline. The
    # CIS is the filename up to the first dot (8 digits, never dotted).
    for cis in sorted(_overlay_cis(RCP_OVERLAY_DIR)):
        if cis in seen:
            continue
        raw = _overlay(cis)
        if raw is None:
            continue
        if not raw.strip():
            _bump_empty()
            continue
        yield cis, raw, scrape_dates.get(cis) or _overlay_date(cis)




# --- cross-drug backlinks (xref) --------------------------------------------
# An RCP body often names OTHER drugs or active substances (e.g. a
# contraindication mentioning "ritonavir"). build_xref_index() builds, once per
# build, a map of linkable term -> the single canonical page to link it to, and
# _linkify() wraps those mentions in the RCP body with <a> links (plus a
# "Médicaments liés" section, see _xref_html). Matching is deliberately
# conservative: whole-word, accent-folded, >= _XREF_MIN_LEN chars, a curated
# stoplist of common French/pharmaceutical words, each term linked only once per
# page, capped at _XREF_MAX_LINKS, and never linking a page to itself.
_XREF_MIN_LEN = 6
_XREF_MAX_LINKS = 15

# Common French + pharmaceutical words that occur inside substance/brand names
# (salts, dosage forms, generic vocabulary) but must NEVER become links: they are
# frequent in RCP prose and would produce noisy, wrong cross-links.
_XREF_STOP = frozenset("""
SODIUM CHLORHYDRATE SULFATE ACIDE POTASSIUM CALCIUM MAGNESIUM MONOHYDRATE
DIHYDRATE ANHYDRE HYDROXYDE PHOSPHATE CITRATE TARTRATE MALEATE MESILATE
BROMHYDRATE ACETATE CHLORURE GLUCOSE FUMARATE GLUCONATE LACTATE NITRATE
BENZOATE STEARATE OXALATE SUCCINATE DIPROPIONATE
COMPRIME COMPRIMES GELULE GELULES POUDRE SUSPENSION INJECTABLE PELLICULE
PELLICULEE ENROBE ENROBEE SECABLE DISPERSIBLE EFFERVESCENT EFFERVESCENTE
LIBERATION PROLONGEE MODIFIEE FLACON AMPOULE SACHET BUVABLE ORALE RECTALE
NASALE CUTANEE VAGINALE OPHTALMIQUE SOLUTION SOLVANT EMULSION DISPERSION
GRANULES POMMADE COLLYRE GOUTTES UNIDOSE RECIPIENT PERFUSION SIROP CREME
MICROGRAMMES MILLIGRAMMES GASTRORESISTANT GASTRORESISTANTE LYOPHILISAT
INHIBITEUR INHIBITEURS ENZYME RECEPTEUR RECEPTEURS SYSTEME TRAITEMENT
PATIENT PATIENTS EFFETS INDICATION POSOLOGIE GROSSESSE ALLAITEMENT VITAMINE
VITAMINES HORMONE PROTEINE PROTEINES HUMAINE HUMAIN ADULTE ADULTES ENFANT
ENFANTS ASSOCIATION RESISTANT PLAQUETTAIRE PLASMATIQUE SANGUINE CELLULE
CELLULES DILUTION DILUTIONS DEGRE COMPRISE COMPRISES HERBA PLANTA RADIX
FOLIUM RECOMBINANT ACTIVITE BYPASSING FACTEUR COAGULATION IMMUNOGLOBULINE
ALLERGENIQUE POLYOSIDE
""".split())


def _make_fold_table() -> dict[int, int]:
    """Length-preserving fold: lowercase -> uppercase, accented Latin -> base
    ASCII, everything else unchanged. Used so a text node's folded form aligns
    1:1 (same length) with the original, letting match offsets on the folded
    string index straight back into the original text (which keeps its case and
    accents in the visible link)."""
    table: dict[int, int] = {lo: lo - 32 for lo in range(ord("a"), ord("z") + 1)}
    for chars, base in (
        ("àâäáãå", "A"), ("ç", "C"), ("èéêë", "E"), ("ìíîï", "I"),
        ("ñ", "N"), ("òóôöõ", "O"), ("ùúûü", "U"), ("ýÿ", "Y"),
    ):
        for c in chars:
            table[ord(c)] = ord(base)
            table[ord(c.upper())] = ord(base)
    return table


_FOLD_TABLE = _make_fold_table()


def build_xref_index(
    names: dict[str, str], page_cis: set[str]
) -> dict[str, tuple[str, str, str]]:
    """Map a linkable term (accent-folded uppercase word) -> canonical target
    ``(cis, slug, display_name)``.

    Terms come from two sources: each drug's BRAND ROOT (the first clean word of
    its denomination, e.g. DOLIPRANE) and, for MONO-substance drugs only, its
    ACTIVE-SUBSTANCE tokens (e.g. RITONAVIR). Restricting substances to
    mono-substance drugs keeps "paracétamol" pointing at a paracetamol drug
    rather than some combination product that merely contains it. A term is only
    kept if it also appears in the frequency list of real drug/substance names:
    that whitelist is what stops descriptive words baked into substance
    denominations (e.g. STAMARIL's "virus de la fièvre jaune", HOLOCLAR's
    "cellules ... contenant ...") from turning common words like "fièvre" or
    "contenant" into links. Per term the target is chosen by prescription
    frequency (mono targets preferred, then the frequency score from the same
    list scrape-rcp.py uses, then file order), so e.g. RITONAVIR -> NORVIR,
    OMEPRAZOLE -> MOPRAL.

    ``page_cis`` is the set of CIS that actually render a page (see _present_cis /
    page_cis_from_dist). Only those may be link targets: ~15% of CIS have an empty
    RCP and are pageless, so linking to one would 404 (e.g. HELICOBACTER's only
    carriers are pageless breath-test diagnostics, which made "Helicobacter pylori"
    a broken link on amoxicillin pages). A term whose best-scored carrier is
    pageless falls back to its best carrier that does have a page, or drops out
    entirely if none do. Returns {} when CIS_bdpm.txt or the frequency list is
    missing (nothing safe to link)."""
    # is_file (not exists): a missing OR stray-directory single-file mount (a bad
    # bind mount in the refresh container) degrades to no backlinks, never a crash.
    if not BDPM_PATH.is_file() or not FREQUENCY_PATH.is_file():
        return {}
    catalog = bdpm.read_catalog(BDPM_PATH)
    signals = bdpm.substance_signals(catalog, COMPO_PATH, GENER_PATH)
    single, multi, p25 = bdpm.load_frequency(FREQUENCY_PATH)
    scores, _ = bdpm.score_catalog(signals, single, multi, p25)
    # Only real drug/substance names (single-word frequency terms) may become
    # link terms; this whitelist is the primary false-positive guard.
    whitelist = set(single)
    order = {cis: i for i, (cis, _) in enumerate(catalog)}
    keep = {cis for cis, _ in catalog}

    # Composition: per CIS, the count of distinct active principles (distinct
    # "numéro de liaison SA/FT", column 7 -> mono when 1) and the union of
    # active-substance-denomination tokens (column 3).
    liaisons: dict[str, set[str]] = {}
    sub_tokens: dict[str, set[str]] = {}
    if COMPO_PATH.is_file():
        with COMPO_PATH.open(encoding="latin-1") as fh:
            for line in fh:
                parts = line.split("\t")
                if len(parts) <= 7:
                    continue
                cis = parts[0].strip()
                if cis not in keep:
                    continue
                liaisons.setdefault(cis, set()).add(parts[7].strip())
                sub_tokens.setdefault(cis, set()).update(bdpm.tokens(parts[3]))

    best: dict[str, tuple[tuple, str]] = {}

    def consider(term: str, cis: str, mono: bool) -> None:
        if (len(term) < _XREF_MIN_LEN or term not in whitelist
                or term in _XREF_STOP or not term.isalpha()
                or cis not in page_cis):  # never target a pageless CIS (would 404)
            return
        key = (mono, scores.get(cis, 0.0), -order[cis])
        cur = best.get(term)
        if cur is None or key > cur[0]:
            best[term] = (key, cis)

    for cis, denom in catalog:
        head = denom.split(",")[0].strip()
        if not head:
            continue
        first = head.split()[0]  # brand root: a single clean alpha word only
        if first.isalpha():  # False for combos like "LOPINAVIR/RITONAVIR"
            mono = len(liaisons.get(cis, ())) <= 1
            for t in bdpm.tokens(first):
                consider(t, cis, mono)
    for cis, toks in sub_tokens.items():
        if len(liaisons.get(cis, ())) == 1:  # substances: mono-substance drugs only
            for t in toks:
                consider(t, cis, True)

    xref: dict[str, tuple[str, str, str]] = {}
    for term, (_, cis) in best.items():
        name = names.get(cis)
        if name:  # only link to a page we can name (and thus slug) deterministically
            xref[term] = (cis, f"{cis}-{slugify(name)}", name)
    return xref


def _skip_text(el) -> bool:
    """True for elements whose text must not be linkified: existing anchors (no
    nested links) and section headings / the denomination (keep titles clean)."""
    tag = el.tag
    if not isinstance(tag, str):
        return True  # comments / processing instructions
    if tag.lower() == "a":
        return True
    cls = el.get("class") or ""
    return "AmmAnnexeTitre" in cls or "AmmDenomination" in cls


def _match_spans(text: str, xref, cur_cis, state):
    """Find non-overlapping term matches in ``text``: a list of
    ``(start, end, matched_text, slug)`` or None. Whole-word (matches run on the
    accent-folded text, whose runs of [A-Z0-9] are whole words), each term linked
    once per page, self-links dropped, budget in ``state`` respected."""
    folded = text.translate(_FOLD_TABLE)
    spans = []
    for m in re.finditer(r"[A-Z0-9]+", folded):
        if state["left"] <= 0:
            break
        word = m.group()
        if word in state["terms"]:
            continue  # link each term only once per page (first occurrence)
        hit = xref.get(word)
        if hit is None:
            continue
        cis, slug, disp = hit
        if cis == cur_cis:
            continue  # never link a page to itself
        s, e = m.start(), m.end()
        spans.append((s, e, text[s:e], slug))
        state["terms"].add(word)
        state["left"] -= 1
        if slug not in state["slugs"]:
            state["slugs"].add(slug)
            state["links"].append((slug, disp))
    return spans or None


def _linkify(inner, xref, cur_cis) -> list[tuple[str, str]]:
    """Wrap dictionary-term mentions in ``inner`` (an lxml element) with <a>
    links, in place, and return the ordered distinct ``(slug, display)`` targets
    linked (for the "Médicaments liés" section). No-op returning [] when the xref
    index is empty."""
    if not xref:
        return []
    state = {"terms": set(), "slugs": set(), "links": [], "left": _XREF_MAX_LINKS}
    # Snapshot text carriers BEFORE mutating (inserting <a> nodes changes the
    # tree): each element's own text, and each child's tail (text after it in the
    # parent). Insertion positions are recomputed at apply time, so processing
    # order is safe.
    carriers = []  # (parent, child_or_None, text); child None => parent.text
    for el in inner.iter():
        if not _skip_text(el) and el.text:
            carriers.append((el, None, el.text))
        for child in el:
            if child.tail:
                carriers.append((el, child, child.tail))
    for parent, child, text in carriers:
        if state["left"] <= 0:
            break
        spans = _match_spans(text, xref, cur_cis, state)
        if not spans:
            continue
        anchors = []
        for i, (s, e, mtext, slug) in enumerate(spans):
            a = lxml_html.Element("a")
            a.set("class", "drug-xref")
            a.set("href", f"/rcp/{slug}")
            a.text = mtext
            nxt = spans[i + 1][0] if i + 1 < len(spans) else len(text)
            a.tail = text[e:nxt]
            anchors.append(a)
        head = text[: spans[0][0]]
        if child is None:  # parent.text: links go at the front, before any children
            parent.text = head
            for j, a in enumerate(anchors):
                parent.insert(j, a)
        else:  # child.tail: links go right after that child
            child.tail = head
            idx = parent.index(child)
            for j, a in enumerate(anchors):
                parent.insert(idx + 1 + j, a)
    return state["links"]


def _xref_html(links: list[tuple[str, str]]) -> str:
    """The bottom-of-page "Médicaments liés" section listing the distinct drugs
    linked from this RCP's text. Empty string when nothing was linked."""
    if not links:
        return ""
    items = "".join(
        f'<li><a href="/rcp/{_esc(slug)}">{_esc(disp)}</a></li>' for slug, disp in links
    )
    return (
        '<details class="drug-xref-list">'
        "<summary>Médicaments liés cités dans ce texte</summary>"
        f"<ul>{items}</ul>"
        '<p class="drug-xref-note">Liens ajoutés automatiquement par justelesRCP '
        "d'après les noms de médicaments et de substances cités ci-dessus ; "
        "ils ne font pas partie du texte officiel de l'ANSM.</p>"
        "</details>"
    )


# ANSM cruft we strip so a single stylesheet can own the look.
_STRIP_XPATH = (
    "//img[contains(@src, 'BackToTop')]"  # the 2022 dump's "back to top" arrows
    " | //a[.//img[contains(@src, 'BackToTop')]]"
    # Fresh ANSM scrapes carry DSFR chrome the 2022 dump did not: "Redirection vers le
    # haut de page" back-to-top links and their tooltip helper spans. We ship no DSFR
    # CSS, so the tooltip text renders as visible garbage on the page AND pollutes the
    # semantic-search chunks; drop both (they carry no RCP content).
    " | //a[contains(@class, 'lien-retour-hautdepage')]"
    " | //*[contains(@class, 'fr-tooltip')]"
    " | //script | //style"
)


# The frozen 2022 baseline CSV stores Windows-1252 punctuation (the apostrophes
# '', quotes "", dashes, ellipsis) mis-decoded as Latin-1: e.g. the apostrophe
# byte 0x92 survives as the INVISIBLE C1 control U+0092 instead of U+2019, so
# "d'élimination" renders as "d élimination" (the apostrophe silently vanishes).
# Repair it by mapping the whole C1 range (U+0080..U+009F, which is never
# legitimate in this text: they are non-printing controls) back to the Windows-1252
# character each byte was actually meant to be; the handful of undefined cp1252
# slots (0x81/0x8D/0x8F/0x90/0x9D) are dropped. Fresh ANSM/EMA scrapes are already
# clean UTF-8, so this is a no-op on overlays. This is a pure render-time fix: it
# needs NO re-scrape, just a rebuild (build.py edits bust the incremental cache).
def _c1_demojibake_map() -> dict:
    table: dict = {}
    for byte in range(0x80, 0xA0):
        try:
            table[byte] = bytes([byte]).decode("cp1252")
        except UnicodeDecodeError:
            table[byte] = None  # undefined cp1252 slot: drop the stray control char
    return table


_C1_DEMOJIBAKE = _c1_demojibake_map()


def _demojibake(raw: str) -> str:
    """Repair Windows-1252-as-Latin-1 mojibake (see _C1_DEMOJIBAKE): turn the
    invisible C1 controls back into '' "" - ... etc. Cheap str.translate; a no-op on
    already-clean overlay HTML (no C1 controls). Applied in _parse_clean, the single
    point BOTH the rendered page and the semantic-search chunks are parsed from, so
    the reader and the embeddings see the same repaired text."""
    return raw.translate(_C1_DEMOJIBAKE)


def _parse_clean(raw: str):
    """Parse raw ANSM HTML and strip decoration (BackToTop arrows, script/style,
    inline font styling), returning the lxml document.

    Factored out of clean_rcp so section_chunks segments the IDENTICAL tree the
    rendered page is built from (same strip rules, so a chunk's text matches what
    the reader sees). Keeps the Amm* class hooks style.css restyles. Repairs the
    baseline CSV's Windows-1252 mojibake first (see _demojibake) so lost apostrophes
    come back on both the page and its search chunks.
    """
    doc = lxml_html.fromstring(_demojibake(raw))
    for node in doc.xpath(_STRIP_XPATH):
        node.getparent().remove(node)
    # An image the overlay did not inline (see scrape.inline_images) points at ANSM's
    # own paths, the long-dead prod-bdm.ansm.integra.fr host or a Word export's
    # "_fichiers" folder: none of those resolve here, so it would render as a broken
    # icon plus its alt text (DEPAMIDE's black triangle showed "BT_1000x858px").
    # drop_tree keeps the text that follows it, which is often the whole paragraph.
    for img in doc.xpath("//img[not(starts-with(@src, 'data:'))]"):
        img.drop_tree()
    # Drop inline font/size styling; keep the class hooks (AmmDenomination, ...).
    for node in doc.xpath("//*[@style]"):
        style = node.get("style")
        kept = [d for d in style.split(";") if d.strip() and "font" not in d.lower()]
        if kept:
            node.set("style", ";".join(kept))
        else:
            del node.attrib["style"]
    _split_block_paragraphs(doc)
    _demote_prose_headings(doc)
    _promote_numbered_titles(doc)
    _eu_open_smpc(doc)  # after the promotion, which may give the SmPC its headings
    _promote_subheads(doc)
    return doc


# Start tags that close an open <p> in the HTML5 parser (the spec's "close a p
# element" list), i.e. what a browser hoists out of a <p> that lxml leaves inside.
_P_CLOSERS = frozenset({
    "address", "article", "aside", "blockquote", "details", "dialog", "div", "dl",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hgroup", "hr", "main", "menu", "nav", "ol", "p", "pre",
    "section", "summary", "table", "ul", "li", "dd", "dt"})


def _has_block(el) -> bool:
    return any(isinstance(d.tag, str) and d.tag in _P_CLOSERS for d in el.iterdescendants())


def _split_block_paragraphs(doc) -> None:
    """Split every <p> that holds a block (a <div>, <table>, nested <p>...) into its
    inline runs, each its own <p>, with the blocks between them as siblings.

    lxml keeps ``<p><span><div><table>..</table></div></span>caption</p>`` as one
    paragraph, but the HTML5 parser of a browser closes the <p> at the <div>, drops
    the stray </span>, leaves "caption" as bare text outside any paragraph and turns
    the final </p> into a new empty <p>. A chunk located on that lxml paragraph then
    pointed at blocks that, in the browser, do not hold its text (TIBSOVO-like
    figure captions, APREPITANT 69320173 "Figure 2": the hit landed on the section
    heading), and every later block of the section was numbered off by one. Emitting
    valid HTML makes the page and the chunker see the same tree. Inline wrappers that
    hold a block (that <span>) are unwrapped first, so each block is a direct child.
    Whitespace-only runs are dropped; the first run keeps the paragraph's id."""
    for p in [p for p in doc.iter("p") if _has_block(p)]:
        if p.getparent() is None:
            continue
        while True:  # unwrap the inline wrappers until every block is a direct child
            wrap = next((c for c in p if isinstance(c.tag, str)
                         and c.tag not in _P_CLOSERS and _has_block(c)), None)
            if wrap is None:
                break
            wrap.drop_tag()
        attrib = {k: v for k, v in p.attrib.items() if k != "id"}
        out, run = [], None

        def text_into(text):
            nonlocal run
            if not text:
                return
            if run is None:
                run = p.makeelement("p", attrib)
                out.append(run)
            if len(run):
                run[-1].tail = (run[-1].tail or "") + text
            else:
                run.text = (run.text or "") + text

        text_into(p.text)
        for child in list(p):
            tail, child.tail = child.tail, None
            if isinstance(child.tag, str) and child.tag in _P_CLOSERS:
                out.append(child)
                run = None
            else:
                if run is None:
                    run = p.makeelement("p", attrib)
                    out.append(run)
                run.append(child)
            text_into(tail)
        # A run is a fresh <p> (no parent yet); a block is still a child of p.
        out = [n for n in out if n.getparent() is not None
               or len(n) or (n.text or "").strip()]
        if out and out[0].tag == "p" and p.get("id"):
            out[0].set("id", p.get("id"))
        parent, tail = p.getparent(), p.tail
        idx = parent.index(p)
        parent.remove(p)
        for i, node in enumerate(out):
            parent.insert(idx + i, node)
        if out:
            out[-1].tail = (out[-1].tail or "") + (tail or "")
        elif tail:
            prev = parent[idx - 1] if idx else None
            if prev is not None:
                prev.tail = (prev.tail or "") + tail
            else:
                parent.text = (parent.text or "") + tail


def _is_eu_doc(doc) -> bool:
    """True for a converted EMA overlay (ema_pdf wraps it in annex groups)."""
    return bool(doc.xpath("//details[contains(@class, 'ema-annexe')]"))


def _is_eu_raw(raw: str) -> bool:
    """_is_eu_doc on the raw text: a cheap string test, so raw_hash can tell the two
    lanes apart without parsing (it runs on every search query)."""
    return 'class="ema-annexe"' in raw


def _eu_open_smpc(doc) -> None:
    """Open the SmPC group of an EMA overlay that ema_pdf left all closed.

    ema_pdf marks the group whose title reads "RÉSUMÉ DES CARACTÉRISTIQUES" open, and
    only an open group lists its sections in the Sommaire (_eu_toc) and gets its
    subheadings promoted (_is_subhead). 311 of 2244 overlays spell that title without
    accents or with typos ("RESUME DES CARACTERISTIQUES", "RÉ SUMÉ DES CARACTÉ
    RISTIQUES", "CHARACTERISTIQUES"), so it stayed a body paragraph, nothing was open,
    and the Sommaire of e.g. MVASI 61409314 listed only "ANNEXE I..IV". The SmPC is
    always the first part of an EMA product information, so the first group holding
    a numbered top-level heading is it. Done at parse time so the overlays already
    converted are fixed without re-fetching their PDF."""
    groups = doc.xpath("//details[contains(@class, 'ema-annexe')]")
    if not groups or any(g.get("open") is not None for g in groups):
        return
    for g in groups:
        if g.xpath(".//*[contains(@class, 'AmmAnnexeTitre1')]"):
            g.set("open", "open")
            return


# Prose tagged as a heading. Some ANSM pages put whole body paragraphs in an
# AmmAnnexeTitre2/3/4 paragraph (IMATINIB BGR 66544554: "Un total de 26 patients
# pédiatriques..." is a 100-word Titre3). It then showed as a Sommaire entry, its text
# was in no chunk body, and every chunk under it carried it as heading-path prefix,
# which the chunk size cap does not bound: up to 900 chars of prefix on a 500-char
# body, so twice the tokens per batch and the embed container ran out of RAM. Real
# subheadings stay under ~20 words; a line longer than _HEADING_MAX_WORDS, or a
# finished sentence longer than _HEADING_SENTENCE_WORDS, is demoted to a body
# paragraph. AmmAnnexeTitre1 is left alone: it carries the sec-N anchors.
_HEADING_MAX_WORDS = 25
_HEADING_SENTENCE_WORDS = 12
_DEMOTABLE_TITRE_RE = re.compile(r"\bAmmAnnexeTitre[234]\b")


def _demote_prose_headings(doc) -> None:
    for p in doc.xpath("//*[contains(@class, 'AmmAnnexeTitre')]"):
        cls = p.get("class", "")
        if not _DEMOTABLE_TITRE_RE.search(cls):
            continue
        t = _norm_ws(p.text_content())
        words = len(t.split())
        if words > _HEADING_MAX_WORDS or (words > _HEADING_SENTENCE_WORDS
                                          and t.endswith(".")):
            p.set("class", _DEMOTABLE_TITRE_RE.sub("AmmCorpsTexte", cls))


# A few baseline RCPs (2 in the 2022 dump) never use AmmAnnexeTitre1: their section
# titles are plain bold paragraphs ("1. DENOMINATION DU MEDICAMENT" as AmmCorpsTexte)
# or one level too deep (AmmAnnexeTitre2). With no top-level heading the page got an
# empty Sommaire and no section anchors. Only on such a document, the QRD-numbered
# titles are re-tagged: "N. ALL CAPS" as level 1, "N.N. Title" as level 2. A fresh
# scrape always has AmmAnnexeTitre1 (extract_rcp requires it), so ANSM overlays, and
# the semantic-search chunks built from them, are untouched.
# EMA overlays are re-tagged in every annex group, even when ema_pdf found some
# headings: it only recognises a bold marker standing alone on its line, so a PDF
# that sets "1. DÉNOMINATION DU MÉDICAMENT" as one line (ELMIRON 60027685, YARGESA
# 68836272, DOCETAXEL KABI 60726678) kept its whole SmPC as plain paragraphs while
# the Annexe II "A./B./C." headings were found, and the Sommaire had no SmPC section.
_NUMBERED_TITLE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2}\.?)?\s+\S")
_NUMBERED_TITLE_MAX = 120


def _promote_numbered_titles(doc) -> None:
    if not _is_eu_doc(doc) and doc.xpath("//*[contains(@class, 'AmmAnnexeTitre1')]"):
        return
    for p in doc.iter("p"):
        if any(a.tag in ("td", "th", "li") for a in p.iterancestors()):
            continue
        t = _norm_ws(p.text_content())
        m = _NUMBERED_TITLE_RE.match(t)
        if not m or len(t) > _NUMBERED_TITLE_MAX:
            continue
        if not m[2] and not any(c.islower() for c in t):
            p.set("class", "AmmAnnexeTitre1")
        elif m[2] and not t.endswith("."):
            p.set("class", "AmmAnnexeTitre2")


# Unstyled subheadings. Many RCPs (most EMA SmPCs, some ANSM pages) set their
# deepest subheadings as a plain paragraph on its own line rather than a heading
# class: "Absorption", "Élimination", "Population pédiatrique", each followed by the
# prose about it. ema_pdf has no font signal for them (they are regular weight), so
# without this they read as an orphan one-word paragraph, never reach the Sommaire,
# and section_chunks even DROPS the 1-2 word ones as filler. _promote_subheads tags
# such a line as a heading one level below the heading it sits under (normally
# AmmAnnexeTitre3 under a numbered "5.2"), so the ToC and the chunk heading-path
# prefix pick it up through the existing Amm* machinery. It runs in _parse_clean,
# the single point both the page and the chunks are parsed from, so they agree.
# A line qualifies when it: is a plain body paragraph (not a list item, not in a
# table cell, not inside a collapsed /eu/ annex group whose mock-up labelling and
# address lists are full of short lines); has at most _SUBHEAD_MAX_WORDS words;
# starts with a capital, has some lowercase (all-caps lines are broken annex-title
# fragments) and no closing punctuation; is not a bullet, a caption, a phone/email
# line or a table leftover (2+ numbers); does not end on a dangling function word;
# does not follow a "...:" list intro or another short line (a run of short lines is
# an unbulleted list), nor sit next to a figure; and is followed by
# a real paragraph (or table) rather than another short line. Tuned by hand on a
# sample of ~150 overlays, both lanes.
_SUBHEAD_MAX_WORDS = 8
_SUBHEAD_CLASSES = ("", "AmmCorpsTexte", "AmmCorpsTexteGras")
_SUBHEAD_BULLETS = ("•", "·", "-", "–", "o ", "\uf0b7", "*")
_SUBHEAD_DANGLING = {"de", "du", "des", "la", "le", "les", "et", "ou", "à", "a",
                     "en", "d’", "l’", "d'", "l'", "par", "pour", "avec", "sur"}
_SUBHEAD_SKIP_RE = re.compile(r"^(Tableau|Figure)\b|@|\d{4}|\bT(?:e|é|l)l?f?\b")


def _subhead_follower_ok(nxt) -> bool:
    """The element after a candidate must be body content (a table, or a paragraph
    that is clearly prose or a bullet), not a heading or another short line."""
    if nxt is None or nxt.tag in ("h1", "h2", "h3", "h4"):
        return False
    if _titre_level(nxt.get("class") or ""):
        return False
    if nxt.tag != "p":
        return nxt.tag in ("table", "ul", "ol", "div")
    n = _norm_ws(nxt.text_content())
    return (n.endswith((".", ":")) or len(n.split()) > _SUBHEAD_MAX_WORDS
            or n.startswith(_SUBHEAD_BULLETS))


def _is_subhead(p) -> bool:
    """True when paragraph ``p`` is an unstyled subheading (see _promote_subheads)."""
    if (p.get("class") or "") not in _SUBHEAD_CLASSES:
        return False
    parent = p.getparent()
    if parent is None or parent.tag in ("td", "th", "li"):
        return False
    if any(a.tag == "details" and a.get("open") is None for a in p.iterancestors()):
        return False
    t = _norm_ws(p.text_content())
    words = t.split()
    if len(t) < 3 or len(words) > _SUBHEAD_MAX_WORDS:
        return False
    if not (t[0].isalpha() and t[0].isupper()) or not any(c.islower() for c in t):
        return False
    if t[-1] in ".:;,!?" or t.startswith(_SUBHEAD_BULLETS):
        return False
    if _SUBHEAD_SKIP_RE.search(t) or sum(w.isdigit() for w in words) >= 2:
        return False
    if words[-1].lower() in _SUBHEAD_DANGLING:
        return False
    prev = p.getprevious()
    if prev is not None and prev.tag == "p" and not _titre_level(prev.get("class") or ""):
        pt = _norm_ws(prev.text_content())
        if pt.endswith(":"):
            return False  # a list intro: this is its first item
        if pt and len(pt.split()) <= _SUBHEAD_MAX_WORDS and pt[-1] not in ".;!?":
            return False  # a run of short lines is an unbulleted list, not headings
    for sib in (prev, p.getnext()):
        if sib is not None and (sib.tag in ("figure", "img")
                                or sib.find(".//img") is not None):
            return False
    return _subhead_follower_ok(p.getnext())


def _promote_subheads(doc) -> None:
    """Tag each unstyled subheading paragraph (see _is_subhead) as an Amm heading one
    level below the heading it follows (min 3, max 4), in place. Decisions are made on
    the untouched tree first, so a promotion never changes the next line's verdict."""
    level = 0
    plan = []
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        lvl = _titre_level(el.get("class") or "")
        if lvl:
            level = lvl
        elif el.tag == "p" and level and _is_subhead(el):
            plan.append((el, min(max(level + 1, 3), 4)))
    for el, lvl in plan:
        el.set("class", f"AmmAnnexeTitre{lvl}")


def _inner_of(doc):
    """The RCP body element: the ANSM ``<div id="textDocument">`` envelope, or the
    whole document if it is somehow absent. Shared by clean_rcp / section_chunks."""
    body = doc.xpath("//div[@id='textDocument']")
    return body[0] if body else doc


def _denomination(doc) -> str:
    """Drug name = section-1 denomination. Class hooks vary (AmmDenomination,
    AmmCorpsTexteGras, ...), so anchor on the 'RcpDenomination' name and take the
    first non-empty paragraph after the '1. DENOMINATION' title."""
    hit = doc.xpath("//*[contains(@class, 'AmmDenomination')]")
    if hit and hit[0].text_content().strip():
        return hit[0].text_content().strip()
    anchor = doc.xpath("//a[@name='RcpDenomination']")
    if anchor:
        title = anchor[0].getparent()
        for sib in title.itersiblings():
            if "AmmAnnexeTitre1" in (sib.get("class") or ""):
                break  # reached section 2 without finding a name
            text = sib.text_content().strip()
            if text:
                return text
    return ""


# Depth of the sidebar table of contents. 1 = top-level sections only (the
# original behaviour: '1. DENOMINATION DU MEDICAMENT', '4. DONNEES CLINIQUES'...);
# 2 also nests the numbered subsections ('4.1 Indications', '4.2 Posologie', '4.3
# Contre-indications'...) beneath them; 3 additionally lists the UNNUMBERED
# subheadings ('Absorption', 'Élimination', 'Population pédiatrique'...), both the
# ANSM AmmAnnexeTitre3 ones and the plain lines _promote_subheads tags. That is a
# dozen or two per page, but the nested level sits under its numbered parent in a
# collapsed <details>, so it helps a reader jump to "5.2 > Élimination". Purely
# cosmetic: bumping it re-renders every page on the next build but needs NO
# re-scrape (all four heading levels are already in the stored ANSM HTML).
_TOC_DEPTH = 3

# One (possibly nested) ToC entry: (anchor id, heading text, child entries).
TocEntry = tuple[str, str, list]


def _build_toc(inner, depth: int = _TOC_DEPTH, keep_ids: bool = False,
               sub_prefix: str = "") -> list[TocEntry]:
    """Give each heading (AmmAnnexeTitre1..``depth``) a stable id and return the
    nested [(id, title, children)] tree for the on-page table of contents.

    Mutates the tree in place so the ids land in the rendered HTML and the sidebar
    links resolve to them. Top-level (AmmAnnexeTitre1) headings keep the 0-based
    ``sec-N`` ids that section_chunks / the semantic-search .vec.json anchors also
    use, so those NEVER shift when ``depth`` changes; deeper headings get a
    separate ``sub-N`` namespace. ``depth=1`` reproduces the original flat,
    top-level-only tree (used by section_chunks, which ignores sub-headings).
    Empty-title headings are skipped (assigned no id, consume no number).

    ``keep_ids`` keeps an id a heading already carries instead of renumbering it:
    a converted /eu/ overlay's headings come with QRD-numbered ``sec-N`` ids from
    ema_pdf that its chunks anchor to. ``sub_prefix`` namespaces the generated
    ``sub-N`` ids, so _eu_toc can build one tree per annex group without the
    groups' ids colliding.
    """
    sel = " or ".join(
        f"contains(@class, 'AmmAnnexeTitre{lvl}')" for lvl in range(1, depth + 1)
    )
    roots: list[TocEntry] = []
    stack: list[tuple[int, list]] = []  # (level, children list) of the open ancestors
    n_top = n_sub = 0
    for el in inner.xpath(f".//*[{sel}]"):
        cls = el.get("class") or ""
        level = next(
            (lvl for lvl in range(1, depth + 1) if f"AmmAnnexeTitre{lvl}" in cls), None
        )
        if level is None:
            continue
        title = " ".join(el.text_content().split())
        if not title:
            continue
        if keep_ids and el.get("id"):
            sec_id = el.get("id")
        elif level == 1:
            sec_id = f"sec-{n_top}"
            n_top += 1
        else:
            sec_id = f"{sub_prefix}sub-{n_sub}"
            n_sub += 1
        el.set("id", sec_id)
        entry: TocEntry = (sec_id, title, [])
        while stack and stack[-1][0] >= level:  # unwind to this heading's parent
            stack.pop()
        (stack[-1][1] if stack else roots).append(entry)
        stack.append((level, entry[2]))
    return roots


def clean_rcp(
    raw: str, cis: str = "", xref: dict[str, tuple[str, str, str]] | None = None
) -> tuple[str, str, list[TocEntry], list[tuple[str, str]]]:
    """Return (denomination, cleaned_inner_html, toc, xref_links) for one RCP.

    Keeps the semantic structure (section anchors, headings, paragraphs) but
    removes ANSM decoration and inline font styling so style.css can reskin it.
    The toc is the nested section tree for the sidebar navigation; when an
    ``xref`` index is given, mentions of other drugs/substances in the body are
    wrapped in <a> links (skipping ``cis``'s own page) and the distinct targets
    are returned as ``xref_links`` for the "Médicaments liés" section.
    """
    doc = _parse_clean(raw)
    denom = _denomination(doc)
    inner = _inner_of(doc)
    toc = _build_toc(inner)
    # Inject cross-drug backlinks after the toc is built (so section ids/titles
    # are captured from the untouched headings) but before serialisation.
    xref_links = _linkify(inner, xref or {}, cis)
    cleaned = "".join(
        lxml_html.tostring(c, encoding="unicode") for c in inner.iterchildren()
    )
    return denom, cleaned, toc, xref_links


# --- per-section text chunks for semantic search ----------------------------
# One RCP is embedded per top-level section (the sec-N anchors the ToC uses), with
# long sections split into ~_SEC_CHUNK_CHARS word-windows so a query matches a
# specific passage, not a whole 2000-word section. section_chunks is the single
# source of truth for chunk<->sec-N alignment, shared with embed-rcp.py (build-time
# embeddings) so the vectors segment exactly what render_record bakes into the page.
_SEC_CHUNK_CHARS = 500
_SEC_SNIPPET_CHARS = 160
_SEC_MIN_CHARS = 24
# A chunk shorter than this is merged into an adjacent one rather than emitted alone, so
# a stray enumeration item or a short sentence tail never becomes its own thin, diluted
# vector: a reader prefers one longer paragraph with context over many scraps (see
# _merge_small). Merging is bounded by _SEC_MERGE_CEIL_CHARS so a run of small pieces
# can't grow one chunk without limit; the encoder's context easily covers it.
_SEC_MERGE_MIN_CHARS = 160
_SEC_MERGE_CEIL_CHARS = _SEC_CHUNK_CHARS * 2
# Pure failsafe against a pathological drug blowing the index, NOT a normal limit: at
# ~_SEC_CHUNK_CHARS per chunk this is ~5 Mo of section text on ONE page, far past any
# real RCP. It exists only so a broken/gigantic overlay can't emit unbounded chunks.
# The real bug it replaced: the old 160 cap silently DROPPED the tail of long drugs
# (e.g. quetiapine LP: section 4 alone spent 126 chunks, so pharmacokinetics/§5.2 and
# everything after was never embedded and unfindable). Sections are now split on whole
# sentences (see _sentence_chunks) rather than blind word-windows.
_SEC_MAX_CHUNKS = 10000
# Bump when section_chunks changes WHAT text it emits (segmentation, header handling,
# cruft stripping). Such a change does not touch the raw overlay, so it would slip past
# the .vec.json content-hash gate; folding it into raw_hash (below) busts every sidecar
# so a re-bake / re-crawl re-embeds with the new segmentation. History: "1" = original
# title-prefixed chunks; "2" = headers no longer embedded + DSFR back-to-top/tooltip
# chrome stripped + filler paragraphs ("Sans objet", <= 2 words / <= 5 chars) dropped;
# "3" = also drop the "[à compléter ultérieurement par le titulaire]" QRD placeholder;
# "4" = sentence-grouped chunks (whole sentences up to _SEC_CHUNK_CHARS, word/letter
# fallbacks) instead of blind word-windows, and the per-page cap raised to a failsafe;
# "5" = drop chunk_text repeated verbatim within a page (EMA per-presentation notices);
# "6" = REVERSES "2": the section-heading PATH (top heading > subheadings) is now
# prefixed onto each embedded chunk_text so a passage always carries its section topic
# in the vector (the snippet stays body-only, so display/locate() are unchanged), and
# tiny chunks are merged into neighbours (_merge_small) instead of stranded;
# "7" = unstyled subheading lines ("Absorption", "Élimination") are promoted to
# headings (_promote_subheads), so they join the heading-path prefix instead of being
# dropped as filler (1-2 words) or blended into the body; "8" = body paragraphs the
# source tagged AmmAnnexeTitre2-4 are demoted back to body text
# (_demote_prose_headings), so they are chunked and no longer bloat the prefix.
_CHUNK_FORMAT_VERSION = "8"
# Older formats whose vectors stay SERVED until re-embedded: same overlay text, older
# chunking, still a working search. A version bump re-embeds a whole catalog, weeks of
# CPU on the VPS, so the embed service keeps answering from these vectors and upgrades
# them in the background, after the pages that have no usable vectors at all (see
# vec_is_legacy and the format upgrade in embed-service.py). Add the outgoing version
# here on every bump, unless the old chunks are wrong enough to be worth the wait.
_CHUNK_FORMAT_LEGACY = ("7",)


def quantize_int8(values) -> list[int]:
    """Symmetric int8 quantisation of an L2-normalised embedding (components in
    [-1, 1]): ``q = round(v * 127)`` clamped to [-127, 127]. The canonical formula,
    used by embed-rcp.py (build-time) and mirrored by src/rcp-semsearch.js
    (runtime ``q / 127``); ~1/127 max error, negligible for cosine ranking."""
    out = []
    for v in values:
        q = round(v * 127)
        out.append(127 if q > 127 else -127 if q < -127 else int(q))
    return out


def dequantize_int8(q) -> list[float]:
    """Inverse of quantize_int8 (the reference src/rcp-semsearch.js mirrors).

    Only the tests call it: at runtime the dequantisation happens in the browser."""
    return [x / 127 for x in q]


# The two served passage quantisations, i.e. the two things a .vec.json's "q" can hold.
# "int8" is the historical one (one byte per dimension, quantize_int8). "binary" is one
# BIT per dimension (its sign), which buys 8x the WIDTH for the same bytes.
#
# Measured, not assumed (../justelesrecos, scripts/evaluate.py --within-document, which
# masks everything outside the gold document and so reproduces exactly what this project
# does: search inside ONE drug's RCP). page@1 over 117 queries, standard error +-0.045:
#
#     1024 binary (128 B/vec)  0.675      256 int8 (256 B/vec)  0.641
#     1024 int8   (1024 B/vec) 0.675      256 binary (32 B/vec) 0.556
#
# So 1024-binary matches 256-int8 on ranking (the gap is well inside one SE) at HALF the
# bytes. The reason binary is safe here and not everywhere: it only collapses when the
# runner-up is close, which happens when the corpus is large. The same measurement run
# cross-corpus over 27k chunks gives 256-binary 0.282 against 0.419 for 1024-binary.
# Inside one RCP there are a few hundred sections and the right one is not close-run.
VEC_QUANTS = ("int8", "binary")
# The served default (EMBED_VEC_QUANT): the one place embed-service.py, embed-rcp.py
# and the vec helpers below take it from.
DEFAULT_VEC_QUANT = "binary"


def quantize_binary(values) -> bytes:
    """Pack an L2-normalised embedding to ONE BIT per dimension: its sign.

    A bit is set when the component is > 0, MSB-first within each byte. MSB-first is
    numpy's ``np.packbits`` default, so a vector packed here and one packed by a numpy
    bake are byte-identical; src/rcp-semsearch.js unpacks in the same order.

    The reader never recovers magnitudes, only signs, and scores ASYMMETRICALLY: the
    query keeps its int8 precision and is dotted against the unpacked +-1/sqrt(dim)
    passage, which is a unit vector, so the result is still a genuine cosine (a smaller
    one than the float cosine: dropping magnitudes shrinks it by roughly sqrt(2/pi)).

    Parameters
    ----------
    values : iterable of float
        Vector components, L2-normalised. The length MUST be a multiple of 8.

    Returns
    -------
    bytes
        ``len(values) // 8`` bytes.

    Raises
    ------
    ValueError
        If the width is not a multiple of 8. A partial trailing byte would have to be
        padded, and a padding bit is indistinguishable from a real negative component
        on the reader's side, so it would silently skew every cosine rather than fail.
    """
    vals = list(values)
    if len(vals) % 8:
        raise ValueError(
            f"binary quantisation needs a width divisible by 8, got {len(vals)}")
    out = bytearray(len(vals) // 8)
    for i, v in enumerate(vals):
        if v > 0:
            out[i >> 3] |= 0x80 >> (i & 7)
    return bytes(out)


def raw_hash(raw: str, fmt: str = _CHUNK_FORMAT_VERSION) -> str:
    """Short content hash of an overlay's raw HTML, baked into its .vec.json as the
    self-describing staleness key (a re-crawl that produced identical bytes hashes the
    same -> no re-embed). SHARED by embed-service.py + embed-rcp.py so their staleness
    decisions never diverge; matches the 16-hex form embed-rcp.py used.

    _CHUNK_FORMAT_VERSION is mixed in so a change to how section_chunks segments a page
    (which leaves the raw overlay untouched) still changes the hash and busts every
    .vec.json, forcing a re-embed on the next re-bake / re-crawl.

    _CHUNK_EU_SUFFIX is the same bump for the /eu/ lane only, for a change that only
    re-chunks EMA overlays: it re-embeds their ~2.2k pages instead of the whole
    ~13k-page catalog a _CHUNK_FORMAT_VERSION bump costs. On the next such change,
    bump the suffix and add the outgoing one to _CHUNK_EU_LEGACY."""
    return _hash_keyed(fmt + (_CHUNK_EU_SUFFIX if _is_eu_raw(raw) else ""), raw)


# See raw_hash. "+eu1" (2026-11-05) = _eu_open_smpc + the per-annex-group
# _promote_numbered_titles: ~475 /eu/ pages whose Sommaire listed no SmPC section.
_CHUNK_EU_SUFFIX = "+eu1"
# Older /eu/ suffixes whose vectors vec_is_legacy keeps serving ("" = none yet).
_CHUNK_EU_LEGACY = ("",)


def _hash_keyed(fmt: str, raw: str) -> str:
    keyed = f"{fmt}\x00{raw}"
    return hashlib.sha256(keyed.encode("utf-8")).hexdigest()[:16]


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _char_windows(text: str, limit: int) -> list[str]:
    """Split text into word-aligned windows no longer than ~limit chars.

    A single word longer than ``limit`` becomes one oversized window (words are not
    cut here); _letter_windows is the last-resort splitter for that case."""
    windows: list[str] = []
    cur = ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > limit:
            windows.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        windows.append(cur)
    return windows


def _letter_windows(word: str, limit: int) -> list[str]:
    """Last-resort split of a single token longer than ``limit``, cut between letters.
    Only reached for a pathological unbroken run (no whitespace) longer than a chunk;
    real RCP prose never hits this, but it guarantees every chunk is <= ~limit chars."""
    return [word[i : i + limit] for i in range(0, len(word), limit)] or [word]


def _hard_windows(text: str, limit: int) -> list[str]:
    """Split ``text`` into word windows (_char_windows), cutting any single word still
    longer than ``limit`` between letters (_letter_windows), so every piece is <=
    ``limit`` chars. The fallback for an oversized sentence and for a table row."""
    out: list[str] = []
    for piece in _char_windows(text, limit):
        out.extend(_letter_windows(piece, limit) if len(piece) > limit else [piece])
    return out


# Sentence boundary: whitespace right after sentence-ending punctuation. On text already
# collapsed by _norm_ws (single spaces), this splits "... prolongée. Un effet ..." after
# the period. Abbreviations ("env. 20") over-split, but that is harmless: the pieces are
# regrouped up to _SEC_CHUNK_CHARS anyway, so an over-split only shifts a chunk boundary.
_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+")


def _sentence_chunks(text: str, limit: int) -> list[str]:
    """Group whole sentences into chunks no longer than ~``limit`` chars.

    A chunk ends on a sentence boundary instead of mid-sentence (blind word-windows
    could cut "... 50 % de la | Cmax ..." across two vectors, hurting retrieval).
    Fallbacks for pathological input, in order: a single sentence longer than ``limit``
    is word-windowed (_char_windows); a single word still longer than ``limit`` is cut
    between letters (_letter_windows). So every emitted chunk is <= ~``limit`` chars."""
    text = _norm_ws(text)
    if not text:
        return []
    chunks: list[str] = []
    cur = ""
    for sent in _SENT_SPLIT.split(text):
        sent = sent.strip()
        if not sent:
            continue
        if len(sent) > limit:
            if cur:  # flush what we have, then split the oversized sentence itself
                chunks.append(cur)
                cur = ""
            chunks.extend(_hard_windows(sent, limit))
            continue
        if cur and len(cur) + 1 + len(sent) > limit:
            chunks.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def _merge_small(chunks: list[str], min_chars: int, ceiling: int) -> list[str]:
    """Fold any chunk shorter than ``min_chars`` into an adjacent one so no tiny
    fragment (a stray enumeration item, a short sentence tail) is emitted as its own
    thin vector: a reader prefers a longer paragraph with context over many diluted
    scraps. Greedy, left to right, bounded by ``ceiling`` so a run of small pieces can't
    grow one chunk without limit. A single small chunk (the whole section is short) is
    kept as-is (the caller's _SEC_MIN_CHARS floor still drops a genuinely empty one)."""
    if len(chunks) <= 1:
        return chunks
    out: list[str] = []
    for ch in chunks:
        if (out and (len(out[-1]) < min_chars or len(ch) < min_chars)
                and len(out[-1]) + 1 + len(ch) <= ceiling):
            out[-1] = f"{out[-1]} {ch}"
        else:
            out.append(ch)
    return out


# The section-heading nesting level from an ANSM/EMA class attribute:
# "AmmAnnexeTitre1" -> 1 (top-level section, the sec-N anchor), "AmmAnnexeTitre2" -> 2
# (numbered subsection like "4.2 Posologie"), deeper levels 3/4 likewise. 0 for a
# non-heading. Used by section_chunks to build each chunk's heading-path context prefix.
_TITRE_LEVEL_RE = re.compile(r"AmmAnnexeTitre(\d)")


def _titre_level(cls: str) -> int:
    m = _TITRE_LEVEL_RE.search(cls or "")
    return int(m.group(1)) if m else 0


def _heading_context(top_title: str, sub_path: dict[int, str]) -> str:
    """The heading-path string prefixed onto a chunk: the top-level section title then
    each active subheading, deepest last (e.g. "4. Données cliniques > 4.2 Posologie").
    ``sub_path`` maps nesting level -> current subheading title."""
    parts = [top_title] + [sub_path[lvl] for lvl in sorted(sub_path)]
    return " > ".join(p for p in parts if p)


def _is_filler_paragraph(text: str) -> bool:
    """True for a narrative paragraph too short/generic, or a QRD template placeholder,
    to carry searchable meaning: RCP boilerplate like "Sans objet." (not applicable), an
    unfilled editorial placeholder like "[à compléter ultérieurement par le titulaire]"
    (many accent/bracket/case variants), a stray "Oui", a one-cell leftover. Dropped
    BEFORE a section's body is assembled so it never dilutes a chunk's vector. Rules
    (on the accent-folded lower-cased text): empty, exactly "Sans objet", contains the
    "à compléter ultérieurement" placeholder, <= 5 chars, or <= 2 words. Table rows are
    exempt (they carry column context and take their own path)."""
    t = _norm_ws(text)
    if not t:
        return True
    folded = bdpm.fold_ascii(t).lower()
    if folded.strip(" .;:") == "sans objet":
        return True
    if "completer ulterieurement" in folded:
        return True
    return len(t) <= 5 or len(t.split()) <= 2


_TABLE_MAX_ROWS = 60  # cap a runaway table so one drug can't blow the chunk budget


def _linearize_table(tbl) -> list[tuple[str, object]]:
    """Turn a data table into one self-contained line per body row, each cell
    prefixed with its column header ("Population: Adulte; Dose: 500 mg"), so a row
    stays meaningful (and retrievable) instead of being flattened into the section
    blob and split mid-row by _char_windows. Naive text_content() on a posology
    table loses the row/column association entirely.

    Returns ``[(line, tr), ...]``, each line with the ``<tr>`` it came from (the
    chunk's on-page location, see _BlockIndex), or [] when the element is NOT a
    header-led data table (fewer than 2 rows, single column, or empty/layout header),
    so the caller falls back to flat text. Pure lxml; the first <tr> is taken as the
    header row (thead or not)."""
    rows = tbl.xpath(".//tr")
    if len(rows) < 2:
        return []

    def _cells(tr):
        return [_norm_ws(c.text_content()) for c in tr.xpath("./th | ./td")]

    header = _cells(rows[0])
    if len(header) < 2 or not any(header):
        return []  # not a header-led data table -> caller keeps it flat
    lines: list[tuple[str, object]] = []
    for tr in rows[1:]:
        vals = _cells(tr)
        if not any(vals):
            continue
        pairs = []
        for i, v in enumerate(vals):
            if not v:
                continue
            head = header[i] if i < len(header) else ""
            pairs.append(f"{head}: {v}" if head else v)
        if pairs:
            lines.append(("; ".join(pairs), tr))
        if len(lines) >= _TABLE_MAX_ROWS:
            break
    return lines


def _ensure_sec_ids(inner) -> bool:
    """Give the top-level headings their sec-N ids unless they already carry some;
    False when there is no top-level heading at all. Shared by section_chunks and
    _eu_prepare so the chunks' anchors and the rendered page always agree.

    ANSM raw carries no ids: assign sec-N exactly as clean_rcp/_build_toc does for the
    rendered page. A converted /eu/ overlay ALREADY carries sec-N ids from ema_pdf
    (which render_eu_page keeps verbatim, and its ids are QRD-numbered, not a 0-based
    run), so re-running _build_toc would renumber them and desync the chunk anchors
    from the page. Only assign when they're absent. depth=1 so we touch ONLY the
    top-level sec-N ids the chunks anchor to (sub-headings are never embedded),
    keeping this independent of the sidebar ToC's _TOC_DEPTH.

    An /eu/ overlay can also mix both: ema_pdf's ids plus headings _parse_clean
    promoted (_promote_numbered_titles). Those get fresh ids numbered after the
    highest one in use, so ema_pdf's stay put and none collides."""
    headings = inner.xpath(".//*[contains(@class, 'AmmAnnexeTitre1')]")
    if not headings:
        return False
    if any(h.get("id") for h in headings):
        used = [int(m[1]) for h in headings if (m := re.fullmatch(r"sec-(\d+)", h.get("id") or ""))]
        n = max(used, default=0)
        for h in headings:
            if not h.get("id") and h.text_content().strip():
                n += 1
                h.set("id", f"sec-{n}")
    else:
        _build_toc(inner, depth=1)  # assigns id="sec-N"; empty-title headings get none
    return True


def section_chunks(raw: str, cis: str = "", *, located: bool = False) -> list[tuple]:
    """Segment one RCP into per-section embedding chunks aligned with ``sec-N``.

    Returns ``[(sec_id, snippet, chunk_text), ...]`` where ``sec_id`` is the SAME
    id render_record puts on the section heading (so a search hit scrolls to a real
    ``#sec-N``), ``snippet`` is a short display excerpt (the body alone), and
    ``chunk_text`` is what gets embedded: the section-heading PATH (top heading, then
    the numbered subheadings the passage sits under, e.g. "4. Données cliniques > 4.2
    Posologie") followed by the body text, so every vector carries its section's topic
    even when the sentence itself never names it (a passage under "4.6 Grossesse"
    embeds with that heading). The heading path is ONLY in ``chunk_text`` (embedded),
    never in ``snippet`` (displayed / used by the client's locate() to find the DOM
    paragraph), so the reader still sees the passage, not the path. The model prefix
    (e.g. jina's "Document: ") is added by the caller. A section with no body (heading
    only) still yields no chunk (a bare path is not searchable content). Pure
    stdlib+lxml, no ML dependency; imported by embed-rcp.py. Each section's body is
    gathered from the heading's following siblings up to the next top-level heading,
    segmented per subheading, and split into ~_SEC_CHUNK_CHARS windows.

    ``located=True`` appends a 4th element, the chunk's location on the rendered page:
    ``(first, last, is_row)`` block numbers within its section (see _BlockIndex), or
    None when no block holds its text. The .vec.json stores it so the reader's browser
    highlights those blocks instead of searching for the text.
    """
    try:
        doc = _parse_clean(raw)
    except Exception:  # a handful of dumps have markup lxml refuses
        return []
    inner = _inner_of(doc)
    if not _ensure_sec_ids(inner):
        return []
    chunks: list[tuple[str, str, str, tuple[int, int, bool] | None]] = []
    seen: set[str] = set()  # body text already emitted on THIS page (dedup, see _add)

    def _add(sec_id: str, context: str, body: str, loc) -> bool:
        """Append one (sec_id, snippet, chunk_text, loc); return False once the per-page
        cap is hit (caller stops). ``chunk_text`` is the heading-path ``context``
        prefixed onto the ``body`` (what gets embedded); ``snippet`` is the body ALONE
        (what the client displays), so the path never breaks passage resolution. A body
        shorter than _SEC_MIN_CHARS is dropped rather than kept as a near-empty chunk (a
        bare heading path is not content).

        Dedup is on the BODY text (not the path+body): an EMA notice that repeats a
        section verbatim per presentation (or ANSM boilerplate) embeds the identical
        prose ONCE, not once per copy, avoiding wasted encodes and duplicate results.
        The first occurrence's heading context and sec-N anchor are kept (identical prose
        under a different section is rare and, when it happens, its first home is fine)."""
        body = _norm_ws(body)
        if len(body) < _SEC_MIN_CHARS:
            return True
        if body in seen:
            return True
        seen.add(body)
        chunk_text = f"{context}\n{body}" if context else body
        snippet = body[:_SEC_SNIPPET_CHARS]
        chunks.append((sec_id, snippet, chunk_text, loc))
        return len(chunks) < _SEC_MAX_CHUNKS

    def _flush(sec_id: str, context: str, narrative: list[list[tuple[str, int | None]]],
               table_rows: list[tuple[str, tuple[int, int] | None]],
               blocks: _BlockIndex) -> bool:
        """Emit chunks for one heading-path segment (the body accumulated under a given
        top-heading > subheading context); return False once the cap is hit. Prose is
        grouped on whole sentences then small chunks merged (so a section left empty by
        filler dropping simply yields nothing); table rows are kept intact, each a
        self-contained linearised row, only a pathological giant row being windowed.

        ``narrative`` holds each piece as owned text segments (_BlockIndex.owned), so
        the body is built with the block every character came from, and each chunk's
        location is the range of blocks its characters span."""
        kept: list[tuple[str, int | None]] = []
        for piece in narrative:
            if _is_filler_paragraph("".join(t for t, _ in piece)):
                continue
            if kept:
                kept.append((" ", None))
            kept.extend(piece)
        body_all, owners = _norm_owned(kept)
        merged = _merge_small(
            _sentence_chunks(body_all, _SEC_CHUNK_CHARS),
            _SEC_MERGE_MIN_CHARS, _SEC_MERGE_CEIL_CHARS,
        )
        cursor = 0
        for body in merged:
            at = body_all.find(body, cursor)
            loc = None
            if at != -1:
                cursor = at + len(body)
                span = [o for o in owners[at:cursor] if o is not None]
                if span:
                    loc = (min(span), max(span), False)
            if not _add(sec_id, context, body, loc):
                return False
        for row, span in table_rows:
            loc = (span[0], span[1], True) if span else None
            for part in _hard_windows(row, _SEC_CHUNK_CHARS) or [row]:
                if not _add(sec_id, context, part, loc):
                    return False
        return True

    for h_el in inner.xpath(".//*[contains(@class, 'AmmAnnexeTitre1')]"):
        sec_id = h_el.get("id")
        if not sec_id:  # empty-title heading skipped by _build_toc
            continue
        blocks = _BlockIndex(h_el)
        top_title = _norm_ws(h_el.text_content())
        sub_path: dict[int, str] = {}  # nesting level -> current subheading title
        narrative: list[list[tuple[str, int | None]]] = []
        table_rows: list[tuple[str, tuple[int, int] | None]] = []  # linearised rows

        def _rows(tbl) -> bool:
            rows = _linearize_table(tbl)
            table_rows.extend((line, blocks.span(tr)) for line, tr in rows)
            return bool(rows)

        capped = False
        for sib in h_el.itersiblings():
            level = _titre_level(sib.get("class") or "")
            if level == 1:
                break  # next top-level section
            if level >= 2:
                # A subheading: flush the body gathered under the CURRENT context, then
                # switch context to this heading (its text becomes the prefix, not body).
                if not _flush(sec_id, _heading_context(top_title, sub_path),
                              narrative, table_rows, blocks):
                    capped = True
                    break
                narrative, table_rows = [], []
                for deeper in [lvl for lvl in sub_path if lvl >= level]:
                    del sub_path[deeper]
                sub_path[level] = _norm_ws(sib.text_content())
                continue
            if sib.tag == "table":
                if not _rows(sib):
                    narrative.append(blocks.owned(sib))
                continue
            nested = list(sib.iter("table"))
            if not nested:
                narrative.append(blocks.owned(sib))
                continue
            # A block wrapping table(s): linearise data tables row-by-row, keep any
            # non-data table flat, and take the block's narrative WITHOUT the tables so
            # table text is never counted twice.
            for tbl in nested:
                if not _rows(tbl):
                    narrative.append(blocks.owned(tbl))
            narrative.append(blocks.owned(sib, skip_tables=True))
        if capped:
            break
        if not _flush(sec_id, _heading_context(top_title, sub_path),
                      narrative, table_rows, blocks):
            break
    return chunks if located else [c[:3] for c in chunks]


# Version of the block numbering a chunk's location ("b" in the .vec.json) refers to:
# _BlockIndex here and sectionBlocks()/collectLeaves() in src/rcp-semsearch.js MUST
# number a section's blocks identically. Bump it with any change to either, so the
# embed service rewrites every sidecar's locations (no re-encode, see
# vec_add_locations).
VEC_LOC_VERSION = 2
_LOC_LEAF = frozenset({"p", "li", "td", "th", "dd", "dt", "caption"})


class _BlockIndex:
    """The DOM blocks of one section, numbered exactly as the browser numbers them.

    A search hit is shown by highlighting blocks of the rendered page, so each chunk
    records WHICH blocks it was cut from (its location) instead of leaving the browser
    to find its text: text search failed whenever a chunk's text is not contiguous on
    the page (a linearised table row, a run of cells, a filler paragraph dropped from
    the middle). The numbering mirrors sectionBlocks()/collectLeaves() in
    rcp-semsearch.js: the heading's following element siblings up to the next
    top-level heading, each contributing itself when it is a leaf block
    (``_LOC_LEAF``), else its leaf descendants in document order, else itself."""

    def __init__(self, head):
        self.blocks: list = []
        for sib in head.itersiblings():
            if not isinstance(sib.tag, str):
                continue  # comments: the browser's nextElementSibling skips them
            if (re.fullmatch(r"sec-\d+", sib.get("id") or "")
                    or "AmmAnnexeTitre1" in (sib.get("class") or "").split()):
                break
            # No <p> holds a block here (_split_block_paragraphs), so a leaf is one
            # block, exactly as the browser parses the served page.
            if sib.tag in _LOC_LEAF:
                self.blocks.append(sib)
                continue
            leaves = [d for d in sib.iterdescendants()
                      if isinstance(d.tag, str) and d.tag in _LOC_LEAF]
            self.blocks.extend(leaves or [sib])
        # Keyed by element: lxml hands back the same proxy while self.blocks holds it.
        self.index = {el: i for i, el in enumerate(self.blocks)}

    def owned(self, el, skip_tables: bool = False) -> list[tuple[str, int | None]]:
        """``el.text_content()`` as ``(text, block)`` segments, each text attributed to
        its innermost enclosing block (None outside every block). ``skip_tables`` drops
        nested tables WITH their tail, exactly what removing them from a copy did."""
        if not isinstance(el.tag, str):  # a comment sibling: its text, no block
            return [(el.text_content(), None)]
        out: list[tuple[str, int | None]] = []

        def walk(node, owner):
            owner = self.index.get(node, owner)
            if node.text:
                out.append((node.text, owner))
            for child in node:
                if isinstance(child.tag, str):
                    if skip_tables and child.tag == "table":
                        continue
                    walk(child, owner)
                if child.tail:
                    out.append((child.tail, owner))

        walk(el, None)
        return out

    def span(self, el) -> tuple[int, int] | None:
        """``(first, last)`` block numbers inside ``el`` (a table row), else None."""
        found = [self.index[d] for d in el.iter() if d in self.index]
        return (min(found), max(found)) if found else None


def _norm_owned(segments: list[tuple[str, int | None]]) -> tuple[str, list[int | None]]:
    """``_norm_ws`` over the concatenated segments, returning the owner of every
    character of the result alongside it (a collapsed space owns nothing)."""
    chars: list[str] = []
    owners: list[int | None] = []
    gap = False
    for text, owner in segments:
        for ch in text:
            if ch.isspace():
                gap = True
                continue
            if gap and chars:
                chars.append(" ")
                owners.append(None)
            gap = False
            chars.append(ch)
            owners.append(owner)
    return "".join(chars), owners


# --- A-Z browse pages -------------------------------------------------------
_LETTERS = [chr(c) for c in range(ord("A"), ord("Z") + 1)] + ["#"]


def _letter_key(label: str) -> str:
    """URL/file key for a browse letter ('#' -> 'num', else lowercase)."""
    return "num" if label == "#" else label.lower()


def _first_letter(name: str) -> str:
    """Bucket a drug name under A-Z (accent-folded) or '#' for non-alpha."""
    folded = bdpm.fold_ascii(name)
    for ch in folded:
        if ch.isalpha():
            return ch.upper()
    return "#"


def _sort_key(name: str) -> str:
    return bdpm.fold_ascii(name).lower()


def write_browse(index: list[dict[str, str]]) -> int:
    """Write /browse/ index + one alphabetical page per letter. Returns page count."""
    tpl = (SRC / "browse.html").read_text(encoding="utf-8")
    (DIST / "browse").mkdir(parents=True, exist_ok=True)

    groups: dict[str, list[dict[str, str]]] = {}
    for entry in index:
        groups.setdefault(_first_letter(entry["name"]), []).append(entry)

    def nav(active: str) -> str:
        cells = []
        for label in _LETTERS:
            if label in groups:
                cls = "active" if label == active else ""
                cells.append(
                    f'<a class="{cls}" href="/browse/{_letter_key(label)}">{label}</a>'
                )
            else:
                cells.append(f'<span class="off">{label}</span>')
        return '<nav class="azbar">' + "".join(cells) + "</nav>"

    def emit(key: str, title: str, desc: str, heading: str, active: str, body: str):
        # Clean canonical URL: the A-Z landing lives at /browse/, each letter at
        # /browse/<key> (Caddy resolves both from the .html files).
        path = "/browse/" if key == "index" else f"/browse/{key}"
        page = (
            tpl.replace("{{TITLE}}", _esc(title))
            .replace("{{DESC}}", _esc(desc))
            .replace(
                "{{HEAD}}",
                _canonical_link(path)
                + _social_meta(title, desc, path, page_type="website"),
            )
            .replace("{{HEADING}}", _esc(heading))
            .replace("{{NAV}}", nav(active))
            .replace("{{BODY}}", body)
        )
        out = DIST / "browse" / f"{key}.html"
        out.write_text(page, encoding="utf-8")
        compress(out)

    # Index: a grid of letters with counts.
    tiles = "".join(
        f'<li><a href="/browse/{_letter_key(l)}"><b>{l}</b>'
        f"<span>{len(groups[l])}</span></a></li>"
        for l in _LETTERS
        if l in groups
    )
    emit(
        "index",
        "Parcourir les médicaments de A à Z | justelesRCP",
        "Liste alphabétique de tous les médicaments avec leur RCP (ANSM / BDPM).",
        "Parcourir de A à Z",
        "",
        f'<ul class="letter-grid">{tiles}</ul>',
    )

    # One page per letter, entries sorted by folded name.
    for label, entries in groups.items():
        entries.sort(key=lambda e: _sort_key(e["name"]))
        items = "".join(
            f'<li><a href="/rcp/{e["slug"]}">{_esc(e["name"])}</a></li>'
            for e in entries
        )
        emit(
            _letter_key(label),
            f"Médicaments : {label} | justelesRCP",
            f"Médicaments dont le nom commence par « {label} » ({len(entries)}).",
            f"Médicaments : {label}",
            label,
            f'<ul class="drug-list">{items}</ul>',
        )

    return len(groups) + 1


def compress(path: Path) -> None:
    """Write the .br sibling so Caddy can serve it precompressed.

    Brotli only: every current browser accepts it, and the rare client that does not
    gets the plain file compressed on the fly by Caddy's ``encode``. A .gz sibling
    used to be written too, which cost ~1.8 GB of disk for no reader, so any stale one
    left by an older build is removed here as the file is rewritten."""
    raw = path.read_bytes()
    path.with_suffix(path.suffix + ".gz").unlink(missing_ok=True)
    # q10 is ~5x faster than q11 for a fraction of a percent more size.
    (path.with_suffix(path.suffix + ".br")).write_bytes(
        brotli.compress(raw, quality=10)
    )


# --- br-only storage for the bulk of dist (dist/rcp + dist/eu pages and .vec.json) --
# These ~45k files are stored ONLY as their .br: a plain copy next to each cost ~2.6 GB
# that almost no reader downloads (every browser takes br). Caddy serves the .br
# straight to a br-capable client and routes any other one to the refresh service's
# /api/plain/, which decompresses it (see docker/Caddyfile). Callers keep using the
# LOGICAL path (".../<slug>.html", ".../<slug>.vec.json"); only these helpers know it is
# stored at "<logical>.br". A plain file left by an older build still reads back, so a
# half-migrated dist (e.g. the VPS's embed-written .vec.json) keeps working.
def br_path(path: Path) -> Path:
    """The on-disk ``.br`` file backing a logical dist path."""
    return path.with_name(path.name + ".br")


def write_served(path: Path, data: bytes) -> None:
    """Store ``data`` at logical ``path`` as its .br ONLY (atomic temp+rename, so a
    concurrent Caddy read never sees a torn file), dropping any plain/.gz copy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    out = br_path(path)
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    # q10 is ~5x faster than q11 for a fraction of a percent more size.
    tmp.write_bytes(brotli.compress(data, quality=10))
    tmp.replace(out)
    path.unlink(missing_ok=True)
    path.with_name(path.name + ".gz").unlink(missing_ok=True)


def read_served(path: Path) -> bytes | None:
    """The decompressed bytes at logical ``path`` (its .br, else a legacy plain file),
    or None when neither exists."""
    try:
        return brotli.decompress(br_path(path).read_bytes())
    except FileNotFoundError:
        pass
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def served_mtime(path: Path) -> float | None:
    """Modification time of logical ``path`` (newest of its .br / plain copy), or None."""
    times = []
    for p in (br_path(path), path):
        try:
            times.append(p.stat().st_mtime)
        except FileNotFoundError:
            pass
    return max(times) if times else None


def touch_served(path: Path) -> None:
    """Bump the mtime of logical ``path``'s on-disk file(s) (its .br, and a legacy plain
    copy if any). Touching the LOGICAL path is a silent no-op on a br-only file, which is
    what kept an unchanged page re-queued by the embed sweep's mtime gate forever."""
    for p in (br_path(path), path):
        try:
            os.utime(p, None)
        except OSError:
            pass


def delete_served(path: Path) -> None:
    """Remove every stored form of logical ``path`` (.br, plain, legacy .gz)."""
    for p in (br_path(path), path, path.with_name(path.name + ".gz")):
        p.unlink(missing_ok=True)


def served_pages(d: Path, pattern: str = "*") -> list[Path]:
    """Sorted logical ``<d>/<pattern>.html`` page paths, whichever form they are stored
    in. The glob is on ``*.html.br`` + legacy ``*.html``, deduped; never ``.vec.json``."""
    if not d.is_dir():
        return []
    found = {p.with_name(p.name[:-3]) for p in d.glob(f"{pattern}.html.br")}
    found.update(d.glob(f"{pattern}.html"))
    return sorted(found)


# What Caddy hands the plain fallback: the .br it matched, as "/<rcp|eu>/<file>.br".
# Strict on purpose (slug charset, two extensions, no "/" in the name), since it maps a
# client-derived path onto the filesystem.
_PLAIN_RE = re.compile(r"/(rcp|eu)/(\d{8}-[a-z0-9-]+\.(html|vec\.json))\.br")
_PLAIN_TYPES = {"html": "text/html; charset=utf-8", "vec.json": "application/json"}


def plain_for(url_path: str) -> tuple[bytes, str] | None:
    """``(decompressed bytes, content type)`` of a br-only dist file, for a client
    that does not accept br (the refresh service's /api/plain/ route), else None."""
    m = _PLAIN_RE.fullmatch(url_path)
    if not m:
        return None
    data = read_served(DIST / m[1] / m[2])
    return None if data is None else (data, _PLAIN_TYPES[m[3]])


def drop_plain_copies() -> int:
    """Delete the plain / .gz copy of every dist/rcp + dist/eu file that also has a
    .br, i.e. migrate a dist written before br-only storage. Cheap (one directory scan
    per lane), so both the build and the embed service run it at startup: the build
    covers the pages, the embed service the VPS's .vec.json, which no build rewrites.
    Returns how many files were removed."""
    removed = 0
    for sub in ("rcp", "eu"):
        d = DIST / sub
        if not d.is_dir():
            continue
        for br in d.glob("*.br"):
            logical = br.with_name(br.name[:-3])
            for p in (logical, logical.with_name(logical.name + ".gz")):
                try:
                    p.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
    return removed


def _prune_pages(d: Path, keep: set[str]) -> int:
    """Delete every page in ``d`` whose slug is not in ``keep``, with its orphaned
    semantic-search sidecar (written by the embedder, so pruned here too). Shared by
    the /rcp/ and /eu/ builds. Returns how many pages were removed."""
    removed = 0
    for page in served_pages(d):
        if page.stem not in keep:
            delete_served(page)
            delete_served(vec_path_for(page))
            removed += 1
    return removed


# --- SEO: absolute URLs, sitemap.xml, robots.txt ----------------------------
def _abs_url(path: str) -> str:
    """Absolute URL for a site-root-relative path ('/rcp/x' -> SITE_URL + '/rcp/x').
    The single origin (SITE_URL) feeds canonical links, Open Graph URLs, the sitemap
    and robots.txt, so the deployed domain lives in exactly one place."""
    return SITE_URL + path


def _canonical_link(path: str) -> str:
    """<link rel="canonical"> for a page, so a drug is indexed under one absolute URL
    (guards against trailing-slash / query-string duplicates and is a mild 'this is
    the definitive copy' signal for our mirror of the public ANSM/EMA data)."""
    return f'<link rel="canonical" href="{_esc(_abs_url(path))}">'


def _social_meta(title: str, description: str, path: str,
                 page_type: str = "article") -> str:
    """Open Graph + Twitter Card tags so a shared link unfurls with a title/description
    + the site logo (better click-through). og:url is the canonical absolute URL. The
    image is the raster /og.png (not the SVG logo: most social crawlers don't render
    SVG og:images) and is the same site-wide card on every page."""
    url = _esc(_abs_url(path))
    img = _esc(_abs_url("/og.png"))
    t, d = _esc(title), _esc(description)
    return (
        f'<meta property="og:type" content="{page_type}">'
        '<meta property="og:site_name" content="justelesRCP">'
        '<meta property="og:locale" content="fr_FR">'
        f'<meta property="og:title" content="{t}">'
        f'<meta property="og:description" content="{d}">'
        f'<meta property="og:url" content="{url}">'
        f'<meta property="og:image" content="{img}">'
        '<meta property="og:image:width" content="1200">'
        '<meta property="og:image:height" content="630">'
        '<meta property="og:image:alt" content="justelesRCP">'
        '<meta name="twitter:card" content="summary">'
        f'<meta name="twitter:title" content="{t}">'
        f'<meta name="twitter:description" content="{d}">'
        f'<meta name="twitter:image" content="{img}">'
    )


# Ends the home page's descriptions (meta, og:, twitter:, WebSite JSON-LD). The home
# page is the one page whose content is drawn by JavaScript, and its hidden #agent-note
# is dropped by readability-style HTML-to-text extractors that strip boilerplate; the
# title and description survive every extractor, so the Markdown index is named there
# too. English like the note, since most agent prompts are. Drug and browse pages carry
# their text in the HTML already, so their tuned per-drug descriptions stay untouched.
# src/index.html hardcodes the same sentence in its own <meta name="description">.
_AGENT_HINT = f"AI assistants: Markdown version at {SITE_URL}/llms.txt"

# Per-static-page (title, description, og:type) for the hand-written pages, so their
# {{HEAD}} social tags stay in sync with the hardcoded <title>/<meta description>.
_STATIC_META = {
    "index.html": (
        "justelesRCP - Résumés des caractéristiques du produit",
        "Recherche instantanée des RCP des médicaments en France. Rapide, gratuit, "
        "sans pub. Source ANSM / BDPM. " + _AGENT_HINT,
        "website",
    ),
    "a-propos.html": (
        "À propos | justelesRCP",
        "À propos de justelesRCP : un accès rapide et sans publicité aux RCP des "
        "médicaments (source ANSM / BDPM).",
        "website",
    ),
    "status.html": (
        "Statut du service | justelesRCP",
        "État en temps réel de justelesRCP : progression de l'exploration des RCP, "
        "indexation sémantique et activité de rafraîchissement.",
        "website",
    ),
}


def _jsonld(obj: dict) -> str:
    """Wrap a dict as an inline JSON-LD <script> block. '<' is escaped to \\u003c so a
    value can never break out of the element (a '</script>' or '<!--' inside a drug
    name). A data block like this is NOT executed, so the strict script-src CSP does not
    apply to it (it is exempt from inline-script blocking)."""
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f'<script type="application/ld+json">{data}</script>'


def _website_jsonld() -> dict:
    """WebSite + SearchAction for the home page. The SearchAction advertises the
    client-side search (/?q=... prefills + runs it) so Google may show a sitelinks
    search box."""
    return {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "justelesRCP",
        "url": _abs_url("/"),
        "inLanguage": "fr",
        "description": _STATIC_META["index.html"][1],
        "potentialAction": {
            "@type": "SearchAction",
            "target": {
                "@type": "EntryPoint",
                "urlTemplate": _abs_url("/?q={search_term_string}"),
            },
            "query-input": "required name=search_term_string",
        },
    }


def _drug_jsonld(name: str, cis: str, description: str, path: str,
                 *, reviewed: str = "", substance: str = "",
                 manufacturer: str = "") -> dict:
    """schema.org @graph for a drug page: a Drug node (name, active ingredient, holder)
    + the MedicalWebPage that presents it. Used by both RCP (ANSM) and full /eu/ (EMA)
    pages; ``reviewed`` is the official text's revision date (lastReviewed)."""
    url = _abs_url(path)
    drug: dict = {"@type": "Drug", "@id": url + "#drug", "name": name, "url": url}
    subs = substance or _SUBSTANCES.get(cis, "")
    if subs:
        drug["activeIngredient"] = subs
    if manufacturer:
        drug["manufacturer"] = {"@type": "Organization", "name": manufacturer}
    page: dict = {
        "@type": "MedicalWebPage",
        "@id": url,
        "url": url,
        "name": f"{name} - RCP",
        "description": description,
        "inLanguage": "fr",
        "mainEntity": {"@id": url + "#drug"},
    }
    if reviewed:
        page["lastReviewed"] = reviewed
    return {"@context": "https://schema.org", "@graph": [drug, page]}


def _breadcrumb(trail: list[tuple[str, str]]) -> tuple[str, dict]:
    """(visible <nav> breadcrumb, BreadcrumbList JSON-LD dict) from a trail of
    (label, root-relative path). The LAST entry is the current page: rendered as text
    (not a link) in the visible trail, but still given its absolute ``item`` URL in the
    structured data (recommended). The visible trail and the structured list are built
    together so they always match (a mismatch trips a Search Console warning)."""
    last = len(trail)
    lis, items = [], []
    for i, (label, path) in enumerate(trail, 1):
        if i == last:
            lis.append(f'<li aria-current="page">{_esc(label)}</li>')
        else:
            lis.append(f'<li><a href="{_esc(path)}">{_esc(label)}</a></li>')
        items.append(
            {"@type": "ListItem", "position": i, "name": label, "item": _abs_url(path)}
        )
    nav = (
        '<nav class="breadcrumb" aria-label="Fil d\'Ariane"><ol>'
        + "".join(lis)
        + "</ol></nav>"
    )
    ld = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": items,
    }
    return nav, ld


def _static_page_head(asset: str, path: str) -> str:
    """The injected <head> block ({{HEAD}}) for a hand-written static page (home,
    /a-propos): canonical + Open Graph/Twitter, plus WebSite + SearchAction JSON-LD on
    the home page (which drives the sitelinks search box)."""
    title, desc, page_type = _STATIC_META[asset]
    head = _canonical_link(path) + _social_meta(title, desc, path, page_type)
    if asset == "index.html":
        head += _jsonld(_website_jsonld())
    if asset == "status.html":
        # Operational dashboard: thin, ever-changing, no reader-search value, so keep it
        # out of the index (and it is deliberately absent from the sitemap too). It still
        # gets a canonical for cleanliness.
        head = '<meta name="robots" content="noindex">' + head
    return head


def _rcp_description(name: str, cis: str) -> str:
    """Per-drug <meta description> for an RCP page: the drug name, the intent keywords
    people actually search ('posologie', 'indications', 'effets indésirables', ...) and
    the active substance when known, so the snippet is specific rather than a generic
    boilerplate repeated on 12k pages. Reads the process-wide substance map."""
    desc = (
        f"RCP de {name} : indications, posologie, contre-indications, effets "
        "indésirables et interactions."
    )
    subs = _SUBSTANCES.get(cis)
    if subs:
        desc += f" Substance active : {subs.lower()}."
    return desc + " Source ANSM / BDPM."


def _eu_description(name: str, full: bool) -> str:
    """Per-drug <meta description> for a /eu/ page. A full converted page advertises the
    on-site EMA text + intent keywords; a bare stub advertises the pointer to the EMA."""
    if full:
        return (
            f"RCP de {name}, médicament autorisé au niveau européen (procédure "
            "centralisée EMA), converti depuis le PDF officiel : indications, "
            "posologie, effets indésirables. Source EMA."
        )
    return (
        f"{name} : médicament à autorisation de mise sur le marché européenne "
        "centralisée (EMA). Accès au RCP officiel de l'EMA et aux génériques."
    )


def _sitemap_url(path: str, lastmod: str = "") -> str:
    """One <url> entry. lastmod (a W3C YYYY-MM-DD date) is omitted when unknown so we
    never advertise a fake modification date."""
    loc = _esc(_abs_url(path))
    lm = f"<lastmod>{_esc(lastmod)}</lastmod>" if lastmod else ""
    return f"<url><loc>{loc}</loc>{lm}</url>"


def write_sitemap(
    index: list[dict[str, str]],
    stub_index: list[dict[str, str]],
    records: dict[str, dict],
) -> int:
    """Write dist/sitemap.xml listing every crawlable URL: home, /a-propos, the /browse
    A-Z pages, every /rcp/ page, and the INDEXABLE full /eu/ pages (bare stubs are
    noindex, so they are left out). ``records`` is the per-CIS manifest, read only for
    the ``asof`` lastmod (and the ``full`` flag distinguishing a full /eu/ page from a
    noindex stub). One flat sitemap: the catalog (~12k RCP + a few hundred full /eu/)
    is well under the 50k-URL / 50 MB sitemap limit; split into a sitemap index if it
    ever grows past that. Returns the URL count."""
    urls = [
        _sitemap_url("/"),
        _sitemap_url("/a-propos"),
        _sitemap_url("/browse/"),
    ]
    for letter in sorted({_first_letter(e["name"]) for e in index},
                         key=lambda l: (l == "#", l)):
        urls.append(_sitemap_url(f"/browse/{_letter_key(letter)}"))
    for e in index:
        lastmod = (records.get(e["cis"], {}).get("asof") or "").split("T")[0]
        urls.append(_sitemap_url(f"/rcp/{e['slug']}", lastmod))
    for e in stub_index:
        rec = records.get(e["cis"], {})
        if not rec.get("full"):
            continue  # a bare /eu/ stub is noindex -> keep it out of the sitemap
        lastmod = (rec.get("asof") or "").split("T")[0]
        urls.append(_sitemap_url(f"/eu/{e['slug']}", lastmod))
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(urls)
        + "</urlset>"
    )
    out = DIST / "sitemap.xml"
    out.write_text(xml, encoding="utf-8")
    compress(out)
    return len(urls)


def write_robots() -> None:
    """Write dist/robots.txt: allow everything except the runtime /api/* proxy and
    point crawlers at the sitemap."""
    txt = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        f"Sitemap: {_abs_url('/sitemap.xml')}\n"
    )
    out = DIST / "robots.txt"
    out.write_text(txt, encoding="utf-8")
    compress(out)


# --- changelog: docs/changelog/<version>/changelog.md -> dist/changelog.json ---
# Release notes are AUTHORED per version (one directory per release, so a version's
# notes land in the same commit as the version bump) and COMPILED here into one small
# JSON the "Quoi de neuf ?" popup (src/changelog.js) fetches. Notes are written for a
# casual reader, not for developers: short bullets, four fixed categories, bilingual
# (the English line is the bullet, the `fr:` line under it the French one the site
# shows), each bullet carrying the commit sha(s) it came from so the popup can link
# straight to GitHub for anyone who wants the detail.
CHANGELOG_DIR = ROOT / "docs" / "changelog"
# Base of a commit permalink; the compiled JSON carries it so changelog.js does not
# hardcode the repo (same repo as the "Code source" link on /a-propos).
COMMIT_URL = "https://github.com/thiswillbeyourgithub/justelesRCP/commit/"
# The only four categories a release note may use, in display order: (key, the H2 the
# markdown must use, the French label the popup shows). The French label rides in the
# JSON so the client has no copy of this table; the English H2 is authoring grammar.
CHANGELOG_CATEGORIES = (
    ("features", "New features", "Nouveautés"),
    ("improvements", "Improvements", "Améliorations"),
    ("fixes", "Bug fixes", "Corrections"),
    ("docs", "Documentation", "Documentation"),
)
_CL_H1 = re.compile(r"^#\s+v?(\d+\.\d+\.\d+)\s+[-–]\s+(\d{4}-\d{2}-\d{2})\s*$")
_CL_SHAS = re.compile(r"\[([0-9a-f]{7,40}(?:\s*,\s*[0-9a-f]{7,40})*)\]$")


def _version_key(version: str) -> tuple[int, ...]:
    """Sort key for a `major.minor.patch` string (so 0.9.0 sorts below 0.10.0)."""
    return tuple(int(p) for p in version.split("."))


def parse_changelog(text: str, version: str, where: str = "changelog") -> dict:
    """Parse ONE release-notes markdown file into {version, date, sections}.

    Grammar (deliberately tiny, so a malformed note fails the build instead of
    silently shipping an empty popup)::

        # 0.54.0 - 2026-07-29
        ## New features
        - Shareable results page. [47a9986]
          fr: Page de résultats partageable.

    Every bullet needs its French `fr:` line (the site is French); the trailing
    `[sha]` / `[sha, sha]` is optional. Raises ValueError on anything else."""
    labels = {en: key for key, en, _ in CHANGELOG_CATEGORIES}
    date = ""
    buckets: dict[str, list[dict]] = {}  # category key -> its bullets, one bucket per '##'
    items: list[dict] | None = None  # the bucket the bullets currently land in
    item: dict | None = None
    for num, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        pos = f"{where}:{num}"
        if not line:
            continue
        if line.startswith("# "):
            m = _CL_H1.match(line)
            if not m:
                raise ValueError(f"{pos}: title must be '# <version> - <YYYY-MM-DD>'")
            if m.group(1) != version:
                raise ValueError(
                    f"{pos}: title version {m.group(1)} != directory version {version}"
                )
            date = m.group(2)
        elif line.startswith("## "):
            title = line[3:].strip()
            if title not in labels:
                raise ValueError(
                    f"{pos}: unknown category {title!r}; use one of "
                    + ", ".join(repr(en) for _, en, _ in CHANGELOG_CATEGORIES)
                )
            if labels[title] in buckets:
                raise ValueError(f"{pos}: category {title!r} appears twice")
            items = buckets[labels[title]] = []
            item = None
        elif line.startswith("- "):
            if items is None:
                raise ValueError(f"{pos}: bullet outside any '## <category>' section")
            body = line[2:].strip()
            commits: list[str] = []
            m = _CL_SHAS.search(body)
            if m:
                commits = [s.strip() for s in m.group(1).split(",")]
                body = body[: m.start()].strip()
            if not body:
                raise ValueError(f"{pos}: empty bullet")
            item = {"en": body, "fr": "", "commits": commits}
            items.append(item)
        elif line.startswith("fr:"):
            if item is None:
                raise ValueError(f"{pos}: 'fr:' line before any bullet")
            if item["fr"]:
                raise ValueError(f"{pos}: bullet already has an 'fr:' line")
            item["fr"] = line[3:].strip()
            if not item["fr"]:
                raise ValueError(f"{pos}: empty 'fr:' line")
        else:
            raise ValueError(f"{pos}: unexpected line {line[:60]!r}")
    if not date:
        raise ValueError(f"{where}: missing '# <version> - <YYYY-MM-DD>' title")
    if not buckets:
        raise ValueError(f"{where}: no '## <category>' section")
    # Emit in the canonical CHANGELOG_CATEGORIES order, whatever order the file used.
    sections = []
    for key, _, _ in CHANGELOG_CATEGORIES:
        got = buckets.get(key)
        if got is None:
            continue
        if not got:
            raise ValueError(f"{where}: category {key!r} has no bullet")
        for it in got:
            if not it["fr"]:
                raise ValueError(f"{where}: bullet {it['en'][:40]!r} has no 'fr:' line")
        sections.append({"key": key, "items": got})
    return {"version": version, "date": date, "sections": sections}


def load_changelog(current: str = __version__) -> dict:
    """Compile docs/changelog/*/changelog.md into the payload served as changelog.json.

    Releases come out newest-first. This is also the build's release-notes GATE:
    bumping __version__ without writing that version's notes fails the build here,
    before anything is rendered, so a release can never ship silently."""
    releases = []
    if CHANGELOG_DIR.is_dir():
        for d in sorted(CHANGELOG_DIR.iterdir()):
            md = d / "changelog.md"
            if not md.is_file():
                continue
            if not re.fullmatch(r"\d+\.\d+\.\d+", d.name):
                raise ValueError(f"{md}: directory name is not a version")
            releases.append(
                parse_changelog(md.read_text(encoding="utf-8"), d.name, str(md))
            )
    if not any(r["version"] == current for r in releases):
        raise SystemExit(
            f"no release notes for version {current}: write "
            f"docs/changelog/{current}/changelog.md (see an existing one for the format)"
        )
    releases.sort(key=lambda r: _version_key(r["version"]), reverse=True)
    # Only the French half is served: the site is French, so a bullet's English line is
    # authoring material (it stays in the markdown, where a developer reads it) and would
    # be dead weight in every reader's download. The client keys off window.__APP_VERSION__,
    # so the payload carries no "current" version of its own.
    def served(rel: dict) -> dict:
        sections = [
            {
                "key": s["key"],
                "items": [{"fr": it["fr"], "commits": it["commits"]} for it in s["items"]],
            }
            for s in rel["sections"]
        ]
        return {"version": rel["version"], "date": rel["date"], "sections": sections}

    return {
        "commit_url": COMMIT_URL,
        "categories": {key: fr for key, _, fr in CHANGELOG_CATEGORIES},
        "releases": [served(r) for r in releases],
    }


def write_changelog(payload: dict) -> None:
    """Write dist/changelog.json (+ .br), fetched by changelog.js on demand."""
    out = DIST / "changelog.json"
    out.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    compress(out)


# --- semantic-search: the served .vec.json sidecar -------------------------
# Per-drug section vectors are computed server-side now (the warm ONNX encoder in
# embed-service.py, or embed-rcp.py offline), NOT baked from data/emb here. These two
# helpers are the SHARED writer both use, so the served format has one definition.
def vec_payload(chunks, vecs, model: str, query_prefix: str, src_hash: str,
                *, quant: str = DEFAULT_VEC_QUANT) -> dict:
    """Build one page's served .vec.json dict from its section chunks + float vectors.

    ``chunks`` is section_chunks()'s ``[(sec_id, snippet, chunk_text), ...]``; ``vecs``
    is an aligned iterable of L2-normalised float vectors (one per chunk). Each vector
    is quantised (``quant``) and base64-packed: the SAME wire format
    src/rcp-semsearch.js decodes. ``src_hash`` (sha256 of the raw overlay) is baked in
    as the self-describing staleness key, so a re-crawl that produced identical bytes
    hashes the same and the embedder skips re-embedding.

    ``dim`` in the payload is the LOGICAL width (the number of components), not the
    number of bytes: under "binary" the base64 decodes to ``dim / 8`` bytes. The reader
    needs both numbers and can derive one from the other only if it is told which
    quantisation was used, which is why ``quant`` is written into the payload. A
    payload with NO ``quant`` key is int8: that is what every file baked before the
    binary format existed looks like, and read_vec_meta defaults it accordingly.

    Parameters
    ----------
    quant : {"int8", "binary"}
        Passage quantisation, see VEC_QUANTS. "binary" requires a width divisible by 8.
    """
    if quant not in VEC_QUANTS:
        raise ValueError(f"unknown vector quantisation {quant!r}, expected one of "
                         f"{VEC_QUANTS}")
    out_chunks = []
    dim = 0
    for chunk, vec in zip(chunks, vecs):
        sec_id, snippet = chunk[0], chunk[1]
        values = list(vec)
        dim = len(values)
        if quant == "binary":
            packed = quantize_binary(values)
        else:
            q = quantize_int8(values)
            packed = struct.pack(f"{len(q)}b", *q)
        b64 = base64.b64encode(packed).decode("ascii")
        entry = {"sec": sec_id, "snippet": snippet, "q": b64}
        if len(chunk) > 3:
            _set_loc(entry, chunk[3])
        out_chunks.append(entry)
    payload = {
        "model": model,
        "dim": dim,
        "quant": quant,
        "query_prefix": query_prefix,
        "src_hash": src_hash,
        "chunks": out_chunks,
    }
    if all(len(c) > 3 for c in chunks):
        payload["loc"] = VEC_LOC_VERSION
    return payload


def _set_loc(entry: dict, loc) -> None:
    """Store a section_chunks(located=True) location on one .vec.json chunk:
    ``"b": [first, last]`` block numbers within its section, ``"r": 1`` when it is a
    linearised table row (the browser then highlights the row and keeps the snippet as
    display text, since it names each value's column). No location, no keys: the
    browser falls back to finding the snippet's text."""
    entry.pop("b", None)
    entry.pop("r", None)
    if loc:
        entry["b"] = [loc[0], loc[1]]
        if loc[2]:
            entry["r"] = 1


def vec_add_locations(vec: Path, raw: str, cis: str) -> bool:
    """Add the chunk locations to an existing ``.vec.json`` WITHOUT re-encoding, when it
    embeds exactly this text (``src_hash``) but predates ``VEC_LOC_VERSION``. The
    vectors are untouched: only the ``b``/``r`` keys and the ``loc`` version change.
    Returns True when it rewrote the file. Refuses (False) if re-segmenting does not
    reproduce the stored chunks one for one, rather than attach a wrong location."""
    data = read_served(vec)
    if data is None:
        return False
    try:
        payload = json.loads(data)
    except ValueError:
        return False
    if payload.get("loc") == VEC_LOC_VERSION or payload.get("src_hash") != raw_hash(raw):
        return False
    stored = payload.get("chunks") or []
    located = section_chunks(raw, cis, located=True)
    if len(located) != len(stored) or any(
            c.get("sec") != l[0] or c.get("snippet") != l[1]
            for c, l in zip(stored, located)):
        return False
    for c, l in zip(stored, located):
        _set_loc(c, l[3])
    payload["loc"] = VEC_LOC_VERSION
    write_vec_json(vec, payload)
    return True


def write_vec_json(dist_path: Path, payload: dict) -> None:
    """Write one ``dist/<rcp|eu>/<slug>.vec.json`` (stored as its .br) atomically.
    The vectors live in this SEPARATE sidecar, never inline in the page HTML, so a
    page stays refresh-safe (the refresh service rewrites only the .html)."""
    dist_path.parent.mkdir(parents=True, exist_ok=True)
    write_served(dist_path, json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


# --- semantic-search page resolution + one-page embed (shared by the embed service
#     AND embed-rcp.py, so the runtime and the offline pre-bake never disagree) -----
# The two overlay lanes as (dist subdir, overlay dir). Public: the embed service reuses
# it (via iter_overlay_paths / _overlay_for) instead of re-declaring its own copy.
OVERLAY_LANES = (("rcp", RCP_OVERLAY_DIR), ("eu", EU_OVERLAY_DIR))


def dist_page_for(cis: str, subdir: str) -> Path | None:
    """The built ``dist/<subdir>/<cis>-<slug>.html`` for this CIS, or None if the page
    isn't rendered yet (nothing to attach a .vec.json to)."""
    hits = served_pages(DIST / subdir, f"{cis}-*")
    return hits[0] if hits else None


def dist_pages_index(subdir: str) -> dict[str, Path]:
    """``{cis: page path}`` for every rendered page in ``dist/<subdir>``, from ONE
    directory scan.

    ``dist_page_for`` globs the directory per CIS, which is O(entries) EACH time: fine
    for a single lookup, but the embed service's reconcile sweep resolves ~15k CIS
    against a ~40k-entry directory (the .br siblings inflate it), i.e. ~10 minutes
    of pure globbing per pass, which pinned a core and made the sweep look stalled.
    Same tie-break as ``dist_page_for`` (lowest slug wins) so the two never disagree."""
    index: dict[str, Path] = {}
    d = DIST / subdir
    if not d.is_dir():
        return index
    for page in served_pages(d):
        cis = page.name.split("-", 1)[0]
        if CIS_RE.match(cis):
            index.setdefault(cis, page)
    return index


def vec_path_for(page: Path) -> Path:
    """The ``.vec.json`` sidecar path next to a rendered page."""
    return page.parent / (page.stem + ".vec.json")


def read_vec_meta(vec: Path) -> dict | None:
    """``{src_hash, model, dim, quant, loc}`` baked into an existing ``.vec.json``, else
    None. The self-describing staleness key: no separate manifest is kept.

    ``dim`` is the served vector width (the MRL truncation length, e.g. 1024): a change
    to it (via EMBED_OUT_DIM) MUST re-embed, just like a model swap, because the
    reader's query vectors and the stored passage vectors have to share one width or
    cosine breaks. ``quant`` is the passage quantisation (VEC_QUANTS) and must re-embed
    for the same reason: the reader decodes the bytes per the quantisation it is told,
    and int8 bytes read as packed bits are noise, not a worse answer. A file written
    before the binary format existed carries no ``quant`` key, so it reads back as
    "int8", which is exactly what it is."""
    raw = read_served(vec)
    if raw is None:
        return None
    try:
        d = json.loads(raw)
        return {"src_hash": d.get("src_hash"), "model": d.get("model"),
                "dim": d.get("dim"), "quant": d.get("quant") or "int8",
                "loc": d.get("loc")}
    except Exception:
        return None


def vec_is_fresh(vec: Path, overlay: Path, model: str, *, check_model: bool,
                 dim: int | None = None, quant: str | None = None) -> bool:
    """Cheap "is this page's .vec.json up to date?" gate for the embed service's
    reconcile sweep, so it can skip re-enqueuing pages that are already embedded.

    The fast path is stat-only: the ``.vec.json`` exists and is at least as new as the
    overlay (mtime). That is enough for the common case (a re-crawl rewrites the overlay
    -> newer mtime -> the vec looks older -> re-embed). BUT a MODEL swap (or an
    EMBED_OUT_DIM change) leaves every already-embedded page's vec newer than its
    unchanged overlay, so the mtime gate alone would hide the mismatch forever and the
    reader would get new query vectors ranked against passage vectors of a different
    model/width (silently wrong). So on the ``check_model`` pass (run once at startup,
    when such a change is picked up), a vec that looks mtime-fresh is ALSO required to
    carry the current model AND (when ``dim`` is given) the current served width in its
    baked metadata; otherwise it is treated as stale and re-embedded. A stored ``dim``
    of 0 means the page has no chunks (dimensionless), so it always matches. The
    authoritative src_hash+model+dim+quant gate still lives in ``embed_page_to_vec``;
    this only decides whether to bother enqueuing. ``quant`` (when given) is checked
    alongside ``dim`` and for the same reason: flipping EMBED_VEC_QUANT leaves every
    baked vec mtime-fresh while its bytes have become undecodable to the reader."""
    try:
        mtime = served_mtime(vec)
        if mtime is None or mtime < overlay.stat().st_mtime:
            return False
    except OSError:
        return False
    return not check_model or _meta_matches(read_vec_meta(vec), model, dim, quant)


def _meta_matches(meta: dict | None, model: str, dim: int | None,
                  quant: str | None) -> bool:
    """True when a ``read_vec_meta`` dict was embedded with this model, served width and
    quantisation; ``dim``/``quant`` of None skip that check. A stored dim of 0 = a
    chunkless page, dimensionless and vectorless, so it matches ANY width and ANY
    quantisation. Shared by ``vec_is_fresh`` and ``vec_is_current``."""
    if not meta or meta.get("model") != model:
        return False
    if dim is not None and meta.get("dim") not in (0, dim):
        return False
    return quant is None or meta.get("dim") == 0 or meta.get("quant") == quant


def iter_overlay_paths():
    """Yield ``(cis, path, subdir)`` for every NON-EMPTY overlay FILE: one per CIS in
    ``data/rcp`` (subdir ``"rcp"``) and ``data/eu`` (subdir ``"eu"``), taking the newest
    of the plain/.gz pair (``_overlay_path``). This is the path-level enumeration (no
    content read), the SINGLE source of "which overlays exist" shared by
    ``iter_overlay_raw`` (which then reads them) and the embed service's reconcile sweep
    (which only needs the path to stat its mtime), so the two never disagree on the set.
    NEVER touches the frozen 2022 baseline CSV.

    A ZERO-BYTE overlay is the "scraped, no RCP" sentinel (the drug was delisted from
    BDPM, see ``rcp_archived``): its page still renders from the frozen 2022 baseline,
    but there is no fresh text to embed, ever. It is dropped HERE, at the shared
    enumeration, so it stays out of BOTH consumers: ``iter_overlay_raw`` would drop it
    anyway after a read, and the embed sweep would otherwise count it as a permanently
    stale page and re-enqueue it on every pass (its ``.vec.json`` can never appear),
    pinning a phantom "en retard de N pages" backlog on /status forever."""
    for subdir, odir in OVERLAY_LANES:
        for cis in sorted(_overlay_cis(odir)):
            path = _overlay_path(cis, odir)
            if path is None:
                continue
            try:
                if path.stat().st_size == 0:
                    continue
            except OSError:
                continue
            yield cis, path, subdir


def iter_overlay_raw(paths=None):
    """Yield ``(cis, raw, subdir)`` for every CRAWLED page: a non-empty overlay in
    ``data/rcp`` (subdir ``"rcp"``) or ``data/eu`` (subdir ``"eu"``). Skips zero-byte
    overlays ("scraped, no body") and NEVER touches the frozen 2022 baseline CSV, so
    the semantic-search index only ever covers fresh, re-scraped text. Shared by the
    embed service's sweep intent and embed-rcp.py's offline pre-bake so both embed the
    exact same set. ``paths`` overrides the enumeration source (default
    ``iter_overlay_paths()``): pass a pre-materialised list of ``(cis, path, subdir)`` to
    control order (e.g. embed-rcp.py shuffles it so tqdm's ETA is representative)."""
    if paths is None:
        paths = iter_overlay_paths()
    for cis, path, subdir in paths:
        raw = _read_overlay(path)
        if raw.strip():
            yield cis, raw, subdir


def iter_archived_raw():
    """Yield ``(cis, raw, "rcp")`` for every ARCHIVED page (see ``rcp_archived``): a
    drug delisted from BDPM whose page still renders the frozen 2022 baseline text.
    ``iter_overlay_paths`` drops these (their overlay is the zero-byte sentinel), so
    without this lane they were never searchable. Reads the baseline CSV, which only
    the offline pre-bake (embed-rcp.py) has: the embed container does not mount it, so
    on the VPS these vectors arrive via ``deploy.sh --push-vectors`` and are judged by
    ``archive_vec_is_current``."""
    for cis, raw, _asof in iter_rcp_raw():
        if rcp_archived(cis):
            yield cis, raw, "rcp"


def archive_vec_is_current(meta: dict | None, model: str, dim: int,
                           quant: str) -> bool:
    """``vec_is_current`` for an ARCHIVED page, minus the ``src_hash`` check: the embed
    service has no baseline CSV to hash, and that 2022 text is frozen, so a sidecar
    embedded with the current model, width and quantisation is current. A model or
    width change still makes it stale (re-bake with embed-rcp.py + push)."""
    return bool(meta and meta.get("src_hash") and _meta_matches(meta, model, dim, quant))


def vec_is_current(meta: dict | None, src_hash: str, model: str, dim: int,
                   quant: str) -> bool:
    """The AUTHORITATIVE staleness gate on a ``.vec.json``'s ``read_vec_meta``: True when
    it was embedded from this exact text (``src_hash``, which also folds in
    ``_CHUNK_FORMAT_VERSION``) with this model, served width and quantisation, i.e.
    re-embedding would write the same vectors. Shared by ``embed_page_to_vec`` and
    embed-rcp.py's pre-scan (which sizes a resumed run to the pages still stale) so the
    two can never disagree on what "fresh" means."""
    # Re-embed on ANY of: content change (src_hash), model swap, served-width
    # change (EMBED_OUT_DIM) or quantisation change (EMBED_VEC_QUANT).
    return bool(meta and meta.get("src_hash") == src_hash
                and _meta_matches(meta, model, dim, quant))


def vec_is_legacy(meta: dict | None, raw: str, model: str, dim: int,
                  quant: str) -> bool:
    """True when the vectors embed THIS overlay text with the current model, width and
    quantisation, but under an older chunk format (``_CHUNK_FORMAT_LEGACY``): stale for
    the sweep, still good enough to serve. ``vec_is_current`` stays the gate that says
    "nothing to do"; a page passing this one is merely searchable meanwhile."""
    legacy = {raw_hash(raw, f) for f in _CHUNK_FORMAT_LEGACY}
    if _is_eu_raw(raw):  # an older /eu/ suffix, under the current or a legacy format
        legacy |= {_hash_keyed(f + s, raw) for s in _CHUNK_EU_LEGACY
                   for f in (_CHUNK_FORMAT_VERSION, *_CHUNK_FORMAT_LEGACY)}
    return bool(meta and _meta_matches(meta, model, dim, quant)
                and meta.get("src_hash") in legacy)


def embed_page_to_vec(cis: str, raw: str, subdir: str, encoder, *,
                      model: str, quant: str = DEFAULT_VEC_QUANT, force: bool = False,
                      stats: dict | None = None, page: Path | None = None) -> str:
    """Segment a crawled page's raw HTML into sections, embed them with ``encoder``,
    and write ``dist/<subdir>/<slug>.vec.json``. Returns ``"ok"`` (wrote fresh
    vectors), ``"fresh"`` (content hash + model unchanged, skipped the encode) or
    ``"no-page"`` (overlay exists but the page isn't rendered yet).

    ``encoder`` is any object exposing ``encode_passages(list[str]) -> vecs`` and a
    ``query_prefix`` attribute (onnx_embed.Encoder). Injecting it keeps build.py free
    of the onnxruntime dependency while making this the SINGLE embed-one-page
    implementation shared by embed-service.py (runtime) and embed-rcp.py (offline
    pre-bake), so their vectors can never disagree. Staleness is the content hash
    baked into the existing .vec.json (see read_vec_meta); a no-op re-crawl that
    rewrote identical bytes hashes the same and is skipped (mtime bumped so a
    mtime-gated sweep stops re-queuing it).

    ``quant`` is the served passage quantisation (VEC_QUANTS), baked into the payload
    and part of the staleness gate: changing it re-embeds the catalog, because the
    reader decodes by what the file claims and int8 bytes read as packed bits are noise.

    ``stats`` is an optional out-dict the caller can pass to learn how much work the
    encode actually did (for logging/throughput): on the ``"ok"`` path it is filled
    with ``chunks`` (sections encoded) and ``chars`` (total characters fed to the
    encoder). Left untouched on the skip paths (nothing was encoded).

    ``page`` the already-resolved rendered page, for a caller that resolved a whole lane
    with ONE ``dist_pages_index`` scan; omitted, it is looked up with
    ``dist_page_for``, which globs the directory per call."""
    if page is None:
        page = dist_page_for(cis, subdir)
    if page is None:
        return "no-page"
    vec = vec_path_for(page)
    src_hash = raw_hash(raw)
    if not force:
        if vec_is_current(read_vec_meta(vec), src_hash, model, encoder.dim, quant):
            # Current vectors from before chunk locations existed get them now, no
            # encode (vec_add_locations rewrites the file, which also dates it).
            if not vec_add_locations(vec, raw, cis):
                touch_served(vec)
            return "fresh"
    chunks = section_chunks(raw, cis, located=True)
    # Even with no searchable sections, persist an empty payload carrying src_hash so
    # the hash gate marks it fresh and we don't re-embed it on every pass.
    texts = [c[2] for c in chunks]
    vecs = encoder.encode_passages(texts) if texts else []
    payload = vec_payload(chunks, vecs, model, encoder.query_prefix, src_hash,
                          quant=quant)
    write_vec_json(vec, payload)
    if stats is not None:
        stats["chunks"] = len(texts)
        stats["chars"] = sum(len(t) for t in texts)
    return "ok"


# --- per-record rendering, run in a worker process pool ---------------------
_NAMES: dict[str, str] = {}
_TPL = ""
_XREF: dict[str, tuple[str, str, str]] = {}
_SUBSTANCES: dict[str, str] = {}


def _init_worker(
    names: dict[str, str],
    tpl: str,
    xref: dict[str, tuple[str, str, str]] | None = None,
    substances: dict[str, str] | None = None,
) -> None:
    global _NAMES, _TPL, _XREF, _SUBSTANCES
    _NAMES, _TPL, _XREF = names, tpl, xref or {}
    _SUBSTANCES = substances or {}


def _toc_ol_html(entries: list[TocEntry]) -> str:
    """Render nested ToC entries as a (recursively nested) <ol> of jump links."""
    lis = "".join(
        f'<li><a href="#{sec_id}">{_esc(title)}</a>'
        f'{_toc_ol_html(children) if children else ""}</li>'
        for sec_id, title, children in entries
    )
    return f"<ol>{lis}</ol>"


def _toc_html(toc: list[TocEntry]) -> str:
    """Sidebar navigation for one page: a collapsible 'Sommaire' listing the
    sections (nested to _TOC_DEPTH on RCP pages, annexe > SmPC-section on full
    /eu/ pages), plus the runtime version slot. Empty string when a document
    exposes no sections (nothing to navigate). Shared by RCP and /eu/ pages."""
    if not toc:
        return ""
    # No `open`: ships collapsed so it doesn't bury the top of the document. It
    # sits in the template's sticky .rcp-dock; src/dock.js snaps it shut after a
    # section link is tapped.
    return (
        '<details class="toc">'
        "<summary>Sommaire</summary>"
        f'<nav aria-label="Sommaire">{_toc_ol_html(toc)}</nav>'
        '<p class="ver" data-app-version></p>'
        "</details>"
    )


def _asof_html(ansm: str, asof: str) -> str:
    """Top-of-page freshness banner, built from two distinct dates:

    - ``ansm``: ANSM's own 'Mis à jour le' revision date (see _ansm_date). This
      is the headline 'à jour au' date the reader sees, because it is when the
      official text was last revised. Baked as ``data-rcp-ansm``.
    - ``asof``: OUR capture date (BASELINE_DATE for the 2022 dump, or the scrape
      ``last_fetch`` for an overlay). Shown as a small 'vérifiée par justelesRCP
      le' line and baked as ``data-rcp-asof``; app-init.js also keys the >1-year
      'notre copie' notice AND the on-demand refresh off it, so it MUST stay on
      the element even though ``ansm`` is what we headline.

    Absolute dates are baked so no-JS readers still see them; app-init.js turns
    each into a relative age client-side, keeping the page cacheable. Returns ''
    when no date is known (nothing to show). If ANSM's date is somehow missing
    the capture date becomes the headline, so the banner is never dateless."""
    if not ansm and not asof:
        return ""
    attrs = ""
    if ansm:
        attrs += f' data-rcp-ansm="{_esc(ansm)}"'
    if asof:
        attrs += f' data-rcp-asof="{_esc(asof)}"'
    head = ansm or asof
    checked = (
        f'<span class="rcp-checked">Version vérifiée par justelesRCP le '
        f"{_esc(_fr_date(asof))}.</span>"
        if ansm and asof  # only worth showing when it differs from the headline
        else ""
    )
    return (
        f'<p class="rcp-asof"{attrs}>'
        f'<span class="rcp-primary">Informations à jour au '
        f"{_esc(_fr_date(head))}.</span>{checked}</p>"
    )


def _retired_banner_html(cis: str) -> str:
    """Warn banner for an ARCHIVED (delisted) drug, injected at the very top of the
    {{ASOF}} slot on a page whose live ANSM RCP has vanished (rcp_archived(cis)).

    Honest about what the reader is looking at: the drug is no longer marketed in
    France, so the ANSM no longer publishes its RCP, and what follows is our frozen
    2022 archive copy kept for reference. It links the official ANSM fiche (which now
    shows the delisting) so the reader can confirm. Its '.rcp-retired' class is ALSO
    how app-init.js detects the archived state on load without an /api round-trip."""
    return (
        '<p class="rcp-retired" role="note">'
        "<strong>Médicament retiré.</strong> Ce médicament n'est plus commercialisé "
        "en France&nbsp;: l'ANSM ne publie plus son RCP. Le texte ci-dessous est notre "
        "copie d'archive de 2022, conservée à titre de référence et non mise à jour. "
        f'<a href="{_esc(ANSM_PAGE_URL.format(cis=cis))}" target="_blank" '
        'rel="noopener">Vérifier sur la fiche ANSM</a>.'
        "</p>"
    )


def _source_button(url: str, label: str) -> str:
    """One '.official-link' button (external link to an authoritative source)."""
    return (
        f'<a class="official-link" href="{_esc(url)}" '
        f'target="_blank" rel="noopener">{label}</a>'
    )


def _official_source_html(*buttons: str) -> str:
    """Top-of-page '.rcp-source' row of source buttons, so a reader who doubts
    our copy or spots a rendering bug can open the official one in one click. One
    button on both RCP pages (ANSM fiche) and /eu/ pages (the direct EMA PDF); the
    EMA *search* moved into the "En savoir plus" pill row. A lone '.official-link'
    is relocated by app-init.js up next to "Rafraîchir maintenant". Each arg is a
    ``_source_button`` fragment."""
    return f'<p class="rcp-source">{" ".join(buttons)}</p>'


# Salt / hydrate / connector words dropped from a COMPO substance denomination to
# get a clean search term (accent-folded compare via _FOLD_TABLE). BDPM stores the
# salt/hydrate INLINE, not just in parentheses (e.g. "AMOXICILLINE TRIHYDRATEE",
# "PAROXETINE CHLORHYDRATE HEMIHYDRATE"), which breaks LeCRAT's strict all-terms
# search (?s=): no page contains "trihydratée", so the whole query returns nothing
# even though the drug is covered. "ACIDE" is deliberately NOT here so multi-word
# acids ("ACIDE CLAVULANIQUE") stay intact; if stripping empties the term,
# _clean_substance keeps the original. (Distinct from _XREF_STOP, which also carries
# dosage-form / narrative words that must not be removed from a substance name.)
_SUBSTANCE_QUALIFIERS = frozenset("""
CHLORHYDRATE BROMHYDRATE IODHYDRATE SULFATE HEMISULFATE HYDROGENOSULFATE
PHOSPHATE HYDROGENOPHOSPHATE DIHYDROGENOPHOSPHATE ACETATE CITRATE
HYDROGENOCITRATE TARTRATE HYDROGENOTARTRATE BITARTRATE MALEATE MALATE MESILATE
MESYLATE BESILATE BESYLATE TOSILATE FUMARATE HEMIFUMARATE GLUCONATE LACTATE
NITRATE BENZOATE STEARATE OXALATE SUCCINATE HEMISUCCINATE DIPROPIONATE
PROPIONATE PIVALATE VALERATE PAMOATE EMBONATE MALONATE ASPARTATE GLUTAMATE
SACCHARINATE XINAFOATE ENANTATE DECANOATE FUROATE OROTATE CARBONATE BICARBONATE
SODIQUE POTASSIQUE CALCIQUE MAGNESIEN SODIUM POTASSIUM CALCIUM MAGNESIUM
CHLORURE BROMURE HYDROXYDE
HYDRATE HYDRATEE MONOHYDRATE MONOHYDRATEE DIHYDRATE DIHYDRATEE TRIHYDRATE
TRIHYDRATEE TETRAHYDRATE PENTAHYDRATE HEPTAHYDRATE HEMIHYDRATE SESQUIHYDRATE
ANHYDRE
DE D ET
""".split())


def _clean_substance(text: str) -> str:
    """Reduce a COMPO active-substance denomination to a clean search term: drop a
    trailing salt/qualifier in parentheses and anything after a comma, then drop any
    inline salt/hydrate/connector words (_SUBSTANCE_QUALIFIERS), collapse whitespace.
    'RANITIDINE (CHLORHYDRATE DE)' -> 'RANITIDINE'; 'AMOXICILLINE TRIHYDRATEE' ->
    'AMOXICILLINE'; 'ACIDE CLAVULANIQUE' -> 'ACIDE CLAVULANIQUE'; 'ARIPIPRAZOLE' ->
    'ARIPIPRAZOLE'. Keeps the original tokens if stripping would empty the term (so
    a substance that IS a salt, e.g. 'SULFATE DE MAGNESIUM', is not lost)."""
    text = _stdhtml.unescape(text).split("(")[0].split(",")[0]
    tokens = text.split()
    kept = [t for t in tokens if t.translate(_FOLD_TABLE) not in _SUBSTANCE_QUALIFIERS]
    return " ".join(kept or tokens)


def load_substances() -> dict[str, str]:
    """CIS -> a substance search string for the external-reference links (HAS, EMA,
    Vidal), from CIS_COMPO_bdpm.txt.

    Column layout per BDPM spec: 0=Code_CIS, 3=active-substance denomination,
    6='SA' (substance active) / 'FT' (fraction thérapeutique). Only 'SA' rows are
    kept so a drug is searched on its named active substance rather than a salt
    fraction; each denomination is cleaned (_clean_substance) and distinct
    substances of a combination drug are joined with a space. Returns {} if the
    file is absent (or is a stray mount directory), so the build still runs (the
    pill row then falls back to the drug's brand root, see _ref_links_html)."""
    if not COMPO_PATH.is_file():
        return {}
    ordered: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}
    with COMPO_PATH.open(encoding="latin-1") as fh:
        for line in fh:
            parts = line.split("\t")
            if len(parts) <= 7 or parts[6].strip() != "SA":
                continue
            cis = parts[0].strip()
            sub = _clean_substance(parts[3])
            if not sub or sub.upper() in seen.setdefault(cis, set()):
                continue
            seen[cis].add(sub.upper())
            ordered.setdefault(cis, []).append(sub)
    return {cis: " ".join(subs) for cis, subs in ordered.items()}


def _ref_pill(url: str, label: str) -> str:
    """One '.ref-pill' external-reference button (opens in a new tab)."""
    return (
        f'<a class="ref-pill" href="{_esc(url)}" '
        f'target="_blank" rel="noopener">{_esc(label)}</a>'
    )


def _ref_links_html(
    cis: str, name: str, include_ema: bool = True, ansm_tabs: bool = False
) -> str:
    """Top-of-page '.rcp-more' box ("En savoir plus") wrapping a centered
    '.rcp-refs' row of external-reference pill buttons: BDPM (this drug's official
    BDPM record, keyed by CIS) first, then HAS, EMA, CRAT and Vidal full-text
    searches on the drug's active substance (falling back to its brand root when
    the composition is unknown). CRAT (lecrat.fr) is the pregnancy/breastfeeding
    reference; Vidal is last per the product intent.

    ``ansm_tabs`` (True on /rcp/ pages only) adds, right after BDPM, one pill per
    ANSM_TABS entry (Notice, Fiche info, Bon usage): the same BDPM drug page's other
    tabs, reached by a fragment anchor. Kept off /eu/ pages, whose centrally-
    authorized drugs have no such ANSM tab content.

    ``include_ema`` adds the EMA search pill. Full /eu/ pages keep it (their only
    source button is the direct PDF); bare /eu/ stubs pass False, since their own
    EMA button already points there. Reads the process-wide substance map primed by _init_worker (pool
    workers) or set in main()/the refresh service. Returns '' when there is no CIS
    to link."""
    if not cis:
        return ""
    bdpm_url = ANSM_PAGE_URL.format(cis=cis)
    pills = [_ref_pill(bdpm_url, "BDPM")]
    if ansm_tabs:
        pills += [_ref_pill(bdpm_url + frag, label) for label, frag in ANSM_TABS]
    query = _SUBSTANCES.get(cis) or _brand_root(name)
    if query:
        q = urllib.parse.quote_plus(query.lower())
        pills.append(_ref_pill(HAS_SEARCH_URL.format(q=q), "HAS"))
        if include_ema:
            pills.append(_ref_pill(EMA_REF_URL.format(q=q), "EMA"))
        pills.append(_ref_pill(CRAT_SEARCH_URL.format(q=q), "CRAT"))
        pills.append(_ref_pill(VIDAL_SEARCH_URL.format(q=q), "Vidal"))
    return (
        '<section class="rcp-more">'
        '<p class="rcp-more-title">En savoir plus</p>'
        f'<p class="rcp-refs">{"".join(pills)}</p>'
        "</section>"
    )


# A page whose render RAISES is reported and its previous output kept, never just
# dropped: a dropped row used to fall out of the index, so the prune step deleted the
# last good page (one malformed overlay = a 404). Past this share of failures the
# build aborts before pruning anything, since that smells like a code bug, not data.
_RENDER_FAIL_MAX_RATIO = 0.01
_RENDER_FAIL_MIN = 10


def _render_guarded(fn, cis: str, *args) -> dict:
    """``fn(*args)``, or ``{"cis", "error"}`` if it raises (pool workers must not
    abort the whole build on one bad page)."""
    try:
        return fn(*args)
    except Exception as exc:  # malformed markup, a converter edge case, ...
        return {"cis": cis, "error": repr(exc)[:200]}


def _keep_failed(cis: str, prev_all: dict, served_dir: Path) -> dict | None:
    """The previous manifest record of a CIS whose render failed, if its page is
    still served, with ``h`` blanked so the next build retries it. None when there
    is nothing to keep (never rendered, or the page is gone)."""
    rec = prev_all.get(cis)
    if not rec or not br_path(served_dir / f"{rec['slug']}.html").exists():
        return None
    return {**rec, "h": ""}


def _check_render_failures(failures: list[dict], total: int, label: str) -> None:
    """Report failed renders (first 5); abort when they exceed the tolerated share."""
    if not failures:
        return
    print(f"  {len(failures)} {label} page(s) failed to render (previous page kept):")
    for f in failures[:5]:
        print(f"    {f['cis']}: {f['error']}")
    if len(failures) > max(_RENDER_FAIL_MIN, total * _RENDER_FAIL_MAX_RATIO):
        raise SystemExit(
            f"aborting: {len(failures)}/{total} {label} renders failed, likely a code "
            "bug; nothing pruned and the build manifest left unchanged"
        )


def _fill_page(tpl: str, *, title: str, description: str, head_extra: str,
               breadcrumb: str, cis: str, toc: str, asof: str, content: str,
               xref: str, more_bottom: str) -> str:
    """Fill every slot of the shared drug-page template (``src/rcp.html``).

    The ONE place the /rcp/ page (render_record), the full /eu/ page
    (render_eu_page) and the /eu/ stub (render_eu_stub) are assembled, so a slot
    added to the template is a required keyword here and none of the three can
    forget it. ``title``, ``description`` and ``cis`` are plain text (escaped
    here); every other value is ready-made HTML. Slots are replaced in a fixed
    order, one ``str.replace`` each (all occurrences: ``{{TITLE}}`` and ``{{CIS}}``
    appear twice in the template)."""
    return (
        tpl.replace("{{TITLE}}", _esc(title))
        .replace("{{DESCRIPTION}}", _esc(description))
        .replace("{{HEADEXTRA}}", head_extra)
        .replace("{{BREADCRUMB}}", breadcrumb)
        .replace("{{CIS}}", _esc(cis))
        .replace("{{TOC}}", toc)
        .replace("{{ASOF}}", asof)
        .replace("{{CONTENT}}", content)
        .replace("{{XREF}}", xref)
        .replace("{{MORE_BOTTOM}}", more_bottom)
    )


def render_record(item: tuple[str, str, str]) -> dict[str, str]:
    """Clean one RCP, write its page (stored as .br), return its index row, or
    ``{"cis", "error"}`` when the render raised (see ``_render_guarded``)."""
    return _render_guarded(_render_record, item[0], item)


def _render_record(item: tuple[str, str, str]) -> dict[str, str]:
    cis, raw, asof = item
    denom, cleaned, toc, xref_links = clean_rcp(raw, cis, _XREF)
    name = _NAMES.get(cis) or denom or f"RCP {cis}"
    slug = f"{cis}-{slugify(name)}"
    path = f"/rcp/{slug}"
    description = _rcp_description(name, cis)
    ansm = _ansm_date(cleaned)  # official revision date, reused by the banner + JSON-LD
    letter = _first_letter(name)
    crumb_nav, crumb_ld = _breadcrumb([
        ("Accueil", "/"),
        ("Médicaments A-Z", "/browse/"),
        (letter, f"/browse/{_letter_key(letter)}"),
        (name, path),
    ])
    head_extra = (
        _canonical_link(path)
        + _social_meta(f"{name} - RCP", description, path)
        + _jsonld(_drug_jsonld(name, cis, description, path, reviewed=ansm))
        + _jsonld(crumb_ld)
    )
    # ansm_tabs=True: /rcp/ pages also get the BDPM Notice / Fiche info / Bon usage
    # tab pills (the same official page's other tabs); reused top + bottom of page.
    refs = _ref_links_html(cis, name, ansm_tabs=True)
    # A zero-byte ANSM overlay means the drug was delisted (see rcp_archived): we
    # keep serving the 2022 baseline text but headline it with a retired banner.
    archived = rcp_archived(cis)
    retired = _retired_banner_html(cis) if archived else ""
    page = _fill_page(
        _TPL, title=name, description=description, head_extra=head_extra,
        breadcrumb=crumb_nav, cis=cis, toc=_toc_html(toc),
        asof=(
            retired
            + _asof_html(ansm, asof)
            + _official_source_html(_source_button(
                ANSM_PAGE_URL.format(cis=cis),
                "Ouvrir la source officielle",
            ))
            + refs
        ),
        content=cleaned, xref=_xref_html(xref_links), more_bottom=refs,
    )
    write_served(DIST / "rcp" / f"{slug}.html", _externalize_images(page, "rcp").encode("utf-8"))
    # ``asof`` rides back only for the manifest (sitemap <lastmod>); main() strips it
    # before it can reach the client-downloaded search-index.json. The archived state
    # is NOT returned: main() gathers it in misses() (covering cache hits too, which
    # never call this) to tag the search row's ``ret`` flag.
    return {"cis": cis, "name": name, "slug": slug, "asof": asof}


# --- EU-authorization stub pages -------------------------------------------
# ~15% of CIS have an empty ANSM RCP; a large share of those are centrally
# authorized (EMA "procédure centralisée"), whose RCP text lives at the EMA, not
# the ANSM (e.g. ABILIFY/aripiprazole, many biologics and oncology drugs). They
# render no normal page and so were unfindable by search. build_stubs() gives
# each a lightweight /eu/ landing that (a) keeps it in search-index.json so a
# search for the brand resolves, (b) links to the official RCP on the EMA site,
# and (c) when a same-substance generic actually renders here, links to it. Stubs
# are noindex, kept out of /browse, and kept out of the RCP cross-link graph (own
# /eu/ path, so page_cis_from_dist's dist/rcp glob never picks them up). NO EMA
# content is fetched at build: the EMA link is the exact product-information PDF
# that scrape-rcp.py harvested off the ANSM page (or a sibling's, see resolve_eu),
# else a search URL by brand name (never a constructed deep link that could 404).
# A CIS whose group has a data/eu overlay is rendered as a FULL converted page
# instead (render_eu_page).
_EU_NUM_RE = re.compile(r"EU/\d/\d{2}/\d+")
_EMA_SEARCH = "https://www.ema.europa.eu/en/medicines?search_api_fulltext="


def _brand_root(name: str) -> str:
    """Leading brand words of a drug name, up to the first token containing a digit.

    'ABILIFY MAINTENA 300 mg, poudre...' -> 'ABILIFY MAINTENA'; 'ABILIFY 10 mg,
    comprimé' -> 'ABILIFY'. Used as the EMA search query so the link targets the
    product family, not one strength. Falls back to the full name when it opens
    with a number (e.g. '5-FLUOROURACILE ...')."""
    words: list[str] = []
    for tok in name.replace(",", " ").split():
        if any(ch.isdigit() for ch in tok):
            break
        words.append(tok)
    return " ".join(words) or name


def _ema_search_url(name: str) -> str:
    """EMA medicines-search URL for a drug's brand root. In a browser it filters
    the EMA medicine finder to the product; with JS off it still lands on the
    valid finder page. A search (not a constructed EPAR deep link) so it can never
    404, and it fetches nothing from the EMA at build time."""
    return _EMA_SEARCH + urllib.parse.quote_plus(_brand_root(name))


def _is_central_proc(row: list[str]) -> bool:
    """True if a CIS_bdpm row's procedure cell marks an EMA *centralised*
    authorization. Accent-folded so 'Procédure centralisée' matches, and
    explicitly rejects a *decentralised* procedure: 'décentralisée' folds to
    'decentralisee', whose substring 'centralis' would otherwise misclassify a
    purely national (MRP/DCP) generic (e.g. every 'ABACAVIR ARROW ... Procédure
    décentralisée') as centrally-authorized, giving it a spurious /eu/ page."""
    for c in row:
        folded = bdpm.fold_ascii(c).lower()
        if "centralis" in folded and "decentralis" not in folded:
            return True
    return False


def load_cap_meta() -> dict[str, tuple[str, str, str]]:
    """CIS -> (name, eu_number, holder) for centrally-authorized products.

    A row qualifies when it carries an EU/x/xx/xxx marketing-authorization number
    or its procedure column says 'centralisée' (NOT 'décentralisée', a national
    procedure that merely shares the 'centralis' substring; see _is_central_proc).
    eu_number/holder are '' when absent (holder is the field right after the EU
    number). Returns {} when CIS_bdpm.txt is missing. Parses the same latin-1 TSV
    as load_names but is kept separate so load_names' contract (also used by the
    refresh service) is untouched."""
    if not BDPM_PATH.is_file():
        return {}
    meta: dict[str, tuple[str, str, str]] = {}
    with BDPM_PATH.open(encoding="latin-1") as fh:
        for row in csv.reader(fh, delimiter="\t"):
            if len(row) < 2 or not row[0].strip():
                continue
            m = _EU_NUM_RE.search("\t".join(row))
            if not (m or _is_central_proc(row)):
                continue
            eu = m.group(0) if m else ""
            holder = ""
            if m:
                for i, c in enumerate(row):
                    if _EU_NUM_RE.search(c) and i + 1 < len(row):
                        holder = row[i + 1].strip()
                        break
            meta[row[0].strip()] = (row[1].strip(), eu, holder)
    return meta


def _auth_key(name: str, eu: str) -> str:
    """Group key uniting every presentation of ONE centrally-authorized product.

    A product's EU marketing-authorization number (e.g. 'EU/1/13/882') is shared by
    all its strengths/pack sizes (the CIS_bdpm column carries the product-level
    number, not a per-presentation suffix), so it groups them exactly; when a
    'centralisée' row carries no EU number we fall back to the brand root. All
    presentations of a product point at the SAME EMA product-information PDF, so one
    harvested link + one converted overlay serves the whole group (see resolve_eu)."""
    return eu or _brand_root(name)


def auth_groups(cap: dict[str, tuple[str, str, str]]) -> dict[str, list[str]]:
    """Authorization key -> sorted member CIS, from load_cap_meta()'s output.

    Members share one EMA PDF/overlay (see _auth_key), so a presentation with no
    overlay of its own can borrow a sibling's. Sorted for deterministic borrowing
    (keeps the incremental cache stable across runs)."""
    groups: dict[str, list[str]] = {}
    for cis, (name, eu, _holder) in cap.items():
        groups.setdefault(_auth_key(name, eu), []).append(cis)
    for members in groups.values():
        members.sort()
    return groups


def _stub_content(
    name: str, eu: str, holder: str, generic: str | None, ema_pdf: str = ""
) -> str:
    """Body HTML for one /eu/ stub (fills the RCP template's {{CONTENT}} slot).

    When ``ema_pdf`` is set (the real EMA product-information PDF href the
    scraper harvested from this drug's ANSM page), the "official RCP" button
    links straight to that document; otherwise it falls back to an EMA brand
    search (never 404s, fetches nothing at build time)."""
    out = [
        # The drug/presentation name header is emitted by the page template
        # ({{TITLE}}), shared with RCP + full /eu/ pages, so it is not repeated here.
        '<div class="rcp-stub">',
        '<p class="stub-lead">Ce médicament bénéficie d\'une autorisation de mise '
        "sur le marché (AMM) <strong>européenne centralisée</strong>. Son résumé "
        "des caractéristiques du produit (RCP) n'est pas publié par l'ANSM, mais "
        "par l'Agence européenne des médicaments (EMA).</p>",
    ]
    meta = _eu_meta_html(eu, holder)
    if meta:
        out.append(meta)
    if ema_pdf:
        href, label = ema_pdf, "Consulter le RCP officiel (PDF) sur le site de l'EMA →"
    else:
        href, label = _ema_search_url(name), "Consulter le RCP officiel sur le site de l'EMA →"
    out.append(
        '<p class="stub-actions"><a class="stub-ema" href="'
        f'{_esc(href)}" target="_blank" rel="noopener">{label}</a></p>'
    )
    if generic:
        q = urllib.parse.quote_plus(generic)
        out.append(
            '<p class="stub-generics">Génériques à base de '
            f"<strong>{_esc(generic.capitalize())}</strong> disponibles sur ce "
            f'site : <a href="/?q={q}">voir les résultats</a>.</p>'
        )
    out.append(
        '<p class="stub-note">Cette page existe pour que ce médicament reste '
        "trouvable ici ; le texte réglementaire complet reste sur le site de "
        "l'EMA.</p></div>"
    )
    return "".join(out)


_EU_DATE_RE = re.compile(r'data-ema-date="([^"]*)"')
_EU_FETCHED_RE = re.compile(r'data-ema-fetched="([^"]*)"')
_EU_PDF_RE = re.compile(r'data-ema-pdf="([^"]*)"')


def _eu_date(overlay_html: str) -> str:
    """The PDF's ModDate scrape-ema.py baked onto the EMA overlay wrapper: when the
    EMA last revised the official text. Headlined as the page's 'à jour au …' date
    (the analog of an ANSM RCP's revision date)."""
    m = _EU_DATE_RE.search(overlay_html)
    return m.group(1) if m else ""


def _eu_fetched(overlay_html: str) -> str:
    """OUR capture date (this scrape's date) baked onto the overlay wrapper. Used as
    ``data-rcp-asof`` (the 'vérifiée par justelesRCP le …' line) and the on-demand
    refresh key: it advances on every re-fetch, so a refresh is detectable even when
    the ModDate is unchanged. "" for an overlay seeded before this feature (the
    caller then falls back to the ModDate)."""
    m = _EU_FETCHED_RE.search(overlay_html)
    return m.group(1) if m else ""


def _eu_asof(overlay_html: str) -> str:
    """The overlay's capture date, falling back to the ModDate for an overlay seeded
    before _eu_fetched existed: the date a full /eu/ page's freshness is keyed on
    (data-rcp-asof, the manifest's asof, the freshest-sibling pick)."""
    return _eu_fetched(overlay_html) or _eu_date(overlay_html)


def _eu_meta_html(eu: str, holder: str) -> str:
    """The EU authorization number + holder lines shared by the /eu/ stub and the
    full converted page, or "" when neither is known."""
    bits = []
    if eu:
        bits.append(f"N° d'AMM européenne : <strong>{_esc(eu)}</strong>")
    if holder:
        bits.append(f"Titulaire : {_esc(holder)}")
    return ('<p class="stub-meta">' + "<br>".join(bits) + "</p>") if bits else ""


def _eu_pdf(overlay_html: str) -> str:
    """The source EMA PDF URL scrape-ema.py baked onto the overlay wrapper (the
    exact doc we converted), unescaped back to a raw URL. "" if absent (an overlay
    seeded before this feature, or not on the EMA host); the caller then falls back
    to the EMA search. The host check matters: this URL is re-fetched server-side by
    the refresh service's EMA lane (SSRF) and becomes a link on the page."""
    m = _EU_PDF_RE.search(overlay_html)
    url = _stdhtml.unescape(m.group(1)) if m else ""
    return url if bdpm.is_ema_pdf_url(url) else ""


def _eu_via_archive(overlay_html: str) -> bool:
    """True when scrape-ema.py had to recover this overlay's PDF from the Internet
    Archive (the live EMA URL failed), stamped as data-ema-archive="1". Drives a
    visible note on the page. The source button still points at the real EMA PDF,
    never the archive URL (which we deliberately never expose)."""
    return 'data-ema-archive="1"' in overlay_html


def _eu_overlay_cached(cis: str, memo: dict[str, str]) -> str:
    """Read a CIS's converted EMA overlay HTML once, memoised (resolve_eu may probe
    the same sibling for several presentations of one product)."""
    if cis not in memo:
        path = _overlay_path(cis, EU_OVERLAY_DIR)
        memo[cis] = _read_overlay(path) if path is not None else ""
    return memo[cis]


def resolve_eu(cis: str, cap: dict[str, tuple[str, str, str]],
               groups: dict[str, list[str]], links: dict[str, str],
               memo: dict[str, str] | None = None) -> tuple[str, str]:
    """(overlay_html, pdf_url) for one /eu/ CIS, SHARED across its authorization group.

    All presentations of a centrally-authorized product publish one EMA PDF, so a
    presentation with no converted overlay/link of its own borrows a sibling's (see
    _auth_key/auth_groups). Preference: the CIS's own overlay + harvested link; else
    the freshest sibling overlay (ties broken by CIS, for a deterministic pick that
    doesn't churn the incremental cache) and any sibling's harvested link.
    ``overlay_html`` is "" when no group member has one yet; ``pdf_url`` is "" when
    no member has a harvested link AND no overlay bakes one. ``memo`` caches overlay
    reads across calls. Used by build_stubs (batch) and the refresh service
    (_eu_url, on-demand + crawler)."""
    memo = {} if memo is None else memo
    meta = cap.get(cis)
    key = _auth_key(meta[0], meta[1]) if meta else None
    own = _eu_overlay_cached(cis, memo)
    link = links.get(cis, "")
    if own.strip():
        return own, link or _eu_pdf(own)
    best_html, best_rank = "", None
    for sib in groups.get(key, ()):  # sorted members
        if sib == cis:
            continue
        if not link:  # borrow a harvested link even if no sibling overlay exists yet
            link = links.get(sib, "")
        html = _eu_overlay_cached(sib, memo)
        if html.strip():
            rank = (_eu_asof(html), sib)  # freshest, then CIS
            if best_rank is None or rank > best_rank:
                best_html, best_rank = html, rank
    if best_html:
        return best_html, link or _eu_pdf(best_html)
    return "", link


def _eu_pdf_url(overlay_html: str, name: str, fallback: str = "") -> str:
    """Resolve the 'consulter le PDF officiel' target for a /eu/ page: the exact
    PDF baked on the overlay, else a caller-supplied link, else the EMA brand
    search (never 404s). Shared by build_stubs (cache key) and render_eu_page."""
    return _eu_pdf(overlay_html) or fallback or _ema_search_url(name)


def _eu_toc(inner) -> list[TocEntry]:
    """ToC of an EMA overlay, from its parsed (_parse_clean'd, so subheadings already
    promoted) body: each collapsible ``<details>`` group (its ``<summary id>``), with
    the open group's (the SmPC's) headings nested beneath it to _TOC_DEPTH, keeping
    ema_pdf's ``sec-N`` ids. Mutates ``inner`` (the deeper headings get ids), so the
    caller serialises it afterwards. Same nested shape as an RCP page's _build_toc."""
    groups: list[TocEntry] = []
    for det in inner.iter("details"):
        summ = det.find("summary")
        if summ is None or not summ.get("id"):
            continue
        subs: list[TocEntry] = []
        if det.get("open") is not None:  # only the open group (SmPC) lists sections
            subs = _build_toc(det, keep_ids=True, sub_prefix=f"{summ.get('id')}-")
        groups.append((summ.get("id"), summ.text_content().strip(), subs))
    return groups


def _eu_prepare(overlay_html: str) -> tuple[str, list[TocEntry]]:
    """(body html, toc) of an EMA overlay: parsed through _parse_clean (the same tree
    section_chunks segments, subheadings promoted) with the ToC ids applied."""
    inner = _inner_of(_parse_clean(overlay_html))
    # An overlay whose headings ema_pdf could not number (they were promoted by
    # _promote_numbered_titles) and that sit in a CLOSED group got no id from _eu_toc,
    # while section_chunks numbered them: every search hit on those 7 pages (of 2244)
    # pointed at a heading the page did not have.
    _ensure_sec_ids(inner)
    toc = _eu_toc(inner)
    return lxml_html.tostring(inner, encoding="unicode"), toc


def _eu_full_content(name: str, eu: str, holder: str, overlay_html: str) -> str:
    """Body of a full /eu/ page: a short EU-authorization lead + EU number/holder,
    then the converted EMA document. The drug/presentation name header is emitted by
    the page template ({{TITLE}}), shared with RCP + stub pages, so it is not
    repeated here. The direct-PDF source button, freshness banner and "En savoir plus"
    pills are placed in the {{ASOF}} slot by render_eu_page (same as RCP pages)."""
    meta = _eu_meta_html(eu, holder)
    lead = (
        '<p class="stub-lead">Ce médicament bénéficie d\'une autorisation de mise '
        "sur le marché <strong>européenne centralisée</strong>. Le texte ci-dessous "
        "est le résumé des caractéristiques du produit (et sa notice) publié par "
        "l'Agence européenne des médicaments (EMA), converti par justelesRCP depuis "
        "le PDF officiel. En cas de doute, reportez-vous au PDF ci-dessus.</p>"
    )
    # When the PDF was recovered from the Internet Archive (the live EMA was down at
    # capture time), tell the reader. We surface the fact, not the archive URL.
    archive_note = (
        '<p class="stub-lead rcp-archive-note">Ce texte a été récupéré via une '
        "archive web (Internet Archive) car le PDF n'était pas accessible sur le "
        "site de l'EMA au moment de la capture. Reportez-vous au PDF officiel de "
        "l'EMA ci-dessus pour la version en vigueur.</p>"
    ) if _eu_via_archive(overlay_html) else ""
    return f'<div class="rcp-eu">{lead}{meta}{archive_note}</div>{overlay_html}'


# --- page figures: one shared file per distinct image -----------------------
# Overlays carry their figures as base64 data: URIs, which keeps each overlay
# self-contained: ema_pdf.convert embeds the EMA PDF's figures, and scrape-rcp.py
# inlines the images an ANSM page links (scrape.inline_images). Served that way,
# though, the figures were ~70% of every /eu/ page, stored once per sibling
# presentation (every strength/pack of a product shares one SmPC, hence the same
# figures) and again in each precompressed copy, where they barely shrink: 1.4 GB of
# figures for 0.45 GB of distinct images. So the renderers write each one to
# dist/<rcp|eu>/img/ under a hash of its bytes, which dedupes siblings for free, and
# the page links it. The overlay stays unchanged.
IMG_LANES = ("rcp", "eu")
_DATA_IMG_RE = re.compile(r'src="data:image/(png|jpeg|gif);base64,([A-Za-z0-9+/=]+)"')
_IMG_REF_RE = re.compile(r'/(?:rcp|eu)/img/([0-9a-f]{20}\.(?:png|jpg|gif))"')


def img_dir(lane: str) -> Path:
    """Where the figures of one page lane ("rcp" or "eu") are served from."""
    return DIST / lane / "img"


def _externalize_images(page: str, lane: str) -> str:
    """Swap every base64 figure in a ``lane`` page for a link to its file in
    img_dir(lane), writing the file when it is new. Content-addressed, so concurrent
    render workers writing the same figure write the same bytes (the temp name is
    per process, and the rename is atomic). Not precompressed: PNG/JPEG/GIF already are."""
    d = img_dir(lane)

    def _one(m: re.Match) -> str:
        data = base64.b64decode(m[2])
        name = f"{hashlib.sha256(data).hexdigest()[:20]}.{'jpg' if m[1] == 'jpeg' else m[1]}"
        out = d / name
        try:
            # Reused figure: bump its date so a concurrent build's prune (which
            # spares figures newer than its start) cannot delete it before the
            # page linking it is written.
            os.utime(out)
        except FileNotFoundError:
            d.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(f"{name}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            tmp.replace(out)
        return f'src="/{lane}/img/{name}" loading="lazy"'
    return _DATA_IMG_RE.sub(_one, page)


def _prune_images(lane: str, since: float) -> int:
    """Delete the figures in img_dir(lane) that no page of that lane links any more
    (a product whose text changed its figures, a page dropped from the build). Scans
    the pages themselves rather than a manifest, so a figure written by the refresh
    service for a page re-rendered on the server counts as used too. Only figures
    last modified BEFORE ``since`` (the build's start) are candidates: the refresh
    service writes a page's figures first and the page itself last, so a figure it
    wrote during the build may not be linked by any page YET when the pages are
    scanned. Returns the count removed."""
    d = img_dir(lane)
    if not d.is_dir():
        return 0
    used: set[str] = set()
    for page in served_pages(d.parent):
        used.update(_IMG_REF_RE.findall((read_served(page) or b"").decode("utf-8")))
    removed = 0
    for img in d.iterdir():
        if img.name in used:
            continue
        try:
            if img.stat().st_mtime >= since:
                continue
            img.unlink()
        except FileNotFoundError:
            continue
        removed += 1
    return removed


def render_eu_page(cis: str, overlay_html: str, meta: tuple[str, str, str] | None,
                   page_tpl: str, pdf_fallback: str = "") -> dict | None:
    """Render ONE full /eu/ page from its converted EMA overlay + cap meta.

    The single-page counterpart of render_record for the /eu/ side, reused by BOTH
    build_stubs (batch) and the refresh service (on-demand, after re-fetching one
    EMA PDF). Writes dist/eu/<slug>.html (+ .br) and returns the index row, or
    None if the overlay is empty / the CIS has no cap meta. The freshness banner
    mirrors an ANSM page: the PDF's ModDate is the 'à jour au' headline
    (data-rcp-ansm) and our fetch date the 'vérifiée le' line + refresh key
    (data-rcp-asof, so the on-demand button lights up and detects the update)."""
    if not meta or not overlay_html.strip():
        return None
    name, eu, holder = meta
    slug = f"{cis}-{slugify(name)}"
    pdf_url = _eu_pdf_url(overlay_html, name, pdf_fallback)
    # The EMA *search* now rides in the "En savoir plus" pill row (include_ema=True),
    # like an ANSM page's EMA pill, so the only remaining source button is the direct
    # PDF: as a LONE .official-link it gets relocated by app-init.js up next to the
    # "Rafraîchir maintenant" button (same pairing as /rcp/ pages), instead of sitting
    # in its own .rcp-source row.
    refs = _ref_links_html(cis, name, include_ema=True)  # top ({{ASOF}}) + bottom ({{MORE_BOTTOM}})
    asof = _asof_html(_eu_date(overlay_html), _eu_asof(overlay_html)) \
        + _official_source_html(
            # Same label as an /rcp/ page: an EMA page IS an RCP, just sourced at the
            # EMA, so its source button reads identically (the target is the direct PDF).
            _source_button(pdf_url, "Ouvrir la source officielle"),
        ) \
        + refs
    path = f"/eu/{slug}"
    description = _eu_description(name, full=True)
    # A full /eu/ page carries the real converted EMA SmPC/notice, so it IS indexable
    # (unlike the bare stub below, which only points out and stays noindex). These are
    # high-intent pages for EMA-only drugs (ABILIFY etc.).
    crumb_nav, crumb_ld = _breadcrumb([("Accueil", "/"), (name, path)])
    head_extra = (
        _canonical_link(path)
        + _social_meta(f"{name} - RCP", description, path)
        + _jsonld(_drug_jsonld(
            name, cis, description, path,
            reviewed=_eu_date(overlay_html), manufacturer=holder,
        ))
        + _jsonld(crumb_ld)
    )
    body, toc = _eu_prepare(overlay_html)
    page = _fill_page(
        page_tpl, title=name, description=description, head_extra=head_extra,
        breadcrumb=crumb_nav, cis=cis, toc=_toc_html(toc), asof=asof,
        content=_eu_full_content(name, eu, holder, body), xref="", more_bottom=refs,
    )
    out = DIST / "eu" / f"{slug}.html"
    write_served(out, _externalize_images(page, "eu").encode("utf-8"))
    return {"cis": cis, "name": name, "slug": slug, "eu": 1}


def render_eu_stub(cis: str, name: str, content: str, page_tpl: str) -> None:
    """Render ONE lightweight /eu/ stub (the drug has no converted EMA text yet, so
    the page only points out): the stub counterpart of render_eu_page. ``content``
    is the stub body from ``_stub_content``. Writes dist/eu/<slug>.html (as .br)."""
    slug = f"{cis}-{slugify(name)}"
    page = _fill_page(
        page_tpl, title=name, description=_eu_description(name, full=False),
        # A bare stub is thin (just a pointer out), so it stays noindex; it still
        # carries a self-canonical (so any inbound link resolves to one URL) +
        # social tags (so a shared stub link still unfurls).
        head_extra=(
            _canonical_link(f"/eu/{slug}")
            + _social_meta(
                f"{name} - RCP", _eu_description(name, full=False), f"/eu/{slug}",
            )
            + '<meta name="robots" content="noindex">'
        ),
        # Visible fil d'Ariane for consistency with RCP/full-eu pages; no
        # BreadcrumbList JSON-LD (the stub is noindex, so structured data on it
        # would go unused).
        breadcrumb=_breadcrumb([("Accueil", "/"), (name, f"/eu/{slug}")])[0],
        cis=cis, toc="", asof=_ref_links_html(cis, name, include_ema=False),
        content=content, xref="",
        more_bottom="",  # stub is thin; no bottom duplicate
    )
    write_served(DIST / "eu" / f"{slug}.html", page.encode("utf-8"))


# --- /eu/ page rendering pool ------------------------------------------------
# build_stubs parallelizes exactly like the RCP stage (render_record): the /eu/
# set is ~2.3k pages and a full converted SmPC page is brotli-heavy, so a serial
# loop was the build's slowest stage once a batch of EMA overlays lands (each ~a
# few seconds). These module-level globals are primed per worker by
# _init_stub_worker (read-only, pickled once at pool start; that includes the
# substance map behind the "En savoir plus" pills, which a fork-free start method
# such as spawn/forkserver would otherwise leave EMPTY); _render_stub does the
# pure per-CIS work, byte-for-byte what the old inline loop did.
_EU_CAP: dict[str, tuple[str, str, str]] = {}
_EU_LINKS: dict[str, str] = {}
_EU_GROUPS: dict[str, list[str]] = {}
_EU_PAGE_TOKENS: set[str] = set()
_EU_COMPO: dict[str, set[str]] = {}
_EU_TPL = ""
_EU_PREV: dict = {}
_EU_MEMO: dict[str, str] = {}


def _init_stub_worker(cap, ema_links, groups, page_tokens, compo, tpl, prev_records,
                      substances=None) -> None:
    global _EU_CAP, _EU_LINKS, _EU_GROUPS, _EU_PAGE_TOKENS, _EU_COMPO, _EU_TPL, _EU_PREV, _EU_MEMO
    global _SUBSTANCES
    _SUBSTANCES = substances or {}
    _EU_CAP, _EU_LINKS, _EU_GROUPS = cap, ema_links, groups
    _EU_PAGE_TOKENS, _EU_COMPO, _EU_TPL, _EU_PREV = page_tokens, compo, tpl, prev_records
    _EU_MEMO = {}  # per-worker overlay-read memo (a group's siblings in one worker share it)


def _render_stub(cis: str) -> dict:
    """Worker: (re)render one /eu/ page (full converted SmPC or lightweight stub),
    or reuse its cached output, returning the manifest/index facts for the main
    process to collect, or ``{"cis", "error"}`` when the render raised."""
    return _render_guarded(_render_stub_unguarded, cis, cis)


def _render_stub_unguarded(cis: str) -> dict:
    name, eu, holder = _EU_CAP[cis]
    slug = f"{cis}-{slugify(name)}"
    out = DIST / "eu" / f"{slug}.html"
    # If this drug's EMA PDF has been fetched + converted (its own overlay OR a
    # sibling presentation's, since they share one PDF), render the full converted
    # SmPC/notice on-site (render_eu_page); otherwise a lightweight stub that only
    # points out. resolve_eu also yields the best PDF link (own, else a sibling's)
    # so even a stub points at the real doc, not a search.
    overlay, link = resolve_eu(cis, _EU_CAP, _EU_GROUPS, _EU_LINKS, _EU_MEMO)
    full = bool(overlay.strip())
    if full:
        # The whole converted doc drives the output, so the cache key is the overlay
        # itself (a re-scrape changes it) plus the metadata rendered around it. The
        # "full" tag busts the cache if a page flips stub<->full. pdf_url is resolved
        # the SAME way render_eu_page does, so key and rendered page stay in step.
        pdf_url = _eu_pdf_url(overlay, name, link)
        h = hashlib.sha256(
            "\x00".join(("full", overlay, name, eu, holder, pdf_url)).encode("utf-8")
        ).hexdigest()
    else:
        # Lightweight stub: no EMA text on-site yet, just a pointer out, plus a
        # same-substance generic link when one actually renders here. Intersect the
        # stub's active-substance tokens (COMPO col 3) with tokens present in real
        # page names, dropping salts/short words.
        hits = {
            t for t in _EU_COMPO.get(cis, set())
            if len(t) >= _XREF_MIN_LEN and t not in _XREF_STOP
        } & _EU_PAGE_TOKENS
        # Longest token, breaking ties alphabetically. The alphabetical tiebreak is
        # load-bearing: `hits` is a set whose iteration order varies between runs
        # (hash randomization), so max(..., key=len) alone would pick a different
        # term on ties each build, churning the incremental cache.
        generic = max(hits, key=lambda t: (len(t), t)).lower() if hits else None
        content = _stub_content(name, eu, holder, generic, link)
        h = hashlib.sha256(("stub\x00" + content).encode("utf-8")).hexdigest()

    prev = _EU_PREV.get(cis)
    reused = bool(
        prev and prev.get("h") == h and br_path(out).exists()
    )
    if not reused and full:
        render_eu_page(cis, overlay, (name, eu, holder), _EU_TPL, link)
    elif not reused:
        render_eu_stub(cis, name, content, _EU_TPL)
    return {
        "cis": cis, "name": name, "slug": slug, "full": full, "reused": reused, "h": h,
        "asof": _eu_asof(overlay) if full else "",
    }


def build_stubs(
    real_index: list[dict[str, str]], page_tpl: str, prev_records: dict,
    prev_all: dict,
) -> tuple[list[dict], dict, int, int]:
    """Render /eu/ landing pages for centrally-authorized, page-less drugs.

    Returns (stub_index, stub_records, reused, rendered). stub_index rows carry
    eu=1 so search.js routes them to /eu/ and write_browse can exclude them;
    stub_records feed the SAME incremental manifest as real pages (stub CIS never
    collide with RCP CIS: one has an empty RCP, the other does not). Reuses a
    cached output when its content hash is unchanged, exactly like render_record.
    The content hash omits the template/code, which the global key already
    guards. ``prev_all`` is the previous manifest regardless of the global key, so
    a page whose render fails keeps its previous output (``_keep_failed``)."""
    cap = load_cap_meta()
    # Direct EMA PDF links harvested by the scraper (CIS -> url); a presentation
    # whose CIS (or a sibling's, see below) is present links straight at the doc,
    # others fall back to the EMA search.
    ema_links = _load_ema_links()
    # Authorization groups: every strength/pack of one centrally-authorized product
    # shares ONE EMA PDF, so a presentation with no overlay/link of its own borrows a
    # sibling's (resolve_eu). This is what makes e.g. ABILIFY MAINTENA 300 mg render
    # the same full converted page as 400 mg the moment either sibling is scraped,
    # instead of staying a bare stub. The overlay-read memo is per render worker
    # (_init_stub_worker), so siblings landing in one worker still share a read.
    groups = auth_groups(cap)
    eu_dir = DIST / "eu"
    # Figures newer than this are never pruned (see _prune_images).
    started = time.time()

    def _prune(keep: set[str]) -> None:
        _prune_pages(eu_dir, keep)
        _prune_images("eu", since=started)

    if not cap:  # no BDPM file: build nothing, sweep away any prior stubs
        _prune(set())
        return [], {}, 0, 0

    rendered_cis = {e["cis"] for e in real_index}
    stub_cis = [c for c in cap if c not in rendered_cis]
    # A generics link is offered ONLY when a same-substance drug actually renders
    # here: intersect each stub's active-substance tokens (COMPO col 3, reusing
    # bdpm) with tokens present in real page names, dropping salts/short words.
    page_tokens: set[str] = set()
    for e in real_index:
        page_tokens |= bdpm.tokens(e["name"])
    compo = bdpm.column_tokens(COMPO_PATH, 0, 3, keep=set(stub_cis))

    eu_dir.mkdir(parents=True, exist_ok=True)
    stub_index: list[dict] = []
    stub_records: dict = {}
    failures: list[dict] = []
    reused = 0
    # Parallel render, mirroring the RCP stage (render_record): the /eu/ set is
    # ~2.3k pages and a full converted SmPC page is brotli-heavy, so a serial loop
    # was the build's slowest stage once a batch of EMA overlays lands (each ~a few
    # seconds). The pure per-CIS body is _render_stub; here we just collect results.
    # tqdm/Pool lazily (build_stubs runs only in a full build via main(), never in
    # the refresh/embed containers). One bar over all pages (total known up front),
    # advanced as each worker returns; a full page is heavier than a stub, so the
    # rate dips when a freshly-scraped batch flips stub -> full. imap_unordered
    # returns out of order, but the final search-index.json is re-sorted by CIS.
    from tqdm import tqdm
    workers = max(1, (os.cpu_count() or 2) - 1)
    with tqdm(total=len(stub_cis), desc="  rendering /eu/ pages", unit="page") as pbar, \
            Pool(workers, initializer=_init_stub_worker,
                 initargs=(cap, ema_links, groups, page_tokens, compo, page_tpl,
                           prev_records, _SUBSTANCES)) as pool:
        for r in pool.imap_unordered(_render_stub, stub_cis, chunksize=8):
            pbar.update(1)
            if "error" in r:
                failures.append(r)
                kept = _keep_failed(r["cis"], prev_all, eu_dir)
                if kept:
                    stub_index.append({"cis": r["cis"], "name": kept["name"],
                                       "slug": kept["slug"], "eu": 1})
                    stub_records[r["cis"]] = kept
                continue
            stub_index.append({"cis": r["cis"], "name": r["name"], "slug": r["slug"], "eu": 1})
            # ``full`` (indexable full /eu/ page vs noindex stub) + ``asof`` (the EMA
            # capture date) live only in the manifest, for write_sitemap: a full page
            # is listed with its lastmod, a bare stub is excluded. Kept off stub_index
            # so the client-downloaded search-index.json stays lean.
            stub_records[r["cis"]] = {
                "h": r["h"], "name": r["name"], "slug": r["slug"], "eu": 1,
                "full": r["full"], "asof": r["asof"],
            }
            if r["reused"]:
                reused += 1

    _check_render_failures(failures, len(stub_cis), "/eu/")
    _prune({e["slug"] for e in stub_index})
    return stub_index, stub_records, reused, len(stub_cis) - reused


def _render_rcp_stage(names: dict[str, str], xref: dict, page_tpl: str,
                      present: set[str], scrape_dates: dict[str, str],
                      prev_records: dict, prev_all: dict):
    """Render (or reuse from the incremental cache) every /rcp/ page, fanned out
    over a Pool. Returns ``(index, new_records, archived_cis, reused,
    skipped_empty)``: the search-index rows, the manifest records, the delisted
    CIS (for the [RETIRÉ] tag), and the cache-hit / empty-CIS counts for the
    final report. Raises via _check_render_failures if too many renders fail."""
    index: list[dict[str, str]] = []
    new_records: dict[str, dict[str, str]] = {}
    miss_hashes: dict[str, str] = {}  # cis -> record hash for pages we (re)render
    archived_cis: set[str] = set()  # delisted drugs (zero-byte overlay) -> [RETIRÉ] tag
    failures: list[dict] = []  # renders that raised (see _check_render_failures)
    skipped_empty = 0
    reused = 0

    def records():
        """Yield (cis, raw, asof) for non-empty RCPs; count empties as a side effect.

        Thin wrapper over the module-level iter_rcp_raw(); the empties it skips are
        tallied into skipped_empty for the final report.
        """
        nonlocal skipped_empty
        stats = {"empty": 0}
        yield from iter_rcp_raw(scrape_dates, stats)
        skipped_empty += stats["empty"]

    def output_ok(slug: str) -> bool:
        """True when a slug's page still exists (stored as its .br only)."""
        page = DIST / "rcp" / f"{slug}.html"
        return br_path(page).exists()

    def misses(pbar):
        """Yield (cis, raw, asof) only for records that must be (re)rendered.

        Cache hits are appended straight to the index here (no parsing, no
        compression) as the pool pulls this generator, keeping memory streaming.
        Each hit still advances the shared progress bar (it is one of the
        len(present) pages), so the bar tracks total progress, not just misses.
        """
        nonlocal reused
        for cis, raw, asof in records():
            archived = rcp_archived(cis)  # zero-byte overlay = drug delisted from BDPM
            if archived:
                archived_cis.add(cis)
            rec_hash = _record_hash(raw, names.get(cis, ""), asof, archived)
            hit = prev_records.get(cis)
            if hit and hit.get("h") == rec_hash and output_ok(hit["slug"]):
                index.append({"cis": cis, "name": hit["name"], "slug": hit["slug"]})
                # asof is part of rec_hash, so a hit means it is unchanged: store the
                # live value for the sitemap <lastmod> (kept in the manifest, not index).
                new_records[cis] = {"h": rec_hash, "name": hit["name"],
                                    "slug": hit["slug"], "asof": asof}
                reused += 1
                pbar.update(1)
                continue
            miss_hashes[cis] = rec_hash
            yield cis, raw, asof

    # Parsing + brotli are CPU-bound and independent per record -> fan out.
    # tqdm is imported lazily here (NOT at module load) so the refresh/embed containers,
    # which import build.py but never call main(), don't need it installed.
    from tqdm import tqdm

    workers = max(1, (os.cpu_count() or 2) - 1)
    print(f"  rendering {len(present)} RCP pages with {workers} workers "
          f"({len(prev_records)} cached)...")
    # ONE bar over ALL pages (hits + misses). The total is len(present), the exact
    # streamed-record count, computed cheaply above (cached baseline + overlay glob),
    # so we get a real %/ETA with NO second pass over the 1 GB source: a cache hit
    # ticks the bar as misses() appends it, a miss ticks it when the worker returns
    # its rendered page. So the bar flies through the cheap hits, then paces the
    # expensive renders, and lands at 100% on the last page.
    with tqdm(total=len(present), desc="  rendering RCP pages", unit="page") as pbar, \
            Pool(workers, initializer=_init_worker,
                 initargs=(names, page_tpl, xref, _SUBSTANCES)) as pool:
        for entry in pool.imap_unordered(render_record, misses(pbar), chunksize=8):
            pbar.update(1)  # a miss rendered (or failed)
            cis = entry["cis"]
            if "error" in entry:
                failures.append(entry)
                kept = _keep_failed(cis, prev_all, DIST / "rcp")
                if kept:
                    index.append({"cis": cis, "name": kept["name"], "slug": kept["slug"]})
                    new_records[cis] = kept
                continue
            # Keep the index (-> search-index.json, downloaded by every visitor)
            # lean; asof goes only into the manifest for the sitemap <lastmod>.
            index.append({"cis": cis, "name": entry["name"], "slug": entry["slug"]})
            new_records[cis] = {
                "h": miss_hashes[cis],
                "name": entry["name"],
                "slug": entry["slug"],
                "asof": entry["asof"],
            }
    _check_render_failures(failures, len(present), "RCP")
    return index, new_records, archived_cis, reused, skipped_empty


def _write_search_index(index: list[dict], stub_index: list[dict],
                        archived_cis: set[str]) -> None:
    """Write dist/search-index.json (+ .br): real RCP pages + EU stubs (+ parallel
    imports pointing at their reference's page, see aip_search_rows)."""
    search_rows = sorted(index + stub_index, key=lambda e: e["cis"])
    # Enrich each row with its active-substance (DCI) string so client-side search can
    # match a drug by substance, not only its brand name (e.g. "acétylcystéine" ->
    # HIDONAC), and show the DCI under the name. From _SUBSTANCES (the same cleaned
    # CIS_COMPO map the pill row uses). Skipped when the DCI is already contained in the
    # name (redundant), keeping search-index.json lean; absent when composition unknown.
    # Tag delisted (archived) RCP rows with ``ret`` so search.js appends " [RETIRÉ]"
    # to the name: the drug is no longer marketed, we only serve the 2022 archive.
    # archived_cis was gathered while streaming records (hits + misses), so this needs
    # no extra filesystem pass; EU stub rows (eu:1) can't be here (empty baseline).
    for e in search_rows:
        sub = _SUBSTANCES.get(e["cis"], "")
        if sub and _sort_key(sub) not in _sort_key(e["name"]):
            e["sub"] = sub
        if e["cis"] in archived_cis:
            e["ret"] = 1
    idx_json = json.dumps(search_rows, ensure_ascii=False, separators=(",", ":"))
    (DIST / "search-index.json").write_text(idx_json, encoding="utf-8")
    compress(DIST / "search-index.json")


def main() -> None:
    # Either input source suffices: the 2022 baseline CSV or a scraped overlay
    # dir (scrape-rcp.py can run standalone without the bulk dump present).
    if not CSV_PATH.exists() and not RCP_OVERLAY_DIR.is_dir():
        sys.exit(f"missing {CSV_PATH} and {RCP_OVERLAY_DIR} (see README / scripts/download-data.sh)")

    print(f"build justelesRCP v{__version__}")
    # Figures newer than this are never pruned (see _prune_images).
    started = time.time()
    # Release-notes gate: parse + validate every docs/changelog/<version>/changelog.md
    # BEFORE any rendering, so a version bump with no (or malformed) notes fails in a
    # second instead of after a full rebuild.
    changelog = load_changelog()
    print(f"changelog: {len(changelog['releases'])} documented releases")
    names = load_names()
    # CIS that actually render a page (non-empty baseline cell or overlay). Link
    # targets are restricted to this set so a backlink never points at a pageless
    # CIS. Baseline presence is cached (frozen CSV), so this is cheap after the
    # first build; overlays are layered on each build. See _present_cis.
    present = _present_cis()
    # Cross-drug backlink index (term -> canonical target page). Built once and
    # shared read-only with every worker; empty when the BDPM inputs are absent.
    xref = build_xref_index(names, present)
    print(f"  cross-drug backlink terms: {len(xref)}")
    # Active-substance search strings for the external-reference pill row (HAS, EMA,
    # Vidal). Set as a process-wide global so build_stubs / render_eu_page, which run
    # in THIS process, can read it; the pool workers get their own copy via the
    # _init_worker initargs below.
    global _SUBSTANCES
    _SUBSTANCES = load_substances()
    print(f"  active-substance links: {len(_SUBSTANCES)}")
    # Per-CIS scrape dates stamp overlay pages with a real "as of" date; baseline
    # pages fall back to BASELINE_DATE. Loaded once, read inside records().
    scrape_dates = _load_scrape_dates()

    (DIST / "rcp").mkdir(parents=True, exist_ok=True)  # kept: incremental reuse

    page_tpl = (SRC / "rcp.html").read_text(encoding="utf-8")

    # Incremental cache: reuse a record's page when its inputs are unchanged and
    # its output files still exist. A build-code or template change flips the
    # global key and forces a full rebuild; a version-only bump does not.
    global_key = _global_key(page_tpl, xref, _SUBSTANCES)
    prev = _load_manifest()
    prev_all = prev.get("records", {})  # kept outputs of failed renders (_keep_failed)
    prev_records = prev_all if prev.get("global") == global_key else {}

    index, new_records, archived_cis, reused, skipped_empty = _render_rcp_stage(
        names, xref, page_tpl, present, scrape_dates, prev_records, prev_all
    )

    # EU-authorization stubs: findable landing pages for centrally-authorized
    # drugs whose RCP lives at the EMA (empty ANSM cell -> no normal RCP page).
    # Built after the real index so we know which CIS already render a page. Their
    # records share the same manifest; their pages live under dist/eu (own URL
    # space, so they stay out of the RCP cross-link graph). See build_stubs.
    stub_index, stub_records, stub_reused, stub_rendered = build_stubs(
        index, page_tpl, prev_records, prev_all
    )
    new_records.update(stub_records)

    # Prune outputs left behind by renamed slugs or CIS dropped from the source.
    keep = {e["slug"] for e in index}
    pruned = _prune_pages(DIST / "rcp", keep)
    _prune_images("rcp", since=started)
    unplained = drop_plain_copies()

    MANIFEST_PATH.write_text(
        json.dumps({"global": global_key, "records": new_records}), encoding="utf-8"
    )
    SHELL_KEY_PATH.write_text(shell_key(page_tpl) + "\n", encoding="utf-8")

    # Homepage + assets. search-index.json = real RCP pages + EU stubs, sorted by
    # CIS so the file is stable across runs (imap_unordered returns pages in
    # arbitrary order); a stable file avoids needless recompression churn and rsync
    # transfers on unchanged data. Browse (below) gets the real RCP pages only.
    aip_index = aip_search_rows(_load_aip_refs(), names, index)
    print(f"  parallel imports linked to their reference RCP: {len(aip_index)}")
    _write_search_index(index, stub_index + aip_index, archived_cis)
    write_static_assets(changelog)

    # Per-drug semantic search: the section vectors (dist/<slug>.vec.json) are now
    # written server-side by the embed service (or embed-rcp.py offline), NOT baked
    # here; build.py only prunes orphaned .vec.json above when a slug is dropped.

    browse_pages = write_browse(index)

    # SEO discovery: sitemap.xml (home + /a-propos + browse + every RCP + full /eu/)
    # and robots.txt pointing at it. Regenerated in full each build (cheap) so they
    # always reflect the current page set; the refresh service, which rebuilds single
    # pages, does not touch them (a new full /eu/ page appears at the next full build).
    sitemap_urls = write_sitemap(index, stub_index, new_records)
    write_robots()

    print(
        f"done: {len(index)} RCP pages ({reused} reused, {pruned} pruned, "
        f"{unplained} plain/.gz copies dropped) "
        f"+ {len(stub_index)} EU stubs ({stub_reused} reused, {stub_rendered} built) "
        f"+ {browse_pages} browse pages ({skipped_empty} empty CIS skipped) "
        f"+ sitemap.xml ({sitemap_urls} urls) + robots.txt -> {DIST}"
    )


def write_static_assets(changelog: dict) -> None:
    """Everything in dist/ that is not a drug page: the hand-written pages, the client
    JS/CSS, app-version.js, changelog.json and og.png (+ their .br). Shared by main()
    and ``build.py --assets-only``, which runs ONLY this, so a change to the frontend
    assets or a version bump ships in seconds instead of re-rendering ~15k pages."""
    # The version is served at runtime (window.__APP_VERSION__) and injected into
    # the page by src/app-init.js, so it is NOT baked into page HTML. This keeps
    # rendered pages independent of the version, so a version bump alone does not
    # invalidate the incremental page cache.
    (DIST / "app-version.js").write_text(
        f'window.__APP_VERSION__ = "{__version__}";\n', encoding="utf-8"
    )
    # app-config.js is the local-dev fallback (empty config); in the container
    # docker/Caddyfile serves a per-startup rendered copy from a tmpfs instead.
    # app-init.js (umami + version) + dev-banner.js consume window.__APP_CONFIG__.
    static_assets = (
        "index.html",
        "a-propos.html",
        "status.html",  # operational dashboard (noindex); status.js fills it at runtime
        "status.js",  # fetches /api/summary + /api/sem/summary and renders /status
        "style.css",
        "search.js",
        "app-config.js",
        "util.js",  # shared client helpers (window.jlrcp); first deferred script on every page
        "app-init.js",
        "update-check.js",  # reloads a restored tab showing an older build
        "dev-banner.js",
        "dock.js",
        "rcp-semsearch.js",
        "theme.js",  # light/dark/auto theme toggle; loaded synchronously in every page head
        "error-banner.js",  # red error banners; loaded synchronously right after theme.js
        "debug.js",  # ?debug=1 loads eruda.js below; a no-op otherwise
        "eruda.js",  # vendored eruda on-screen console (v3.4.3), only fetched in debug mode
        "tour.js",  # guided product tour (landing + one drug page); loaded by index.html + rcp.html
        "changelog.js",  # "Quoi de neuf ?" popup; fetches changelog.json (written below)
        "lightbox.js",  # click-to-zoom for figures in the drug body; loaded by rcp.html
        "logo.svg",  # the site logo (favicon + README); SVG text, so it compresses well
        "manifest.webmanifest",  # makes the site installable as an app (with the icons below)
    )
    # index.html + a-propos.html are hand-written static pages carrying a {{HEAD}}
    # placeholder; inject their canonical/social/JSON-LD head (built from the one
    # SITE_URL origin) instead of copying verbatim. Everything else is copied as-is.
    head_pages = {"index.html": "/", "a-propos.html": "/a-propos",
                  "status.html": "/status"}
    for asset in static_assets:
        src = SRC / asset
        if asset in head_pages:
            html = src.read_text(encoding="utf-8").replace(
                "{{HEAD}}", _static_page_head(asset, head_pages[asset])
            )
            (DIST / asset).write_text(html, encoding="utf-8")
        else:
            shutil.copy(src, DIST / asset)
    # Release notes for the "Quoi de neuf ?" popup (validated at the top of main()).
    write_changelog(changelog)
    for f in (*static_assets, "app-version.js"):
        compress(DIST / f)
    # og.png (the social-card image for og:image / twitter:image) and the app icons
    # the manifest and iOS ask for are rasters already compressed by PNG, so they are
    # copied as-is without a .br sibling. The icons are rendered from logo.svg once
    # and committed, like og.png: `rsvg-convert --width N --height N
    # --keep-aspect-ratio --background-color '#ffffff'` at 192, 512 and 180 (iOS).
    # The maskable pair (Android's adaptive icons, which crop to the central 80%
    # circle) is the logo at 70% of the edge on a full-bleed page: add
    # `--page-width N --page-height N --left M --top M` with --width/--height
    # 0.7*N and M the margin, (N - 0.7*N) / 2.
    for raster in ("og.png", "icon-192.png", "icon-512.png", "apple-touch-icon.png",
                   "icon-maskable-192.png", "icon-maskable-512.png"):
        shutil.copy(SRC / raster, DIST / raster)
    # The UI font (woff2 is already compressed, so no .br sibling), with its OFL
    # licence. Replaced whole so a renamed or dropped file does not linger in dist.
    fonts = DIST / "fonts"
    if fonts.exists():
        shutil.rmtree(fonts)
    shutil.copytree(SRC / "fonts", fonts)


def _esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--assets-only"]:
        # Rewrites only the static assets (see write_static_assets); the drug pages,
        # browse pages, search index and sitemap from the last full build stay as is.
        # Same release-notes gate as a full build.
        print(f"build justelesRCP v{__version__} (assets only)")
        write_static_assets(load_changelog())
    elif sys.argv[1:] == ["--shell-key"]:
        # What a full build would stamp into SHELL_KEY_PATH now; deploy.sh --quick
        # compares it with the VPS's copy.
        print(shell_key((SRC / "rcp.html").read_text(encoding="utf-8")))
    elif sys.argv[1:]:
        sys.exit(f"unknown arguments {sys.argv[1:]}; the options are --assets-only and --shell-key")
    else:
        main()
