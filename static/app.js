/*
 * Progressive enhancement only.
 *
 * Every string on this page - counts, prices, "occupée (depuis 14 min)" - is
 * produced by the server (app/render.py, mirroring laverint's CLI wording) and
 * arrives as rendered HTML. This file never formats anything: it connects the
 * event stream, swaps in the fragments it receives, and stops filter links from
 * triggering a full reload. With JavaScript off, those links still work.
 */

const filterbar = document.getElementById("filterbar");
const viewEl = document.getElementById("view");
const pill = document.getElementById("live-pill");
const pillLabel = document.getElementById("live-label");
const refresh = document.getElementById("refresh");

let source = null;
let reconnectTimer = null;
let retry = 0;

function setLive(status, label) {
  pill.dataset.state = status;
  pillLabel.textContent = label;
}

/** Current filters, read straight off the URL - the server owns their meaning. */
function streamUrl() {
  const current = new URLSearchParams(location.search);
  const out = new URLSearchParams();
  if (current.get("building")) out.set("building", current.get("building"));
  if (current.get("free")) out.set("free", current.get("free"));
  const qs = out.toString();
  return "/api/stream" + (qs ? "?" + qs : "");
}

function connect() {
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  if (source) source.close();
  setLive("connecting", "Connexion");

  source = new EventSource(streamUrl());

  source.onmessage = (event) => {
    retry = 0;
    setLive("live", "En direct");
    let fragments;
    try {
      fragments = JSON.parse(event.data);
    } catch (err) {
      return;
    }
    filterbar.innerHTML = fragments.tabs;
    viewEl.innerHTML = fragments.view;
  };

  source.onerror = () => {
    source.close();
    source = null;
    setLive("offline", "Hors ligne");
    // Exponential backoff, capped, so a sleeping phone does not hammer on wake.
    retry = Math.min(retry + 1, 5);
    reconnectTimer = setTimeout(connect, 1000 * 2 ** retry);
  };
}

/** Follow a filter link by re-pointing the stream instead of reloading. */
function navigate(href) {
  history.pushState({}, "", href);
  connect();
}

filterbar.addEventListener("click", (event) => {
  const link = event.target.closest("a.tab, a.switch");
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  navigate(link.getAttribute("href"));
});

refresh.addEventListener("click", (event) => {
  event.preventDefault();
  refresh.dataset.spinning = "true";
  // Reconnecting makes the server re-render immediately from its cache; the
  // upstream sweep runs on its own schedule and is never triggered from here.
  connect();
  setTimeout(() => delete refresh.dataset.spinning, 600);
});

window.addEventListener("popstate", connect);

// A backgrounded tab gets its stream killed; reconnect on return so the phone
// shows fresh data straight away.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !source) connect();
});

connect();
