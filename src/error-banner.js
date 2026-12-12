// Red, dismissible error banners stacked at the top of the page.
//
// A failure is shown to the reader as an explicit red banner (the real message and
// the file it came from), never only in the console nobody opens. Several errors
// stack as separate banners; an identical one bumps a "(×N)" counter instead of
// piling up, and a cap keeps a storm of distinct errors from burying the page. Each
// banner has a × to dismiss it.
//
// Loaded SYNCHRONOUSLY in every page head, right after theme.js, so its handlers are
// installed before any other script runs. The stack (#banners) is created on the
// first error, once <body> exists. Exposes window.showErrorBanner(message) so app
// code can surface its own caught errors the same way.
//
// Copied from neurarium/public/js/error-banner.js (per-site copy, see the
// diy-webapp-pref harmonization plan), with French strings and no i18n since this
// site is French only. Made with the help of Claude Code.

(function () {
  "use strict";
  var MAX_BANNERS = 6;
  // message -> { count, countEl }: a repeat bumps the counter, a dismiss frees it.
  var active = new Map();
  var container = null;

  function stack() {
    if (container) return container;
    if (!document.body) return null;
    container = document.createElement("div");
    container.id = "banners";
    document.body.prepend(container);
    return container;
  }

  function showErrorBanner(message) {
    if (!message) return;
    message = String(message);
    var root = stack();
    if (!root) {
      // An error before <body> was parsed: show it as soon as the body exists.
      document.addEventListener("DOMContentLoaded", function () { showErrorBanner(message); });
      return;
    }
    var existing = active.get(message);
    if (existing) {
      existing.count += 1;
      existing.countEl.textContent = " (×" + existing.count + ")";
      return;
    }
    if (active.size >= MAX_BANNERS) return;

    var banner = document.createElement("div");
    banner.className = "error-banner";
    banner.setAttribute("role", "alert");
    var text = document.createElement("span");
    text.textContent = message;
    var countEl = document.createElement("span");
    var close = document.createElement("button");
    close.type = "button";
    close.className = "banner-close";
    close.setAttribute("aria-label", "Fermer ce message d'erreur");
    close.textContent = "×";
    close.addEventListener("click", function () {
      banner.remove();
      active.delete(message);
    });
    banner.append(text, countEl, close);
    root.appendChild(banner);
    active.set(message, { count: 1, countEl: countEl });
  }

  // Uncaught script errors, plus failed <script>/<link> loads (capture phase, since
  // resource errors do not bubble). Images are left out: a missing figure in an RCP
  // body is not an app failure. An element marked data-optional (the umami tracker,
  // often blocked by an ad blocker) handles its own absence.
  window.addEventListener("error", function (event) {
    var el = event.target;
    if (el && el !== window && el.tagName) {
      if (el.tagName !== "SCRIPT" && el.tagName !== "LINK") return; // an <img> etc.
      if (el.dataset && el.dataset.optional) return;
      showErrorBanner("Échec du chargement : " + (el.src || el.href));
      return;
    }
    // "Script error." without a file is an opaque cross-origin error (the umami
    // tracker): nothing actionable to show.
    if (!event.filename && event.message === "Script error.") return;
    var where = event.filename
      ? " (" + event.filename.split("/").pop() + ":" + (event.lineno || 0) + ")"
      : "";
    showErrorBanner("Erreur : " + (event.message || event.error) + where);
  }, true);

  // Promise rejections nothing caught (e.g. a failed fetch that was not awaited).
  window.addEventListener("unhandledrejection", function (event) {
    var reason = event.reason;
    showErrorBanner("Erreur non gérée : " + ((reason && (reason.message || String(reason))) || reason));
  });

  window.showErrorBanner = showErrorBanner;
})();
