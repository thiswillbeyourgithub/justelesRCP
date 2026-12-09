// Per-drug semantic search: a collapsible "Recherche sémantique dans ce RCP" box that lets
// the reader ask a natural-language question ("puis-je le prendre enceinte ?") and
// jumps to the most relevant passages of THIS drug's text, highlighting them with
// a prev/next navigator.
//
// The query encoder now runs SERVER-SIDE (embed-service.py, behind Caddy's
// same-origin /api/sem/* proxy), so the browser downloads NO model: the old design
// pulled a ~120 Mo model per visitor, which was the feature's worst wart. The
// trade-off is that the query text now transits our server; it is never logged and
// dropped right after encoding (see the service + docs). Everything stays
// same-origin, so the strict CSP (default-src 'self') holds with no relaxation.
//
// Analytics (umami, optional): we emit two PRIVACY-SAFE usage events via app-init's
// guarded window.trackEvent - "recherche-rcp" once per opened search session and
// "recherche-rcp-nav" per prev/next click - carrying ONLY coarse counts, NEVER the
// reader's query text (which stays between the browser and the same-origin embed
// service). The generic click tracker in app-init.js explicitly skips .semsearch so
// no result snippet (page text) leaks as an event label either.
//
// Two halves:
//   1. Per-page vectors: the embed service bakes dist/<rcp|eu>/<slug>.vec.json (one
//      vector per section chunk) as each page is CRAWLED (never the frozen 2022
//      baseline). Fetched lazily on first open. The file names its own quantisation:
//      "int8" (one byte per dimension) or "binary" (one BIT per dimension, its sign,
//      8x narrower at the same width), and its "dim" is the LOGICAL width either way.
//   2. Query vector: POST /api/sem/embed {q} -> {q: base64-int8, dim}. The QUERY is
//      always int8, whatever the passages are: scoring is asymmetric, a full-precision
//      query against a sign-only passage, which costs nothing to send and keeps the
//      score a real cosine. The client decodes both sides and cosine-ranks locally, so
//      the server holds no per-reader state and returns only a tiny vector. Ranking is
//      HYBRID: the cosine is blended with a client-side lexical bonus (a fuzzy word
//      match of the query against each section's own words), see rank()/lexicalScore.
//
// On a not-yet-embedded page the box asks the server to embed it right away
// (POST /api/sem/page/<cis>), polls until ready, then searches. A baseline-only page
// is auto-crawled first (the server orchestrates it via the refresh service). If the
// embed service is absent, every call 502s and the box degrades to an "indisponible"
// note, exactly like the refresh button. The box is created in JS (not baked) so
// no-JS pages show no dead control; styling is via the .semsearch* classes (an inline
// style="" would trip the strict style-src CSP).
//
// Note on responsiveness: the query is encoded server-side, a round-trip per
// search, so the box searches on a deliberate trigger (button, Enter, or a long
// pause), not per keystroke. An AbortController cancels a superseded in-flight
// request and the server-side query LRU makes a repeated query free.
(function () {
  "use strict";
  const main = document.querySelector(".rcp[data-cis]");
  if (!main) return; // not an RCP / full-EU page
  if (document.querySelector(".rcp-stub")) return; // a stub has no captured text yet
  const cis = (main.getAttribute("data-cis") || "").trim();
  if (!/^\d{8}$/.test(cis)) return;

  // Must match the server's EMBED_MIN_QUERY_CHARS / EMBED_MAX_QUERY_CHARS (5 / 400);
  // gated here too so we never fire a request the server would 400.
  const MIN_CHARS = 5;
  const MAX_CHARS = 400;
  const MAX_RESULTS = 25; // hard cap on distinct passages surfaced per query
  const MAX_SUBQUERIES = 25; // a "//"-split query fans out into at most this many (test)
  // HYBRID ranking. We start from the semantic (cosine) score of every section chunk,
  // then ADD a small lexical bonus whenever the reader's own words fuzzily match the
  // words in that section (see lexicalScore). So a passage that is both semantically
  // close AND literally mentions the query terms floats to the top, while a purely
  // semantic match still ranks on its own merit. The query/passage cosines sit in a
  // narrow high band, so a low absolute floor keeps every plausible section and lets the
  // lexical bonus plus the MAX_RESULTS cap do the pruning.
  //   semFloor      - minimum raw cosine for a chunk to be a candidate at all; below it
  //                   the chunk is dropped as noise. This is server config: it comes from
  //                   the embed service (env EMBED_SEM_FLOOR, default 0.0) in every
  //                   /api/sem/embed response; SEM_FLOOR_DEFAULT is only the fallback used
  //                   if the service omits it. 0.0 keeps every section (only the hybrid
  //                   rank + MAX_RESULTS cap prune); raise it to demand real similarity.
  //   KEYWORD_BOOST - most a full keyword match can add to the cosine. Kept small so it
  //                   re-orders within the semantic band without overriding it.
  // Scores are the int8-dequantised dot product of ~unit-norm vectors, i.e. the cosine.
  const SEM_FLOOR_DEFAULT = 0.0;
  let semFloor = SEM_FLOOR_DEFAULT; // overwritten by the server's `floor` on first embed
  const KEYWORD_BOOST = 0.15;
  const MIN_TERM_LEN = 3; // ignore shorter query/section words (stopword-ish noise)
  const POLL_MS = 1500; // gap between page-status polls while indexing
  const POLL_MAX = 90; // give up after ~POLL_MS * POLL_MAX (crawl + embed can be slow)

  // Page is served extensionless (Caddy try_files) or as .html; its vectors live
  // next to it as <slug>.vec.json (written by the embed service / embed-rcp.py).
  const vecUrl = location.pathname.replace(/\.html$/, "") + ".vec.json";
  const pageUrl = "/api/sem/page/" + cis;

  // An uncaught error in this script would otherwise leave a box that silently does
  // nothing: on 2026-10-03 a `deploy.sh --quick` shipped this file to pages rendered
  // before util.js existed, `window.jlrcp.track` threw at load, and every search was a
  // dead button with no message. Say so in the box instead, with the error text so a
  // reader's report is actionable. Looked up in the DOM rather than through the consts
  // below, which are still in their temporal dead zone if the throw came first.
  function showFailure(err) {
    const st = document.querySelector(".semsearch-status");
    if (!st) return; // failed before the box existed: nothing to write into
    st.textContent =
      "Recherche sémantique en panne (erreur du site, pas de votre requête). " +
      "Rechargez la page ; si cela persiste, signalez-le. Détail : " +
      ((err && err.message) || String(err));
    for (const el of document.querySelectorAll(".semsearch-input, .semsearch-go")) el.disabled = true;
  }
  window.addEventListener("error", (ev) => {
    if ((ev.filename || "").indexOf("/rcp-semsearch.js") !== -1) showFailure(ev.error || ev.message);
  });

  // --- UI (created here, class-styled only) ---------------------------------
  const box = document.createElement("details");
  box.className = "semsearch";
  const summary = document.createElement("summary");
  const summaryText = document.createElement("span");
  // The tail drops on a phone (style.css) so the title and its "?" share one line.
  const summaryTail = document.createElement("span");
  summaryTail.className = "semsearch-tail";
  summaryTail.textContent = " dans ce RCP";
  summaryText.append("Recherche sémantique", summaryTail);
  // A "?" that makes clear this is a MEANING-based search, not a keyword field. It
  // hover-tooltips (title) AND toggles a visible one-liner on tap (works on touch,
  // where native tooltips never show). preventDefault + stopPropagation so clicking
  // it does NOT open/close the <details> it sits inside.
  const help = document.createElement("button");
  help.type = "button";
  help.className = "semsearch-help";
  help.textContent = "?";
  help.setAttribute("aria-label", "À propos de la recherche sémantique");
  const HELP_TEXT =
    "Ce n'est pas une recherche par mot-clé : posez une question ou décrivez ce " +
    "que vous cherchez (ex. « puis-je le prendre enceinte ? »). Les passages les " +
    "plus proches par le sens sont classés. Clavier : F ou Ctrl+K pour chercher, " +
    "Entrée pour aller au premier passage, puis les flèches pour passer de l'un à l'autre.";
  help.title = HELP_TEXT;
  // The help lives INSIDE the <summary> (a <span>, valid there; a <p> is not) so it
  // shows whether the box is collapsed or open: everything else in a <details> is
  // hidden while collapsed, which is the box's default state. Its own click is
  // swallowed so reading it doesn't toggle the box.
  const helpText = document.createElement("span");
  helpText.className = "semsearch-help-text";
  helpText.hidden = true;
  helpText.textContent = HELP_TEXT;
  helpText.addEventListener("click", function (ev) {
    ev.stopPropagation();
  });
  summary.append(summaryText, help, helpText);
  const panel = document.createElement("div");
  panel.className = "semsearch-panel";
  help.addEventListener("click", function (ev) {
    ev.preventDefault();
    ev.stopPropagation();
    helpText.hidden = !helpText.hidden;
  });
  const input = document.createElement("input");
  input.type = "search";
  input.className = "semsearch-input";
  input.placeholder = "ex. : « Impact des repas sur la biodisponibilité »";
  input.setAttribute("enterkeyhint", "search");
  input.setAttribute("aria-label", "Recherche sémantique dans ce RCP");
  input.setAttribute("minlength", String(MIN_CHARS));
  input.setAttribute("maxlength", String(MAX_CHARS));
  // Announces the page-wide shortcuts wired at the bottom of this file (focusField).
  input.setAttribute("aria-keyshortcuts", "F Shift+F Control+K Meta+K");
  // Explicit "Rechercher" trigger, next to the field. Encoding a query is a server
  // round-trip, so we do NOT search per keystroke:
  // editing hides the previous results and the reader runs the search deliberately
  // (button or Enter), with only a long-pause auto-search as a fallback (see below).
  const searchBtn = document.createElement("button");
  searchBtn.type = "button";
  searchBtn.className = "semsearch-go";
  searchBtn.textContent = "Rechercher";
  const inputRow = document.createElement("div");
  inputRow.className = "semsearch-inputrow";
  inputRow.append(input, searchBtn);
  // Ready-made questions under the field: one tap fills it and searches. They show
  // what kind of question works (a sentence, not keywords), so they hide while results
  // are on screen and come back when the field is cleared.
  const PRESETS = [
    "Quel est l'impact de la nourriture sur la biodisponibilité ?",
    "Quels sont les sites d'injection possibles ?",
    "Quelles sont les posologies recommandées chez l'enfant ?",
    "Quelles sont les précautions chez la femme enceinte ?",
  ];
  const presets = document.createElement("div");
  presets.className = "semsearch-presets";
  for (const q of PRESETS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "semsearch-preset";
    b.textContent = q;
    b.addEventListener("click", () => {
      input.value = q;
      onQueryEdited();
      triggerSearch();
    });
    presets.append(b);
  }
  const status = document.createElement("p");
  status.className = "semsearch-status";
  const nav = document.createElement("div");
  nav.className = "semsearch-nav";
  nav.hidden = true;
  const prevBtn = document.createElement("button");
  prevBtn.type = "button";
  prevBtn.className = "semsearch-prev";
  // The words sit in their own span so the collapsed-box variant (below) can show
  // the bare arrows.
  prevBtn.append("‹", navLabel(" Précédent"));
  const counter = document.createElement("span");
  counter.className = "semsearch-counter";
  const nextBtn = document.createElement("button");
  nextBtn.type = "button";
  nextBtn.className = "semsearch-next";
  nextBtn.append(navLabel("Suivant "), "›");
  prevBtn.setAttribute("aria-label", "Passage précédent");
  nextBtn.setAttribute("aria-label", "Passage suivant");
  nav.append(prevBtn, counter, nextBtn);
  function navLabel(text) {
    const s = document.createElement("span");
    s.className = "semsearch-navlabel";
    s.textContent = text;
    return s;
  }
  // ONE navigator, moved between the panel (box open) and the <summary> (box
  // collapsed): everything else in a <details> is hidden while collapsed, and after a
  // result click collapses the box the reader still wants to step through the hits.
  // Its clicks never toggle the box (it may sit inside the summary).
  nav.addEventListener("click", (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
  });
  function placeNav() {
    if (box.open) panel.insertBefore(nav, results);
    else summary.append(nav);
  }
  const results = document.createElement("ol");
  results.className = "semsearch-results";
  panel.append(inputRow, presets, status, nav, results);
  box.append(summary, panel);
  // Last panel of the sticky dock (src/dock.js), right under the Sommaire. The dock
  // makes it sticky and slides the chrome above it away while reading; `dock` is its
  // API (absent only on a page built before the dock existed).
  const dock = window.jlrcpDock;
  (main.querySelector(".rcp-dock") || main).append(box);

  // --- state ----------------------------------------------------------------
  let phase = "idle"; // idle | preparing | ready | error
  let chunks = null; // [{sec, snippet, vec: Float32Array}]
  let pageDim = 0; // dim of this page's section vectors, to guard a model/dim mismatch
  let readyPromise = null;
  let queryController = null; // aborts a superseded /api/sem/embed
  let hits = []; // [{sec, snippet, score, cosine, lexical, els}] (els = the block RUN, see locate)
  let current = -1;
  let highlighted = []; // elements currently tagged, for cleanup
  let lastRanked = ""; // the query behind the current hit list (Enter = next vs search)
  let usageTracked = false; // fire the "used" analytics event once per open session

  function setStatus(text) {
    status.textContent = text || "";
  }

  // Privacy-safe analytics: forward to app-init's guarded tracker (a no-op when
  // metrics are off / Do-Not-Track / umami absent). NEVER pass the query text here.
  const track = window.jlrcp.track;

  // base64 -> Float32Array, decoding whichever quantisation the payload declares.
  // Mirrors build.py's quantize_int8 / quantize_binary; the two must never drift.
  //
  //   "int8"   one signed byte per dimension, two's-complement, v = q / 127.
  //   "binary" one BIT per dimension (its sign), MSB first inside each byte, so the
  //            base64 decodes to dim/8 bytes. A set bit is +1/sqrt(dim) and a clear one
  //            -1/sqrt(dim), which makes the unpacked vector UNIT length: dotting it
  //            with the unit-norm query therefore still yields a cosine, and the whole
  //            rest of this file (the dot loop, semFloor, the percentage badge) needs
  //            no special case. Expect that cosine to read LOWER than the int8 one for
  //            the same pair: dropping magnitudes shrinks it by roughly sqrt(2/pi).
  //            Ranking, which is all that matters here, is unaffected (measured: see
  //            build.py's VEC_QUANTS).
  //
  // `dim` is the LOGICAL width and is only consulted for "binary" (for int8 the byte
  // count IS the width). An unknown quantisation returns an empty vector rather than
  // guessing: mis-decoded bytes are noise, and the caller's dim check then fails
  // loudly with "index to be updated" instead of ranking nonsense.
  function decodeVec(b64, quant, dim) {
    const bin = atob(b64);
    if (quant === "binary") {
      const width = dim || bin.length * 8;
      const out = new Float32Array(width);
      const scale = 1 / Math.sqrt(width);
      for (let i = 0; i < width; i++) {
        const bit = bin.charCodeAt(i >> 3) & (0x80 >> (i & 7));
        out[i] = bit ? scale : -scale;
      }
      return out;
    }
    if (quant && quant !== "int8") return new Float32Array(0);
    const out = new Float32Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      let byte = bin.charCodeAt(i);
      if (byte > 127) byte -= 256;
      out[i] = byte / 127;
    }
    return out;
  }

  function norm(s) {
    return (s || "").replace(/\s+/g, " ").trim().toLowerCase();
  }

  // Collapse whitespace runs + trim, PRESERVING case (unlike norm(), which lowercases
  // for matching). Used for the text we display to the reader.
  function collapseWs(s) {
    return (s || "").replace(/\s+/g, " ").trim();
  }

  // --- hybrid lexical matching ----------------------------------------------
  // A compact, accent-folded French stoplist so ubiquitous words don't inflate the
  // lexical bonus uniformly across sections. Kept deliberately small: it only needs the
  // words frequent enough to match almost everywhere and thus tell sections apart poorly.
  const STOP = new Set(
    (
      "les des une aux avec sans pour dans par sur que qui quoi dont mais donc car " +
      "est sont etre ete avoir plus moins tres peut puis lors chez vers cette ces mon " +
      "mes son ses nos vos leur leurs quel quelle quels quelles comment quand pourquoi " +
      "ainsi cela ceci celui celle vous nous ils elles"
    ).split(" ")
  );

  // Accent-fold + lowercase a string and split it into word tokens >= MIN_TERM_LEN.
  function foldTokens(s) {
    return window.jlrcp
      .fold(s)
      .split(/[^a-z0-9]+/)
      .filter((w) => w.length >= MIN_TERM_LEN);
  }

  // The reader's query as a deduped list of meaningful (non-stopword) folded terms.
  function queryTerms(q) {
    const seen = new Set();
    const out = [];
    for (const w of foldTokens(q)) {
      if (STOP.has(w) || seen.has(w)) continue;
      seen.add(w);
      out.push(w);
    }
    return out;
  }

  // Folded word bag of one rendered section, cached (the DOM is static). Returns
  // {set, list}: the set for O(1) exact hits, the deduped list to scan for fuzzy/prefix
  // matches. We read the SAME blocks locate()/sectionBlocks walk, so a lexical match
  // reflects the section body the reader would actually scroll to.
  const secWordsCache = new Map();
  function getSecWords(secId) {
    let cached = secWordsCache.get(secId);
    if (cached) return cached;
    const head = document.getElementById(secId);
    const set = new Set();
    if (head) {
      const parts = [];
      for (const el of sectionBlocks(head)) parts.push(el.textContent);
      for (const w of foldTokens(parts.join(" "))) set.add(w);
    }
    cached = { set: set, list: Array.from(set) };
    secWordsCache.set(secId, cached);
    return cached;
  }

  // Bounded Levenshtein: true iff the edit distance(a, b) <= max. Two-row DP with an
  // early exit as soon as a whole row exceeds max, so it stays cheap on short words.
  function levLE(a, b, max) {
    const la = a.length;
    const lb = b.length;
    if (Math.abs(la - lb) > max) return false;
    let prev = new Array(lb + 1);
    for (let j = 0; j <= lb; j++) prev[j] = j;
    for (let i = 1; i <= la; i++) {
      const cur = new Array(lb + 1);
      cur[0] = i;
      let best = i;
      const ca = a.charCodeAt(i - 1);
      for (let j = 1; j <= lb; j++) {
        const cost = ca === b.charCodeAt(j - 1) ? 0 : 1;
        const v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
        cur[j] = v;
        if (v < best) best = v;
      }
      if (best > max) return false;
      prev = cur;
    }
    return prev[lb] <= max;
  }

  // How well one query term matches a section's words: 1 exact, 0.85 prefix/inflection
  // (plural, conjugation), 0.7 fuzzy (within a small edit distance, i.e. a typo), else 0.
  function termCredit(term, words) {
    if (words.set.has(term)) return 1;
    const maxD = term.length <= 5 ? 1 : 2;
    let best = 0;
    for (const w of words.list) {
      if (
        w.length >= 4 &&
        term.length >= 4 &&
        (w.startsWith(term) || term.startsWith(w))
      ) {
        best = 0.85;
        break; // nothing non-exact beats a prefix match
      }
      if (Math.abs(w.length - term.length) <= maxD && levLE(term, w, maxD)) {
        if (best < 0.7) best = 0.7;
      }
    }
    return best;
  }

  // Lexical bonus in [0, 1] for a section: the mean per-term credit, so a query whose
  // every word is present scores 1 and a query with no lexical overlap scores 0.
  function lexicalScore(secId, terms) {
    if (!terms.length) return 0;
    const words = getSecWords(secId);
    if (!words.list.length) return 0;
    let sum = 0;
    for (const t of terms) sum += termCredit(t, words);
    return sum / terms.length;
  }

  // --- readiness state machine ----------------------------------------------
  // Ensure this page is embedded, then load its vectors. Memoised so repeated opens/
  // queries reuse the one in-flight (or finished) run.
  function ensureReady() {
    if (readyPromise) return readyPromise;
    phase = "preparing";
    readyPromise = prepare()
      .then(() => {
        phase = "ready";
        setStatus("");
        // A query typed while we were indexing runs as soon as we are ready.
        if (input.value.trim().length >= MIN_CHARS) runSearch();
      })
      .catch((err) => {
        phase = "error";
        readyPromise = null; // allow a retry on the next open/keystroke
        setStatus(err && err.userMessage
          ? err.userMessage
          : "Recherche sémantique indisponible pour le moment.");
        throw err;
      });
    return readyPromise;
  }

  function fail(userMessage) {
    const e = new Error(userMessage);
    e.userMessage = userMessage;
    return e;
  }

  async function prepare() {
    setStatus("Préparation de la recherche…");
    let res;
    try {
      res = await fetch(pageUrl + "?src=user", { method: "POST" });
    } catch (_) {
      throw fail("Recherche indisponible (service d'indexation absent).");
    }
    if (res.status === 429) {
      throw fail("Service d'indexation occupé, réessayez dans un instant.");
    }
    if (res.status >= 500) {
      throw fail("Recherche indisponible (service d'indexation absent).");
    }
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      /* keep default */
    }
    const st = data.status;
    if (st === "unavailable") {
      throw fail("Recherche sémantique indisponible pour cette page.");
    }
    if (st === "archived") {
      // Delisted drug: this page is a 2022 archive copy, which is never indexed.
      // Without this branch the reader would poll for nothing until the budget ran out.
      throw fail(
        "Médicament retiré : cette page est une copie d'archive, non indexée pour la recherche sémantique."
      );
    }
    if (st === "fresh") {
      // already embedded: straight to the vectors.
    } else if (st === "crawling") {
      setStatus("Récupération de la page puis indexation en cours…");
      await pollEmbedded();
    } else {
      // queued (or "queued" alias for a dup already in flight)
      setStatus("Indexation de cette page en cours…");
      await pollEmbedded();
    }
    await loadVectors();
  }

  async function pollEmbedded() {
    for (let i = 0; i < POLL_MAX; i++) {
      await sleep(POLL_MS);
      let r;
      try {
        r = await fetch(pageUrl);
        if (!r.ok) continue;
        const s = await r.json();
        if (s.embedded) return;
      } catch (_) {
        // transient: keep polling until the budget runs out
      }
    }
    throw fail("L'indexation prend trop de temps, réessayez plus tard.");
  }

  async function loadVectors() {
    setStatus("Chargement de l'index…");
    let res;
    try {
      res = await fetch(vecUrl);
    } catch (_) {
      throw fail("Recherche indisponible (index introuvable).");
    }
    if (!res.ok) throw fail("Recherche sémantique pas encore disponible pour cette page.");
    const data = await res.json();
    // A payload with no "quant" key predates the binary format and is int8 (see
    // build.read_vec_meta, which defaults it the same way), so old and new sidecars can
    // be served side by side while the catalog re-embeds.
    const quant = data.quant || "int8";
    chunks = (data.chunks || []).map((c) => ({
      sec: c.sec,
      snippet: c.snippet,
      // The chunk's blocks within its section, recorded by build.section_chunks (absent
      // from sidecars that predate it): see locateByBlocks.
      b: c.b,
      row: c.r === 1,
      vec: decodeVec(c.q, quant, data.dim),
    }));
    if (!chunks.length) throw fail("Aucun contenu indexé pour cette page.");
    // The width the query must match. Under "binary" the vectors were UNPACKED to the
    // logical width, so this is dim either way and the check below is unchanged.
    pageDim = chunks[0].vec.length; // query vectors must match this dim (same model)
  }

  function sleep(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  // --- query + ranking ------------------------------------------------------
  // Every caller fires and forgets, so a throw inside (say, in rank()) would surface as
  // an unhandled rejection that carries no filename and that the "error" listener above
  // never sees: catch it here and route it to the same message.
  function runSearch() {
    return searchOnce().catch(showFailure);
  }

  async function searchOnce() {
    const raw = input.value.trim();
    if (raw.length < MIN_CHARS) {
      clearHits();
      setStatus(raw.length ? "Tapez au moins " + MIN_CHARS + " caractères." : "");
      return;
    }
    if (phase !== "ready") {
      ensureReady().catch(() => {}); // status set by the state machine
      return;
    }
    // A "//" splits the query into equal-weight sub-queries whose hybrid scores are
    // averaged per chunk (an unadvertised experiment; a plain query is simply one
    // sub-query). Strip each, drop the too-short ones (the server would 400 them),
    // dedupe so a repeat can't skew the average, and cap the count.
    let subs = raw
      .split("//")
      .map((s) => s.trim())
      .filter((s) => s.length >= MIN_CHARS);
    subs = Array.from(new Set(subs)).slice(0, MAX_SUBQUERIES);
    if (!subs.length) {
      setStatus("Tapez au moins " + MIN_CHARS + " caractères.");
      return;
    }
    // Cancel any still-in-flight query: only the latest keystroke matters.
    if (queryController) queryController.abort();
    const controller = new AbortController();
    queryController = controller;
    setStatus("Recherche…");
    let queries;
    try {
      // Embed every sub-query in parallel under the SAME controller, so a newer
      // keystroke aborts them all. A sub-query the server rejects yields null and is
      // dropped; the rest still rank.
      queries = await Promise.all(
        subs.map(async (sub) => {
          const res = await fetch("/api/sem/embed", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ q: sub.slice(0, MAX_CHARS) }),
            signal: controller.signal,
          });
          if (!res.ok) return null;
          const data = await res.json();
          // The candidate floor is server config (env EMBED_SEM_FLOOR); it rides every
          // embed response. Identical across sub-queries, so last write wins harmlessly.
          if (Number.isFinite(data.floor)) semFloor = data.floor;
          return { vec: decodeVec(data.q), terms: queryTerms(sub) };
        })
      );
    } catch (err) {
      if (err && err.name === "AbortError") return; // superseded, ignore
      setStatus("Recherche indisponible (service d'indexation absent).");
      return;
    }
    if (controller !== queryController) return; // a newer query already superseded us
    queries = queries.filter(Boolean);
    if (!queries.length) {
      setStatus("Erreur lors de l'encodage de la requête.");
      return;
    }
    // The query encoder and this page's section vectors must share a dimension (same
    // model). If any disagree, the page was embedded by a different model and needs
    // re-indexing: surface it instead of silently ranking a truncated dot product.
    if (pageDim && queries.some((query) => query.vec.length !== pageDim)) {
      clearHits();
      setStatus("Index de cette page à mettre à jour, réessayez plus tard.");
      return;
    }
    rank(queries);
  }

  function rank(queries) {
    lastRanked = input.value.trim(); // so Enter can tell "next hit" from "new search"
    // Score every chunk. For each sub-query: semantic cosine (== dot product, both
    // int8-dequantised and ~unit-norm) PLUS a lexical bonus when that sub-query's words
    // fuzzily match this section's words. We AVERAGE both the cosine and the lexical
    // bonus across sub-queries (equal weights), so a plain single query is unchanged and
    // an "a//b" query surfaces chunks close to BOTH. Keep the (averaged) raw cosine too:
    // it, not the hybrid score, is what the semFloor candidate gate tests, so a keyword
    // match re-orders candidates without inventing them out of unrelated sections.
    const scored = chunks.map((c) => {
      const v = c.vec;
      let cosSum = 0;
      let lexSum = 0;
      for (const query of queries) {
        const qv = query.vec;
        const n = Math.min(v.length, qv.length);
        let dot = 0;
        for (let i = 0; i < n; i++) dot += v[i] * qv[i];
        cosSum += dot;
        lexSum += lexicalScore(c.sec, query.terms);
      }
      const cosine = cosSum / queries.length;
      const lexical = lexSum / queries.length;
      return {
        sec: c.sec,
        snippet: c.snippet,
        b: c.b,
        row: c.row,
        cosine: cosine,
        lexical: lexical,
        score: cosine + KEYWORD_BOOST * lexical,
      };
    });
    scored.sort((a, b) => b.score - a.score);
    // Resolve each to its run of DOM blocks, deduping by target element (Set compares by
    // identity) so two chunks sharing a paragraph count once; keep up to MAX_RESULTS
    // distinct passages that clear the semantic floor. Any overlap disqualifies the
    // later (lower-scoring) chunk, so every highlighted element belongs to exactly one
    // hit and its #rank badge stays unambiguous.
    clearHits();
    const seen = new Set();
    for (const s of scored) {
      if (hits.length >= MAX_RESULTS) break;
      // Gate on the raw cosine, and `continue` (not `break`): the list is sorted by the
      // HYBRID score, so a lower-cosine item can sit above a higher-cosine one.
      if (s.cosine < semFloor) continue;
      const els = locate(s);
      if (!els || !els.length || els.some((el) => seen.has(el))) continue;
      for (const el of els) seen.add(el);
      hits.push({
        sec: s.sec,
        snippet: s.snippet,
        score: s.score,
        cosine: s.cosine,
        lexical: s.lexical,
        els: els,
        linear: !!els.linear,
      });
    }
    renderHits();
    // "The semantic search was used": fire once per opened session, after a real
    // query has been encoded + ranked (fires even for 0 hits). Coarse count only,
    // no query text. Reset on box-close so a later fresh open counts again.
    if (!usageTracked) {
      usageTracked = true;
      track("recherche-rcp", { resultats: hits.length });
    }
    if (!hits.length) {
      setStatus("Aucun passage pertinent.");
      return;
    }
    // Do NOT auto-jump to the first hit: renderHits() has lightly highlighted every
    // ranked passage in place; let the reader choose which one to view (click a
    // result, or step with the prev/next navigator / the keyboard). `current` stays -1
    // until they pick, so the counter shows the total, not a position.
    counter.textContent = hits.length + (hits.length > 1 ? " résultats" : " résultat");
    setStatus("Cliquez un passage, ou naviguez avec ‹ › (au clavier : Entrée puis les flèches).");
  }

  // Find the block elements for a hit: the blocks the chunk was cut from when its
  // sidecar recorded them (locateByBlocks), else the RUN of consecutive paragraphs within
  // section `s.sec` that the chunk snippet spans, else [section heading] as a fallback.
  //
  // A chunk is NOT one paragraph: build.py's _merge_small folds paragraphs shorter than
  // _SEC_MERGE_MIN_CHARS into their neighbour, and _sentence_chunks groups whole
  // sentences across the section body, so one embedded chunk routinely covers several
  // sibling <p>s. Resolving it to a single element showed the reader only its FIRST
  // (typically shortest) paragraph and hid the rest: on VERATRAN, "Fraction de liaison
  // aux protéines" ranked #1 but displayed as "Le volume de distribution est de
  // 3,5 l/kg.", the 42-char paragraph merged in front of the answer.
  //
  // So: anchor on the block holding the snippet's head, then walk forward consuming the
  // snippet block by block. The stored snippet is TRUNCATED (_SEC_SNIPPET_CHARS), so the
  // last block only has to START with whatever is left of it. Blocks are joined with a
  // single space, exactly as build.py's _norm_ws(" ".join(...)) built the body.
  const MAX_RUN_BLOCKS = 12; // a chunk is ~500 chars; a longer run means we mis-tracked
  function locate(s) {
    const head = document.getElementById(s.sec);
    if (!head) return null;
    const located = s.b && locateByBlocks(head, s);
    if (located) return located;
    const hay = norm(s.snippet);
    const needle = hay.slice(0, 40);
    if (needle.length >= 8) {
      const blocks = sectionBlocks(head);
      for (let i = 0; i < blocks.length; i++) {
        const t0 = norm(blocks[i].textContent);
        const at = t0.indexOf(needle);
        if (at === -1) continue;
        const run = [blocks[i]];
        // What this first block contributes: from the snippet's head to its own end.
        let rest = hay.slice(t0.length - at).trim();
        for (let j = i + 1; rest && j < blocks.length && run.length < MAX_RUN_BLOCKS; j++) {
          const t = norm(blocks[j].textContent);
          if (!t) continue; // an empty block breaks no run
          if (rest.indexOf(t) === 0) {
            // Wholly inside the snippet: consume it and keep walking.
            run.push(blocks[j]);
            rest = rest.slice(t.length).trim();
          } else if (t.indexOf(rest) === 0) {
            // The truncated snippet tail lands inside this block: it is the last one.
            run.push(blocks[j]);
            break;
          } else {
            break; // the snippet does not continue here
          }
        }
        return run;
      }
      const across = locateAcross(blocks, needle, hay.length) || locateRow(blocks, hay);
      if (across) return across;
    }
    return [head]; // fallback: scroll to the section title
  }

  // The chunk's recorded location: `s.b` = [first, last] block numbers within its
  // section, counted the way sectionBlocks() counts them (build._BlockIndex mirrors it,
  // keep the two in sync), and `s.row` when the chunk is a linearised table row. Text
  // search guessed wrong whenever the chunk's text was not contiguous on the page (a
  // linearised row, a run of cells, a filler paragraph dropped from the middle); the
  // location does not care. It is still VERIFIED against the live text before use: a
  // browser repairs some markup differently from lxml (a <p> wrapping a <table> is
  // closed before it, adding an empty block), which shifts every later block of the
  // section, so the same-length run is tried at the nearest offset whose text holds
  // the snippet's words. Null (fall back to text search) when none does.
  // src/audit-locate.py replays this on the served catalog: keep the two in sync.
  const VERIFY_WORDS = 8;
  const WORD_RE = /[\p{L}\p{N}]{4,}/gu;
  function locateByBlocks(head, s) {
    const blocks = sectionBlocks(head);
    const first = s.b[0];
    const last = s.b[1];
    if (!(first >= 0 && last >= first)) return null;
    // The snippet is the body cut at _SEC_SNIPPET_CHARS: its last word may be partial.
    const toks = s.snippet.trim().split(/\s+/);
    const words = (toks.length > 1 ? toks.slice(0, -1).join(" ") : s.snippet)
      .toLowerCase().match(WORD_RE) || [];
    const want = words.slice(0, VERIFY_WORDS);
    const offsets = [];
    for (let d = -first; d < blocks.length - last; d++) offsets.push(d);
    offsets.sort((x, y) => Math.abs(x) - Math.abs(y));
    for (const d of offsets) {
      const run = runAt(blocks, first + d, last + d, s.row);
      if (!run) continue;
      // Space-free text, matched by substring: the chunk's text glues adjacent cells
      // ("lymphatiqueTrès") where the page has two blocks. Lowercased BEFORE the spaces
      // go: JS lowercases a word-final Greek "Σ" to "ς" only while it still ends a
      // word, so "ΕΛΛΑΣ Α.Ε." (an EMA notice's contact list) gives the snippet word
      // "ελλας" but, spaces removed first, "ελλασα.ε." on the page.
      const text = run.text.map(blockText).join("").toLowerCase().replace(/\s+/g, "");
      if (want.every((w) => text.indexOf(w) !== -1)) return run.els;
    }
    return null;
  }

  // The elements to highlight for blocks[first..last] (`els`, outermost only: a <td>
  // and the <p> inside it are both blocks) and the ones whose text verifies it (`text`;
  // a row adds its table's header row, whose labels the linearised line carries).
  function runAt(blocks, first, last, row) {
    const slice = blocks.slice(first, last + 1);
    if (row) {
      const trs = [];
      for (const b of slice) {
        const tr = b.closest("tr");
        if (tr && !trs.includes(tr)) trs.push(tr);
      }
      if (!trs.length) return null;
      const table = trs[0].closest("table");
      const header = table ? table.querySelector("tr") : null;
      const els = trs.slice();
      els.linear = true;
      return { els: els, text: header && !trs.includes(header) ? [header].concat(trs) : trs };
    }
    const els = slice.filter((b) => !slice.some((o) => o !== b && o.contains(b)));
    return { els: els, text: els };
  }

  // A block's text with a row's cells space-separated (a <tr>'s textContent glues
  // "Dose" and "50 %" into "Dose50 %").
  function blockText(el) {
    if (el.tagName !== "TR") return el.textContent + " ";
    return Array.from(el.children).map((c) => c.textContent).join(" ") + " ";
  }

  // A header-led table is embedded one row per chunk, LINEARISED by build.py's
  // _linearize_table ("Très fréquent: Troubles du métabolisme ...; Fréquent: ..."),
  // a string that never appears on the page. Rebuild each row of the section's tables
  // the same way (first <tr> = header, its direct cells only, empty cells skipped,
  // "header: value" pairs joined by "; ") and match the snippet against that. The run
  // is flagged `linear` so displayText keeps the snippet, whose headers say which
  // column each value came from.
  function locateRow(blocks, hay) {
    const tables = [];
    for (const b of blocks) {
      const t = b.closest("table");
      if (t && !tables.includes(t)) tables.push(t);
    }
    const cells = (tr) => Array.from(tr.children)
      .filter((c) => c.tagName === "TD" || c.tagName === "TH")
      .map((c) => collapseWs(c.textContent));
    for (const table of tables) {
      const rows = table.querySelectorAll("tr");
      if (rows.length < 2) continue;
      const header = cells(rows[0]);
      if (header.length < 2 || !header.some(Boolean)) continue;
      for (let r = 1; r < rows.length; r++) {
        const pairs = [];
        cells(rows[r]).forEach((v, i) => {
          if (!v) return;
          const h = header[i] || "";
          pairs.push(h ? h + ": " + v : v);
        });
        const line = norm(pairs.join("; "));
        if (line && (line.indexOf(hay) === 0 || hay.indexOf(line) === 0)) {
          const run = [rows[r]];
          run.linear = true;
          return run;
        }
      }
    }
    return null;
  }

  // A chunk built from a table kept as flat text (not header-led, e.g. an ANSM
  // side-effects table) reads "Langue noire chevelue Fréquence indéterminée ...":
  // its head spans several cells, so no single block holds the needle. Match it
  // against the single-space join of the LEAF blocks (a <td> wrapping a <p> counts
  // once), then resolve the covered cells to their table rows.
  function locateAcross(blocks, needle, span) {
    const leaves = blocks.filter((b) => !b.querySelector("p, li, td, th, dd, dt, caption"));
    const starts = [];
    let joined = "";
    for (const b of leaves) {
      const t = norm(b.textContent);
      if (joined && t) joined += " ";
      starts.push(joined.length);
      joined += t;
    }
    const at = joined.indexOf(needle);
    if (at === -1) return null;
    const end = at + span;
    const run = [];
    for (let i = 0; i < leaves.length && run.length < MAX_RUN_BLOCKS; i++) {
      const next = i + 1 < leaves.length ? starts[i + 1] : joined.length + 1;
      if (next <= at) continue; // ends before the snippet starts
      if (starts[i] >= end) break; // starts after it ends
      const el = leaves[i].closest("tr") || leaves[i];
      if (!run.includes(el)) run.push(el);
    }
    return run.length ? run : null;
  }

  // The leaf-ish block elements belonging to a section: the heading's following
  // siblings up to the next section heading. Handles both the flat ANSM layout and
  // the /eu/ layout where headings can sit inside <details class="ema-annexe">.
  function sectionBlocks(head) {
    const out = [];
    const isHeading = (el) =>
      (el.id && /^sec-\d+$/.test(el.id)) ||
      (el.classList && el.classList.contains("AmmAnnexeTitre1"));
    let el = head.nextElementSibling;
    while (el && !isHeading(el)) {
      collectLeaves(el, out);
      el = el.nextElementSibling;
    }
    // If the heading has no following siblings (it is wrapped), fall back to its
    // parent's subtree minus the heading itself.
    if (!out.length && head.parentElement) {
      for (const child of head.parentElement.children) {
        if (child !== head && !isHeading(child)) collectLeaves(child, out);
      }
    }
    return out;
  }

  function collectLeaves(el, out) {
    if (el.nodeType !== 1) return;
    const blocks = el.matches("p, li, td, th, dd, dt, caption")
      ? [el]
      : el.querySelectorAll("p, li, td, th, dd, dt, caption");
    if (blocks.length) {
      for (const b of blocks) out.push(b);
    } else {
      out.push(el); // a bare text container (e.g. a stray <div>)
    }
  }

  // --- highlighting + navigation --------------------------------------------
  function clearHits() {
    for (const el of highlighted) {
      el.classList.remove("semsearch-hit", "semsearch-current");
      el.removeAttribute("data-semrank");
    }
    highlighted = [];
    hits = [];
    current = -1;
    results.replaceChildren();
    nav.hidden = true;
    presets.hidden = false;
    fitResults(); // the nav row just left/entered the panel: re-measure the list
  }

  // The text shown for a hit: the FULL on-page passage it resolved to, i.e. EVERY block
  // of the run (chunks are small, so we show them whole rather than a truncated
  // excerpt). Showing only the first block would hide most of what was embedded, which
  // is exactly the bug locate() now fixes. When locate() fell back to the section
  // heading (a non-contiguous chunk has no paragraph run, so the single element IS the
  // heading and carries the sec-N id), there is nothing sensible to expand, so use the
  // stored snippet. A linearised table row (locateRow) keeps the snippet too: it names
  // each value's column header, which the bare row text would drop.
  function displayText(hit) {
    const first = hit.els[0];
    if (first && first.id !== hit.sec && !hit.linear) {
      const full = collapseWs(hit.els.map((el) => el.textContent).join(" "));
      if (full) return full;
    }
    return collapseWs(hit.snippet);
  }

  // The relevance badge: the blended hybrid score as a clamped percentage, small +
  // muted. Its tooltip spells out that the ranking is HYBRID, naming both halves (the
  // semantic embedding proximity AND the keyword match) so the number stays legible.
  function buildScore(hit) {
    const score = document.createElement("span");
    score.className = "semsearch-score";
    score.textContent = Math.round(Math.min(1, hit.score) * 100) + " %";
    score.title =
      "Score hybride : proximité sémantique " +
      Math.round(hit.cosine * 100) +
      " %" +
      (hit.lexical > 0
        ? ", correspondance de mots-clés " + Math.round(hit.lexical * 100) + " %"
        : ", aucun mot-clé commun");
    return score;
  }

  function renderHits() {
    // A search has run: on a wide screen the box now moves to the right margin
    // (.semsearch-used in style.css) and stays there for the rest of the visit.
    box.classList.add("semsearch-used");
    presets.hidden = hits.length > 0;
    results.replaceChildren();
    // A new ranking means the reader edited the query: start the list back at the top
    // (renderHits runs only on rank(), never on prev/next stepping, so this scrolls the
    // internal results list up on edit only, not while navigating hits).
    results.scrollTop = 0;
    for (const el of highlighted) el.classList.remove("semsearch-current");
    highlighted = [];
    let prevSec = null; // group consecutive hits that share a section heading
    hits.forEach((hit, i) => {
      hit.els.forEach((el, k) => {
        el.classList.add("semsearch-hit");
        // Floating rank badge on the passage in the text (CSS ::after reads this), so
        // its relevance rank (#1 best) is visible while scrolling the RCP, not only in
        // the list. ONE badge per hit: it goes on the run's first block, so a chunk
        // spanning three paragraphs does not print "#1" three times.
        if (k === 0) el.setAttribute("data-semrank", i + 1);
        highlighted.push(el);
      });
      const sameSection = hit.sec === prevSec;
      const li = document.createElement("li");
      if (sameSection) li.className = "semsearch-cont";
      const a = document.createElement("button");
      a.type = "button";
      a.className = "semsearch-hit-link";
      const head = document.getElementById(hit.sec);
      const title = document.createElement("strong");
      const name = document.createElement("span");
      name.className = "semsearch-hit-name";
      // Print the section heading ONCE per run of same-section hits; continuation
      // paragraphs leave it blank (a dashed divider separates them) but keep their own
      // score, which the empty flex-grow name still pushes to the right edge.
      name.textContent = sameSection ? "" : head ? head.textContent.trim() : hit.sec;
      title.append(name, buildScore(hit));
      const snip = document.createElement("span");
      snip.className = "semsearch-snippet";
      snip.textContent = displayText(hit);
      a.append(title, snip);
      // Clicking a result collapses the whole box first, THEN scrolls to the passage:
      // closing settles the layout (the panel above the content disappears) before the
      // smooth scroll, and it gets the results panel out of the reader's way so the hit
      // in the drug text is unobstructed. Prev/next nav call setCurrent() directly (they
      // must keep the box open to stay usable), so only a result CLICK collapses it.
      a.addEventListener("click", () => {
        // In the right margin the open box covers nothing, so it stays open there.
        if (!(dock && dock.wide())) box.open = false;
        setCurrent(i, true);
      });
      li.append(a);
      results.append(li);
      prevSec = hit.sec;
    });
    // When the cap bit, tell the reader at the very end of the list that more matches
    // exist, so they can refine. A plain non-clickable <li>: setCurrent()/nav index off
    // hits.length, so this trailing item is never selectable.
    if (hits.length >= MAX_RESULTS) {
      const capped = document.createElement("li");
      capped.className = "semsearch-capped";
      capped.textContent =
        MAX_RESULTS +
        " résultats affichés (maximum). Affinez votre requête pour d'autres résultats.";
      results.append(capped);
    }
    nav.hidden = hits.length === 0;
    fitResults(); // the nav row just left/entered the panel: re-measure the list
  }

  function setCurrent(i, scroll) {
    if (!hits.length) return;
    current = ((i % hits.length) + hits.length) % hits.length;
    hits.forEach((hit, j) => {
      for (const el of hit.els) el.classList.toggle("semsearch-current", j === current);
    });
    [...results.children].forEach((li, j) => {
      li.classList.toggle("semsearch-current-item", j === current);
    });
    counter.textContent = current + 1 + " / " + hits.length;
    keepInList(results.children[current]);
    if (scroll) {
      const target = hits[current].els[0]; // the run's first block is the scroll anchor
      // Open any collapsed <details> ancestor so the target is actually visible.
      let p = target.parentElement;
      while (p) {
        if (p.tagName === "DETAILS") p.open = true;
        p = p.parentElement;
      }
      // Our own scroll, even when it goes up: the Sommaire must not come back for it.
      if (dock) dock.holdHidden();
      target.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    shareHit(hits[current]);
  }

  // Scroll the results list (NOT the page) just enough to show the selected item, so
  // stepping with the arrows or the nav bar never leaves it hidden below the list's
  // fold. Rects rather than offsetTop because the list is not the items' offsetParent.
  // While the box is collapsed both rects are zero-sized, so this does nothing.
  function keepInList(li) {
    if (!li) return;
    const r = li.getBoundingClientRect();
    const c = results.getBoundingClientRect();
    if (r.top < c.top) results.scrollTop += r.top - c.top;
    else if (r.bottom > c.bottom) results.scrollTop += r.bottom - c.bottom;
  }

  // Keyboard walk through the hits: select hit i (which scrolls the drug text to it,
  // like a click) and move the focus onto its result button, so the arrow keys
  // (wired on the list below) keep stepping from there. preventScroll: the page scroll
  // belongs to setCurrent and the list scroll to keepInList, a native focus scroll
  // would fight both.
  function focusHit(i) {
    if (!hits.length) return;
    setCurrent(i, true);
    const btn = results.children[current].querySelector(".semsearch-hit-link");
    if (btn) btn.focus({ preventScroll: true });
  }

  // Put the selected passage in the URL, so a shared link lands on it. It is a
  // browser-native text fragment, "#sec-12:~:text=<first words>,<last words>": the
  // recipient's browser scrolls to the passage and highlights it with no script of
  // ours, and one that ignores the directive still jumps to the #sec-12 heading.
  // replaceState, not pushState: stepping through 25 hits must not fill Back.
  // Limits: a passage inside a collapsed /eu/ annex group is expanded by Chrome but
  // not by every browser, and the directive is invisible to location.hash, so we
  // cannot help from here.
  const FRAGMENT_WORDS = 6; // words per side; few enough to stay inside one block
  function textDirective(s) {
    // Encode the directive's own syntax characters too ("-" and "," delimit terms).
    return encodeURIComponent(s).replace(/-/g, "%2D");
  }
  function shareHit(hit) {
    // Split on ASCII whitespace only: French text is full of no-break spaces
    // ("10\u00a0mg"), and folding them into plain ones would break the browser's match.
    const words = (el) => el.textContent.split(/[ \t\r\n]+/).filter(Boolean);
    const first = words(hit.els[0]);
    const last = words(hit.els[hit.els.length - 1]);
    let frag = "#" + hit.sec;
    if (hit.els[0].id !== hit.sec && first[0]) { // not the heading fallback of locate()
      // A short lone paragraph is quoted whole; otherwise its start and end words.
      const range = hit.els.length > 1 || first.length > 2 * FRAGMENT_WORDS;
      const start = range ? first.slice(0, FRAGMENT_WORDS).join(" ") : first.join(" ");
      const end = range ? last.slice(-FRAGMENT_WORDS).join(" ") : "";
      frag += ":~:text=" + textDirective(start) + (end ? "," + textDirective(end) : "");
    }
    try {
      history.replaceState(history.state, "", location.pathname + location.search + frag);
    } catch (e) { /* sandboxed iframe or similar: sharing is a nicety */ }
  }

  prevBtn.addEventListener("click", () => {
    if (!hits.length) return;
    // From the unselected state (current = -1) "Précédent" goes to the LAST hit,
    // not second-to-last, which a bare current-1 would land on.
    setCurrent(current < 0 ? hits.length - 1 : current - 1, true);
    track("recherche-rcp-nav", { sens: "precedent" });
  });
  nextBtn.addEventListener("click", () => {
    if (!hits.length) return;
    setCurrent(current + 1, true);
    track("recherche-rcp-nav", { sens: "suivant" });
  });

  // --- input wiring ---------------------------------------------------------
  // Encoding a query is a server round-trip, so we do
  // NOT search per keystroke. Editing the text HIDES the previous results (no stale hits
  // under a changed question) and asks for a deliberate search: the reader presses
  // "Rechercher" or Enter. A long-pause auto-search is only a fallback for someone who
  // never clicks.
  const AUTO_SEARCH_MS = 1200;
  let timer = null;

  // The query text changed: drop the shown results and prompt for an explicit search.
  function onQueryEdited() {
    // Drop an in-flight search for the OLD text: left running, its answer would
    // land after this edit and repaint results for a query no longer in the box.
    if (queryController) { queryController.abort(); queryController = null; }
    if (hits.length || highlighted.length) clearHits();
    lastRanked = ""; // so the next Enter runs a search instead of stepping to a hit
    const n = input.value.trim().length;
    if (!n) setStatus("");
    else if (n < MIN_CHARS) setStatus("Tapez au moins " + MIN_CHARS + " caractères.");
    else setStatus("Appuyez sur « Rechercher » (ou Entrée).");
  }
  // Run the search now, cancelling any pending auto-search.
  function triggerSearch() { clearTimeout(timer); runSearch(); }

  input.addEventListener("input", () => {
    clearTimeout(timer);
    onQueryEdited();
    timer = setTimeout(runSearch, AUTO_SEARCH_MS); // fallback if the reader never triggers it
  });
  input.addEventListener("keydown", (e) => {
    // With the shown results still matching the text, Enter (or ArrowDown) moves the
    // focus onto the first result and jumps to its passage, from where the arrows walk
    // the list. Otherwise Enter runs the search (the usual case, since editing clears
    // the hits + lastRanked) and a second Enter then enters the results.
    const fresh = hits.length && input.value.trim() === lastRanked;
    if (e.key === "ArrowDown" && fresh) { e.preventDefault(); focusHit(0); return; }
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (fresh) { clearTimeout(timer); focusHit(0); }
    else triggerSearch();
  });
  searchBtn.addEventListener("click", triggerSearch);

  // Arrow keys on a focused result: Down/Right go to the next passage, Up/Left to the
  // previous one, each scrolling the drug text to it (focusHit). Up on the first result
  // and Escape return to the field, so the reader can rephrase without the mouse. Down
  // on the last one stays put rather than wrapping, so holding the key does not loop.
  // Enter/Space keep their native meaning on the button (a click, see renderHits).
  results.addEventListener("keydown", (e) => {
    const li = e.target.closest("li");
    const i = li ? [...results.children].indexOf(li) : -1;
    if (i < 0 || i >= hits.length) return; // the trailing "capped" note is not a hit
    if (e.key === "ArrowDown" || e.key === "ArrowRight") {
      e.preventDefault();
      if (i < hits.length - 1) focusHit(i + 1);
    } else if (e.key === "ArrowUp" || e.key === "ArrowLeft") {
      e.preventDefault();
      if (i > 0) focusHit(i - 1);
      else input.focus({ preventScroll: true });
    } else if (e.key === "Escape") {
      e.preventDefault();
      input.focus({ preventScroll: true });
    }
  });

  // --- opening the box ------------------------------------------------------
  // On a phone the box is usually opened half-way down the screen, which leaves the
  // panel (and the results below it) squeezed into the bottom sliver of the viewport.
  // The dock is sticky, so the box has a resting place (dock.restTop): scroll the page
  // so it settles there and the whole screen below it becomes reading room. Already
  // stuck (or within a pixel of it) means nothing to do.
  function scrollBoxToTop() {
    const delta = box.getBoundingClientRect().top - restTop();
    if (Math.abs(delta) > 1) window.scrollBy({ top: delta, behavior: "smooth" });
  }

  function restTop() {
    return dock ? dock.restTop(box) : 0;
  }

  // The results list is bounded so the sticky panel never outgrows the screen; the CSS
  // cap is only a static guess. Once the box is open we know the real numbers, so give
  // the list everything left under the panel's own chrome. We measure from the STICKY
  // offset rather than the live rect because scrollBoxToTop may still be animating (and
  // that offset is where the box ends up anyway). visualViewport is what shrinks when a
  // mobile keyboard opens, so the list stays fully reachable then too.
  const RESULTS_MIN_PX = 140; // never squeeze it below a couple of hits
  const RESULTS_GAP_PX = 16; // breathing room under the panel
  function fitResults() {
    if (!box.open) return;
    const vv = window.visualViewport;
    const viewH = (vv && vv.height) || window.innerHeight || 0;
    if (!viewH) return;
    // Height of everything above the list inside the box (summary, field, status, nav).
    const chrome = results.getBoundingClientRect().top - box.getBoundingClientRect().top;
    const avail = viewH - restTop() - chrome - RESULTS_GAP_PX;
    results.style.maxHeight = Math.max(RESULTS_MIN_PX, Math.round(avail)) + "px";
  }
  window.addEventListener("resize", fitResults);
  window.addEventListener("jlrcp-dock", fitResults); // the chrome slid in or out
  if (window.visualViewport) window.visualViewport.addEventListener("resize", fitResults);

  // Put the cursor in the field on opening, so the reader can type straight away. It is
  // deliberately CONDITIONAL: with results already on screen the box was most likely
  // reopened to re-read them, and on a phone focusing would throw the keyboard over half
  // of them. <details> fires `toggle` asynchronously, i.e. outside the tap's user-gesture
  // window, and mobile browsers only raise the keyboard for a focus() made inside it: so
  // the summary click drives the open itself (preventDefault + set .open) to keep the
  // focus synchronous with the tap. The "?" badge stops its own click from getting here.
  summary.addEventListener("click", (ev) => {
    if (box.open) return; // collapsing: let the browser handle it
    ev.preventDefault();
    box.open = true; // still fires `toggle` below, just asynchronously
    if (window.__TOUR_ACTIVE__) return; // the tour keeps mobile keyboards down on purpose
    if (!hits.length) input.focus({ preventScroll: true });
  });

  // Page-wide shortcuts into the field: "f" (or Shift+F, i.e. "F") like a find key,
  // and Ctrl+K (Cmd+K on a Mac) like most sites' search box. They open the box if it is
  // collapsed (its `toggle` handler below then scrolls it into place and warms the
  // index) and select the current query so typing replaces it. Plain "f" is a letter,
  // so it is ignored while the reader types in any field; Ctrl+K works from anywhere
  // and overrides the browser's own Ctrl+K (Firefox's web search). Stands down when
  // another handler already took the key, while a popup (lightbox, changelog: both
  // set aria-modal) covers the page, and during the guided tour.
  function isTypingIn(el) {
    return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  }
  function focusField() {
    box.open = true; // no-op when already open; else fires `toggle` asynchronously
    input.focus({ preventScroll: true });
    input.select();
  }
  document.addEventListener("keydown", (e) => {
    if (e.defaultPrevented || e.isComposing || window.__TOUR_ACTIVE__) return;
    if (document.querySelector('[aria-modal="true"]')) return;
    const k = (e.key || "").toLowerCase();
    const findKey = k === "f" && !e.ctrlKey && !e.metaKey && !e.altKey;
    const searchKey = k === "k" && (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey;
    if (!findKey && !searchKey) return;
    if (findKey && isTypingIn(e.target)) return;
    e.preventDefault(); // else the "f" would also be typed into the freshly focused field
    focusField();
  });

  let warmed = false;
  box.addEventListener("toggle", () => {
    placeNav();
    // A fresh open is a new search session for the "used" event (see rank()).
    if (!box.open) { usageTracked = false; return; }
    // Warm the readiness path the first time the reader opens the box (never on load).
    if (!warmed) { warmed = true; ensureReady().catch(() => {}); }
    if (window.__TOUR_ACTIVE__) return; // the tour does its own scrolling/spotlighting
    scrollBoxToTop();
    fitResults();
  });
})();
