// Reload onto the latest deploy when the page on screen is an older build.
//
// Pages and assets are served with Cache-Control: no-cache, so a fresh load is always
// current. A stale build reaches the screen only when the browser brings back a tab it
// kept (back/forward cache, a phone's frozen tab, an installed app brought to the
// front) without loading anything. So on load, when the tab becomes visible again, when
// it is restored from the back/forward cache and when the connection comes back, this
// fetches /app-version.js past every cache and reloads if it names another version.
// Offline the fetch fails and the page keeps running.
//
// A reload keeps the view, since it lives in the URL. One sessionStorage entry
// remembers the last attempt as {version, at}, so a server that keeps answering a
// version this tab cannot load never loops: the same version is retried only after
// RETRY_MS, or at once when the connection comes back. Never reloads while the guided
// tour is on screen (window.__TOUR_ACTIVE__, set by tour.js); a later check picks it up.
//
// Adapted from neurarium/public/js/update-check.js (per-site copy, see the
// diy-webapp-pref harmonization plan). Made with the help of Claude Code.

(function () {
  "use strict";
  var TRIED_KEY = "jlrcp_update_tried";
  var MIN_INTERVAL_MS = 30000;
  var RETRY_MS = 10 * 60000;

  /** The version string an app-version.js body declares, or null. */
  function extractAppVersion(text) {
    var m = /__APP_VERSION__\s*=\s*["']([^"']+)["']/.exec(text || "");
    return m ? m[1] : null;
  }

  /** The stored last attempt {version, at}, or null when none or unreadable. */
  function readTried() {
    try {
      var v = JSON.parse(sessionStorage.getItem(TRIED_KEY));
      if (v && typeof v.version === "string") return { version: v.version, at: Number(v.at) || 0 };
    } catch (e) { /* storage blocked or garbage */ }
    return null;
  }

  /** Whether a tab running `local` should reload for `remote`. `force` (the connection
   * just came back) retries the same version without waiting RETRY_MS. */
  function shouldReload(local, remote, tried, now, force) {
    if (!local || !remote || remote === local) return false;
    if (!tried || tried.version !== remote) return true;
    return force || now - tried.at >= RETRY_MS;
  }

  var last = 0;
  function check(force) {
    var local = window.__APP_VERSION__;
    var now = Date.now();
    if (!local || (!force && now - last < MIN_INTERVAL_MS)) return;
    last = now;
    fetch("/app-version.js", { cache: "no-store" })
      .then(function (res) { return res.ok ? res.text() : null; })
      .then(function (text) {
        var remote = extractAppVersion(text);
        if (!shouldReload(local, remote, readTried(), Date.now(), force) || window.__TOUR_ACTIVE__) return;
        try {
          sessionStorage.setItem(TRIED_KEY, JSON.stringify({ version: remote, at: Date.now() }));
        } catch (e) { /* storage blocked */ }
        location.reload();
      })
      .catch(function () { /* offline: keep the page as it is */ });
  }

  check(false);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") check(false);
  });
  window.addEventListener("pageshow", function (e) { if (e.persisted) { last = 0; check(false); } });
  window.addEventListener("online", function () { check(true); });
})();
