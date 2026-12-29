// App shell: hash router, library/album/trash views, selection actions.
//
// Routes: #/library  #/favorites  #/albums  #/albums/<id>  #/people  #/people/<id>  #/trash
//         #/import  #/metrics  #/help  #/help/<topic>
// Grid routes accept ?q=<text>&tag=<name>&country=<name>&city=<name>&format=<name>; the library also
// ?kind=image|video.
// The old #/photos and #/videos routes still work (they open the library).

import { api } from "./api.js";
import { canConvert, convertItems, formatFilter, resumeConversions, setConversions } from "./convert.js";
import { exitApp } from "./exit.js";
import { canFindFaces, facesToName, findFaces, resumeFaceJobs, setDetectors } from "./facefinder.js";
import { MediaGrid } from "./grid.js";
import { filesFromDrop, importAlbum, renderImport, resumeImports, uploader } from "./importer.js";
import { renderMetrics } from "./metrics.js";
import { invalidatePeople, kindIcon, kindLabel, personForm, pickCover, renderPeople } from "./people.js";
import { editPlace, invalidatePlaces, placeFilter, shortPlace } from "./places.js";
import { themeFromOtherTab, toggleTheme } from "./theme.js";
import {
  albumToast, button, confirmDialog, debounce, dismissSticky, formatMonth, formatShortMonth, h, icon, isEnter, plural,
  promptDialog, toast, toastError,
} from "./ui.js";
import { Viewer } from "./viewer.js";

const view = document.getElementById("view");
const searchInput = document.getElementById("search");
const selectionBar = document.getElementById("selectionbar");
const selectionCount = document.getElementById("selection-count");
const selectionActions = document.getElementById("selection-actions");

let current = { grid: null, ctx: null, disposers: [] };
// Aborted on Exit, which removes every global listener below at once.
const app = new AbortController();
const listen = (target, type, fn) => target.addEventListener(type, fn, { signal: app.signal });

// Items that are in an album are left out of the library unless this is on.
const SHOW_ALBUM_ITEMS_KEY = "phobos.showAlbumItems";
let showAlbumItems = false;
try { showAlbumItems = localStorage.getItem(SHOW_ALBUM_ITEMS_KEY) === "1"; } catch { /* storage unavailable */ }
// qs() drops boolean false, so the "not in any album" filter is sent as a string.
const albumScope = () => (showAlbumItems ? {} : { in_album: "false" });

// ------------------------------------------------------------------ routing

function parseRoute() {
  const [path, query = ""] = location.hash.replace(/^#/, "").split("?");
  const [name = "library", id] = path.split("/").filter(Boolean);
  return { name, id, params: new URLSearchParams(query) };
}

/** #/photos and #/videos were separate tabs; send old links and bookmarks to the library. */
function redirectLegacyRoute(route) {
  if (route.name !== "photos" && route.name !== "videos") return route;
  const params = new URLSearchParams(route.params);
  if (route.name === "videos") params.set("kind", "video");
  const q = params.toString();
  history.replaceState(null, "", `#/library${q ? `?${q}` : ""}`);
  return parseRoute();
}

function navigateWithParams(updates) {
  const r = parseRoute();
  const grids = ["library", "favorites", "trash", "albums", "people"];
  let path = grids.includes(r.name) ? `/${r.name}${r.id ? `/${r.id}` : ""}` : "/library";
  // Searching from the album or people list searches the library.
  if ((r.name === "albums" || r.name === "people") && !r.id) path = "/library";
  const params = new URLSearchParams(r.params);
  for (const [k, v] of Object.entries(updates)) v ? params.set(k, v) : params.delete(k);
  const q = params.toString();
  history.replaceState(null, "", `#${path}${q ? `?${q}` : ""}`);
  render();
}

function dispose() {
  current.grid?.destroy();
  for (const fn of current.disposers) fn();
  current = { grid: null, ctx: null, disposers: [] };
  updateSelectionBar(null);
}

async function render() {
  dispose();
  const route = redirectLegacyRoute(parseRoute());
  searchInput.value = route.params.get("q") ?? "";
  for (const a of document.querySelectorAll("[data-nav]")) {
    const active = a.dataset.nav === route.name;
    if (active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  const q = route.params.get("q") || undefined;
  const tag = route.params.get("tag") || undefined;
  const country = route.params.get("country") || undefined;
  const city = route.params.get("city") || undefined;
  const format = route.params.get("format") || undefined;
  const search = { q, tag, country, city, format };
  const searching = q || tag || country || city || format;
  try {
    switch (route.name) {
      case "favorites":
        return await libraryView({ title: "Favorites", filter: { favorite: true, ...search }, ctx: "favorites", places: true,
          empty: emptyState("heart", searching ? "No matches." : "No favorites yet. Press F in the viewer or ♥ in the selection bar.") });
      case "trash":
        return await trashView({ q, tag });
      case "albums":
        return route.id ? await albumView(Number(route.id), search) : await albumsView();
      case "people":
        return route.id ? await personView(Number(route.id), search) : await renderPeople(view);
      case "import":
        return renderImport(view, { pickAlbum, onDispose: (fn) => current.disposers.push(fn) });
      case "help":
        return await helpView(route.id);
      case "metrics":
        return await renderMetrics(view, { onDispose: (fn) => current.disposers.push(fn) });
      default: {
        const kind = ["image", "video"].includes(route.params.get("kind")) ? route.params.get("kind") : undefined;
        const nothing = kind === "video" ? emptyState("video", "No videos yet.")
          : kind === "image" ? emptyState("photos", "No photos yet.") : welcome();
        return await libraryView({ title: tag ? `Tag: ${tag}` : "Library", filter: { ...search, kind, ...albumScope() }, ctx: "library",
          albumToggle: true, kindFilter: true, places: true, empty: searching ? emptyState("search", "No matches.") : nothing });
      }
    }
  } catch (err) {
    toastError(err);
  }
}

function emptyState(iconName, text) {
  return h("div.empty", {}, icon(iconName), h("p", { text }));
}

function welcome() {
  return h("div.empty", {}, icon("photos"),
    h("h2", { text: "Your library is empty" }),
    h("p", { text: "Drop photos and videos anywhere on this page, or import a folder." }),
    h("a.btn.primary", { href: "#/import" }, icon("import"), h("span", { text: "Import" })));
}

// ------------------------------------------------------------------ grid views

function makeGrid(filter, empty, ctx) {
  const grid = new MediaGrid({
    filter, empty,
    onOpen: (g, idx) => viewer.open(g, idx),
    onSelectionChange: (g) => updateSelectionBar(g),
  });
  current.grid = grid;
  current.ctx = ctx;
  return grid;
}

const searchMeta = (filter) => [
  filter.q ? `matching “${filter.q}”` : "",
  filter.country || filter.city ? `in ${shortPlace(filter)}` : "",
  filter.format ? `· ${filter.format.toUpperCase()} only` : "",
].filter(Boolean).join(" ");

async function libraryView({ title, filter, ctx, empty, head = [], afterTitle = null, extra = null, albumToggle = false, kindFilter = false, places = false, onTotal }) {
  // Wrapped so the message can change once we know whether albums hold everything.
  const emptyBox = h("div", {}, empty);
  const grid = makeGrid(filter, emptyBox, ctx);
  const meta = h("span.meta");
  const rail = h("nav.rail", { "aria-label": "Jump to date" });
  const clear = filter.q || filter.tag ? button("Clear search", { onclick: () => navigateWithParams({ q: "", tag: "" }) }) : null;
  const toggle = albumToggle ? albumItemsToggle() : null;
  const page = h("div.page.library", {},
    h("div", {},
      h("div.page-head", {}, ...head, h("h1", { text: title }), afterTitle, meta,
        h("div.actions", {}, kindFilter ? kindSwitch(filter.kind) : null,
          places ? placeFilter(filter, (p) => navigateWithParams(p)) : null,
          places ? formatFilter(filter.format, (format) => navigateWithParams({ format })) : null, toggle, clear)),
      extra, grid.el),
    rail);
  view.replaceChildren(page);

  const hiding = albumToggle && !showAlbumItems;
  const [timeline, inAlbums] = await Promise.all([
    grid.reset(),
    hiding ? api.timeline({ ...filter, in_album: true }) : null,
  ]);
  const total = timeline.reduce((s, t) => s + t.count, 0);
  const hidden = inAlbums?.reduce((s, t) => s + t.count, 0) ?? 0;
  meta.textContent = [plural(total, "item"), searchMeta(filter)].filter(Boolean).join(" ")
    + (hidden ? ` · ${hidden.toLocaleString()} more in albums` : "");
  onTotal?.(total);
  if (!total && hidden) {
    emptyBox.replaceChildren(emptyState("album", `Everything here is in an album. Turn on “Show items in albums” to see ${hidden === 1 ? "it" : "them"} here too.`));
  }
  buildRail(rail, timeline, (month) => grid.scrollToMonth(month));
  return grid;
}

/** All / Photos / Videos. The choice lives in the URL (?kind=), so it survives reloads. */
function kindSwitch(kind) {
  const options = [["", "All"], ["image", "Photos"], ["video", "Videos"]];
  return h("fieldset.segmented", {},
    h("legend.visually-hidden", { text: "Show" }),
    options.map(([value, label]) => h("label", {},
      h("input", {
        type: "radio", name: "kind", value, checked: (kind ?? "") === value,
        onchange: () => navigateWithParams({ kind: value }),
      }),
      h("span", { text: label }))));
}

function albumItemsToggle() {
  const input = h("input", {
    type: "checkbox", role: "switch", checked: showAlbumItems,
    onchange: () => {
      showAlbumItems = input.checked;
      try { localStorage.setItem(SHOW_ALBUM_ITEMS_KEY, showAlbumItems ? "1" : "0"); } catch { /* ignore */ }
      render();
    },
  });
  return h("label.switch", { title: "Photos and videos that are in an album are hidden here unless this is on" },
    input, h("span", { text: "Show items in albums" }));
}

/** The year and month rail. ``days`` is the grid's timeline ([{day, count}], newest first). */
function buildRail(rail, days, onJump) {
  const timeline = [];
  for (const { day, count } of days) {
    const month = day.slice(0, 7);
    if (timeline.at(-1)?.month === month) timeline.at(-1).count += count;
    else timeline.push({ month, count });
  }
  if (timeline.length < 2) { rail.replaceChildren(); return; }
  const years = new Map();
  for (const t of timeline) {
    const y = t.month.slice(0, 4);
    if (!years.has(y)) years.set(y, []);
    years.get(y).push(t);
  }
  const nodes = [];
  for (const [year, months] of years) {
    const monthBtns = months.map((t) => h("button.mon", {
      type: "button", text: formatShortMonth(t.month), title: `${formatMonth(t.month)} · ${plural(t.count, "item")}`,
      hidden: true, onclick: (e) => { markCurrent(e.currentTarget); onJump(t.month); },
    }));
    const yearBtn = h("button.year", {
      type: "button", text: year, "aria-expanded": "false",
      title: `${year} · ${plural(months.reduce((s, t) => s + t.count, 0), "item")}`,
      onclick: (e) => {
        const open = e.currentTarget.getAttribute("aria-expanded") !== "true";
        e.currentTarget.setAttribute("aria-expanded", String(open));
        for (const b of monthBtns) b.hidden = !open;
        if (open) { markCurrent(e.currentTarget); onJump(months[0].month); }
      },
    });
    nodes.push(yearBtn, ...monthBtns);
  }
  const markCurrent = (btn) => {
    for (const b of rail.querySelectorAll("[aria-current]")) b.removeAttribute("aria-current");
    btn.setAttribute("aria-current", "true");
  };
  rail.replaceChildren(...nodes);
}

async function trashView(search) {
  const filter = { trash: true, ...search };
  const empty = button("Empty trash", {
    cls: "btn danger", icon: "trash", disabled: true, // enabled once we know there's something in it
    onclick: async () => {
      if (!(await confirmDialog({ title: "Empty trash?", message: "Everything in the trash will be permanently deleted from disk. This can't be undone.", confirm: "Delete forever", danger: true }))) return;
      try {
        const r = await api.del("/api/trash");
        toast(`Deleted ${plural(r.affected, "item")}`);
        render();
      } catch (err) { toastError(err); }
    },
  });
  // A search narrows the list but "Empty trash" deletes everything, so ask the server.
  const syncEmpty = async () => {
    try {
      const { stats } = await api.get("/api/info");
      empty.disabled = !stats.trash;
      empty.title = stats.trash ? "" : "The trash is already empty";
    } catch { /* leave it as it was */ }
  };
  current.afterRemove = syncEmpty;
  await libraryView({
    title: "Trash", filter, ctx: "trash", empty: emptyState("trash", "Trash is empty."), onTotal: syncEmpty,
    extra: h("div.notice", {}, h("span", { text: "Items stay here until you delete them. Their files keep using disk space until then." }), empty),
  });
}

async function albumView(albumId, search) {
  const album = await api.get(`/api/albums/${albumId}`);
  const back = h("a.icon-btn", { href: "#/albums", "aria-label": "All albums", title: "All albums" }, icon("left"));
  const fav = albumFavoriteButton(album);
  const rename = button("Edit", {
    icon: "edit",
    onclick: async () => {
      const name = await promptDialog({ title: "Rename album", label: "Name", value: album.name });
      if (!name) return;
      try { await api.patch(`/api/albums/${albumId}`, { name }); render(); } catch (err) { toastError(err); }
    },
  });
  const describe = button("Description", {
    onclick: async () => {
      const description = await promptDialog({ title: "Album description", label: "Description", value: album.description });
      if (description === null) return;
      try { await api.patch(`/api/albums/${albumId}`, { description }); render(); } catch (err) { toastError(err); }
    },
  });
  const del = button("Delete album", {
    icon: "trash",
    onclick: async () => {
      if (!(await confirmDialog({ title: `Delete “${album.name}”?`, message: "The photos and videos stay in your library.", confirm: "Delete album", danger: true }))) return;
      try { await api.del(`/api/albums/${albumId}`); location.hash = "#/albums"; } catch (err) { toastError(err); }
    },
  });
  const faces = canFindFaces() && album.count ? button("Find faces", {
    icon: "face", title: "Find the faces in this album's photos and tag them Unknown, to name them later",
    onclick: () => findFaces({ album_id: albumId }).catch(toastError),
  }) : null;
  await libraryView({
    title: album.name, filter: { album: albumId, ...search }, ctx: "album",
    head: [back], afterTitle: fav,
    empty: emptyState("album", "This album is empty. Select photos in the library and choose “Add to album”."),
    extra: h("div", {},
      album.description ? h("p.album-desc", { text: album.description }) : null,
      h("div.row", { style: "margin-bottom:14px" }, rename, describe, faces, del)),
  });
  current.album = album;
}

async function albumsView() {
  const albums = await api.get("/api/albums");
  const create = button("New album", {
    cls: "btn primary", icon: "plus",
    onclick: async () => {
      const name = await promptDialog({ title: "New album", label: "Name", confirm: "Create" });
      if (!name) return;
      try {
        const a = await api.post("/api/albums", { name });
        location.hash = `#/albums/${a.id}`;
      } catch (err) { toastError(err); }
    },
  });
  // The heart sits beside the link rather than inside it (no buttons inside links).
  const cards = albums.map((a) => h("div.album-item", {},
    h("a.album-card", { href: `#/albums/${a.id}` },
      h("div.cover", {}, a.cover_id ? h("img", { src: `/api/media/${a.cover_id}/thumb`, alt: "", loading: "lazy" }) : icon("album")),
      h("h3", { text: a.name }),
      h("p", { text: plural(a.count, "item") + (a.first_taken_at ? ` · ${yearRange(a)}` : "") })),
    albumFavoriteButton(a, { cls: "icon-btn.album-fav" })));
  view.replaceChildren(h("div.page", {},
    h("div.page-head", {}, h("h1", { text: "Albums" }), h("span.meta", { text: plural(albums.length, "album") }), h("div.actions", {}, create)),
    albums.length ? h("div.albums", {}, cards) : emptyState("album", "No albums yet.")));
}

/** Heart toggle for an album: an outline when not a favorite, filled when it is. */
function albumFavoriteButton(album, { cls = "icon-btn" } = {}) {
  const btn = h(`button.${cls}`, { type: "button", "data-v": "favorite" }, icon("heart"));
  const sync = () => {
    const label = album.favorite ? `Remove “${album.name}” from favorites` : `Add “${album.name}” to favorites`;
    btn.setAttribute("aria-pressed", String(!!album.favorite));
    btn.setAttribute("aria-label", label);
    btn.title = album.favorite ? "Favorite album" : "Add to favorites";
  };
  sync();
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      const updated = await api.patch(`/api/albums/${album.id}`, { favorite: !album.favorite });
      album.favorite = updated.favorite;
      sync();
    } catch (err) { toastError(err); } finally { btn.disabled = false; }
  });
  return btn;
}

function yearRange(a) {
  const y1 = a.first_taken_at.slice(0, 4), y2 = a.last_taken_at.slice(0, 4);
  return y1 === y2 ? y1 : `${y1}–${y2}`;
}

async function personView(personId, search) {
  const person = await api.get(`/api/people/${personId}`);
  if (person.is_unknown) return unknownView(person, search);
  const back = h("a.icon-btn", { href: "#/people", "aria-label": "Everyone", title: "Everyone" }, icon("left"));
  const kind = h("span.kind-pill", {}, icon(kindIcon(person.kind)), h("span", { text: person.is_self ? "That's you" : kindLabel(person.kind) }));
  const edit = button("Edit", {
    icon: "edit",
    onclick: async () => {
      const form = await personForm({ title: `Edit ${person.name}`, name: person.name, kind: person.kind });
      if (!form) return;
      try {
        await api.patch(`/api/people/${personId}`, form);
        invalidatePeople();
        render();
      } catch (err) { toastError(err); }
    },
  });
  const changeCover = async () => {
    try {
      const choice = await pickCover(person);
      if (!choice || choice.media_id === person.cover_id) return;
      await api.patch(`/api/people/${personId}`, { cover_media_id: choice.media_id });
      invalidatePeople();
      toast(`${person.name}'s photo updated`);
      render();
    } catch (err) { toastError(err); }
  };
  // Their card photo, next to the name; clicking it changes it.
  const avatar = person.cover_id
    ? h("button.person-avatar", { type: "button", onclick: changeCover, "aria-label": `Change ${person.name}'s photo`, title: "Change photo" },
      h("img", { src: `/api/media/${person.cover_id}/thumb`, alt: "" }))
    : null;
  const cover = person.cover_id ? button("Change photo", { icon: "image", onclick: changeCover }) : null;
  const del = button("Remove", {
    icon: "trash",
    onclick: async () => {
      if (!(await confirmDialog({ title: `Remove “${person.name}”?`, message: "Phobos forgets the name. The photos and videos stay in your library.", confirm: "Remove", danger: true }))) return;
      try {
        await api.del(`/api/people/${personId}`);
        invalidatePeople();
        location.hash = "#/people";
      } catch (err) { toastError(err); }
    },
  });
  await libraryView({
    title: person.name, filter: { person: personId, ...search }, ctx: "person", places: true,
    head: [back, avatar].filter(Boolean),
    empty: search.q || search.tag || search.country || search.city || search.format ? emptyState("search", "No matches.")
      : emptyState(kindIcon(person.kind), `No photos of ${person.name} yet. Open a photo and press T to draw a box around their face.`),
    // "You" is built in: it can't be renamed or removed (but its photo can change).
    extra: h("div.row", { style: "margin-bottom:14px" }, kind, cover, person.is_self ? null : edit, person.is_self ? null : del),
  });
  current.person = person;
}

/**
 * The built-in "Unknown": faces found in photos that nobody has named yet. They're listed
 * one by one first ("Faces to name"), then the photos they're in.
 */
async function unknownView(person, search) {
  const back = h("a.icon-btn", { href: "#/people", "aria-label": "Everyone", title: "Everyone" }, icon("left"));
  const kind = h("span.kind-pill", {}, icon("face"), h("span", { text: "Person or pet, not named yet" }));
  const searching = search.q || search.tag || search.country || search.city || search.format;
  const how = canFindFaces()
    ? "Select photos (or open an album) and choose “Find faces”: the faces found wait here for you to name them."
    : "Faces found by a face detector wait here to be named. Set one up in the config (detectors: faces) to use it.";
  await libraryView({
    title: "Unknown", filter: { person: person.id, ...search }, ctx: "person", places: true,
    head: [back],
    empty: searching ? emptyState("search", "No matches.") : emptyState("face", `No faces to name. ${how}`),
    extra: h("div", {}, h("div.row", { style: "margin-bottom:14px" }, kind), facesToName()),
  });
  current.person = person;
}

// ------------------------------------------------------------------ help

/** One topic per page; the index on the left lists them all (#/help/<topic>). */
async function helpView(topic) {
  const page = document.getElementById("help-template").content.cloneNode(true);
  page.querySelector('[data-help="url"]').textContent = location.origin;
  const lib = page.querySelector('[data-help="library"]');
  const backups = page.querySelector('[data-help="backups"]');
  const topics = [...page.querySelectorAll(".help-page")];
  const idx = Math.max(0, topics.findIndex((t) => t.dataset.topic === topic));
  const title = (t) => t.querySelector("h2").textContent;
  const href = (t) => `#/help/${t.dataset.topic}`;
  topics.forEach((t, i) => { t.hidden = i !== idx; });
  page.querySelector("#help-index").replaceChildren(...topics.map((t, i) => h("li", {},
    h("a", { href: href(t), text: title(t), "aria-current": i === idx ? "page" : null }))));
  const prev = topics[idx - 1], next = topics[idx + 1];
  page.querySelector(".help-pager").replaceChildren(
    prev ? h("a.btn.pager-prev", { href: href(prev) }, icon("left"), h("span", {}, h("small", { text: "Previous" }), h("span", { text: title(prev) }))) : h("span"),
    h("span.pager-count", { text: `${idx + 1} of ${topics.length}` }),
    next ? h("a.btn.pager-next", { href: href(next) }, h("span", {}, h("small", { text: "Next" }), h("span", { text: title(next) })), icon("right")) : h("span"));
  const heading = topics[idx].querySelector("h2");
  view.replaceChildren(page);
  document.title = `${title(topics[idx])} · Help · Phobos`;
  current.disposers.push(() => { document.title = "Phobos"; });
  // Moving between topics: start at the top and put focus on the new topic.
  if (topic) {
    scrollTo({ top: 0 });
    heading.focus({ preventScroll: true });
  }
  try {
    const info = await api.get("/api/info");
    lib.textContent = info.library_dir_windows || info.library_dir;
    if (info.library_dir_windows) lib.title = info.library_dir;
    backups.textContent = info.backups_dir_windows || info.backups_dir;
    if (info.backups_dir_windows) backups.title = info.backups_dir;
  } catch (err) {
    lib.textContent = "~/Phobos (default)";
    backups.textContent = "~/.local/share/phobos/backups (default)";
    toastError(err);
  }
}

// ------------------------------------------------------------------ selection actions

function updateSelectionBar(grid) {
  const n = grid?.selected.size ?? 0;
  selectionBar.hidden = n === 0;
  if (!n) return;
  selectionCount.textContent = `${n} selected`;
  selectionActions.replaceChildren(...gridActions(grid, [...grid.selected]).map((a) => button(a.label, {
    icon: a.icon, cls: a.cls, title: a.key ? `${a.title ?? a.label} (${KEY_NAMES[a.key] ?? a.key.toUpperCase()})` : a.title,
    onclick: () => a.run(),
  })));
}

const KEY_NAMES = { Delete: "Del" };

/**
 * What can be done to ``sel`` (ids) in this view: the selection bar's buttons, and the
 * keyboard shortcuts on the selection or the focused thumbnail. ``key`` is the shortcut,
 * the same one the viewer uses where there is one.
 */
function gridActions(grid, sel) {
  const items = sel.map((id) => grid.index.get(id)).filter(Boolean);
  const action = (label, opts, fn) => ({ label, ...opts, run: async () => { try { await fn(); } catch (err) { toastError(err); } } });
  const actions = [];

  if (current.ctx === "trash") {
    actions.push(
      action("Restore", { icon: "restore", key: "r" }, async () => {
        await api.action(sel, "restore");
        grid.remove(sel);
        current.afterRemove?.();
        toast(`Restored ${plural(sel.length, "item")}`);
      }),
      action("Delete forever", { cls: "btn danger", icon: "trash", key: "Delete" }, async () => {
        if (!(await confirmDialog({ title: `Permanently delete ${plural(sel.length, "item")}?`, message: "The files are removed from disk. This can't be undone.", confirm: "Delete forever", danger: true }))) return;
        await api.action(sel, "purge");
        grid.remove(sel);
        current.afterRemove?.();
      }),
    );
    return actions;
  }

  const allFav = items.every((i) => i.favorite);
  actions.push(
    action(allFav ? "Unfavorite" : "Favorite", { icon: "heart", key: "f" }, async () => {
      await api.action(sel, allFav ? "unfavorite" : "favorite");
      if (allFav && current.ctx === "favorites") grid.remove(sel);
      else for (const it of items) grid.update({ ...it, favorite: !allFav });
      toast(`${allFav ? "Removed from" : "Added to"} favorites: ${plural(sel.length, "item")}`);
      grid.clearSelection();
    }),
    action("Add to album", { icon: "album", key: "a" }, async () => {
      const album = await pickAlbum();
      if (!album) return;
      const r = await api.action(sel, "add_to_album", { album_id: album.id });
      albumToast(album, { added: r.affected, count: sel.length });
      // The library only lists items outside albums (unless the toggle is on).
      if (grid.hidesAlbumItems) grid.remove(sel);
      else grid.clearSelection();
    }),
    action("Tag", { icon: "tag" }, async () => {
      const tag = await promptDialog({ title: "Add a tag", label: "Tag", confirm: "Add" });
      if (!tag) return;
      await api.action(sel, "add_tag", { tag });
      toast(`Tagged ${plural(sel.length, "item")} “${tag}”`);
      grid.clearSelection();
    }),
    action("Place", { icon: "pin", key: "p", title: "Set where these were taken" }, async () => {
      const first = items[0] ?? {};
      const shared = items.every((i) => i.country === first.country && i.city === first.city);
      const answer = await editPlace({
        title: sel.length === 1 ? "Where was this taken?" : `Where were these ${sel.length.toLocaleString()} taken?`,
        current: shared ? first : {},
        canReset: items.some((i) => i.place_source === "manual"),
      });
      if (!answer) return;
      const r = answer.reset ? await api.action(sel, "reset_place") : await api.action(sel, "set_place", { place: answer.place });
      invalidatePlaces();
      toast(answer.reset ? `Back to the GPS place for ${plural(r.affected, "item")}` : `Place set for ${plural(r.affected, "item")}`);
      render(); // filters and the place menu change
    }),
  );
  if (canConvert(items)) {
    actions.push(action("Convert", { icon: "convert", title: "Save these in another file format (the originals go to the Trash)" }, async () => {
      if (await convertItems(items)) grid.clearSelection();
    }));
  }
  const photos = items.filter((i) => i.kind === "image").map((i) => i.id);
  if (canFindFaces() && photos.length) {
    actions.push(action("Find faces", { icon: "face", title: "Find the faces in these photos and tag them Unknown, to name them later" }, async () => {
      await findFaces({ ids: photos });
      grid.clearSelection();
    }));
  }
  if (current.ctx === "person" && current.person) {
    const person = current.person;
    if (sel.length === 1 && !person.is_unknown) {
      actions.push(action("Use as photo", { icon: "image", title: `Show this on ${person.name}'s card` }, async () => {
        await api.patch(`/api/people/${person.id}`, { cover_media_id: sel[0] });
        invalidatePeople();
        toast(`${person.name}'s photo updated`);
        grid.clearSelection();
      }));
    }
    const [label, title] = person.is_unknown
      ? ["Untag unknown faces", "Untag the faces still to be named in these photos"]
      : [`Not ${person.name}`, `${person.name} isn't in these`];
    actions.push(action(label, { icon: "close", title }, async () => {
      await api.action(sel, "remove_person", { person_id: person.id });
      invalidatePeople();
      grid.remove(sel);
      if (person.is_unknown) render(); // the faces to name change too
    }));
  }
  if (current.ctx === "album" && current.album) {
    const album = current.album;
    if (sel.length === 1) {
      actions.push(action("Use as cover", { icon: "image" }, async () => {
        await api.patch(`/api/albums/${album.id}`, { cover_media_id: sel[0] });
        toast("Album cover updated");
        grid.clearSelection();
      }));
    }
    actions.push(action("Remove from album", { icon: "close" }, async () => {
      await api.action(sel, "remove_from_album", { album_id: album.id });
      grid.remove(sel);
    }));
  }
  actions.push(action("Trash", { icon: "trash", key: "Delete" }, async () => {
    await api.action(sel, "trash");
    grid.remove(sel);
    toast(`Moved ${plural(sel.length, "item")} to trash`, { action: "Undo", onAction: () => restore(sel) });
  }));
  return actions;
}

/** F, A, P, Del... on the selection, or on the focused thumbnail when nothing is selected. */
function gridShortcut(e) {
  const grid = current.grid;
  if (!grid || e.ctrlKey || e.metaKey || e.altKey) return false;
  const sel = grid.selecting ? [...grid.selected] : grid.focused ? [grid.focused.id] : [];
  if (!sel.length) return false;
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  const found = gridActions(grid, sel).find((a) => a.key === key);
  if (!found) return false;
  e.preventDefault();
  // Favoriting redraws the tile and trashing removes it: keep focus on it, or on its neighbor.
  const id = grid.focused?.id;
  const tiles = id ? [...grid.el.querySelectorAll(".tile")] : [];
  const at = tiles.indexOf(grid.tileFor(id));
  const neighbors = at < 0 ? [] : [...tiles.slice(at + 1), ...tiles.slice(0, at).reverse()];
  found.run().then(() => {
    if (!id || grid !== current.grid || document.activeElement?.closest?.(".tile")) return;
    (grid.tileFor(id) ?? neighbors.find((t) => t.isConnected))?.focus({ preventScroll: true });
  });
  return true;
}

async function restore(ids) {
  try {
    await api.action(ids, "restore");
    render();
  } catch (err) { toastError(err); }
}

listen(document.querySelector('[data-sel="clear"]'), "click", () => current.grid?.clearSelection());

// ------------------------------------------------------------------ album picker

const ALBUM_MATCHES = 5;

/**
 * @param {{contains?: number[], create?: boolean, title?: string}} opts
 *   contains: albums the item is already in (marked, not hidden);
 *   create: false returns just {name} for a new album, for the caller to create later
 */
async function pickAlbum({ contains = [], create = true, title = "Add to album" } = {}) {
  const d = document.getElementById("album-picker");
  const list = d.querySelector("#album-choices");
  const matches = d.querySelector("#album-matches");
  const nameInput = d.querySelector("#album-new-name");
  const newBtn = d.querySelector("#album-new-btn");
  const albums = await api.get("/api/albums");
  d.querySelector("#album-picker-title").textContent = title;
  const already = new Set(contains);
  const row = (a) => h("button", { type: "submit", value: `a:${a.id}` },
    a.cover_id ? h("img", { src: `/api/media/${a.cover_id}/thumb`, alt: "" }) : h("span.ph"),
    h("span", {}, h("strong", { text: a.name }),
      h("small", { text: plural(a.count, "item") + (already.has(a.id) ? " · already in here" : "") })),
    already.has(a.id) ? icon("check") : null);
  nameInput.value = "";
  list.replaceChildren(...albums.map(row));
  rovingTabs(list);
  if (!albums.length) list.append(h("p", { text: "No albums yet - create one below." }));

  // Like a search box: albums whose name has what's typed so far show under the name field,
  // and picking one adds to it instead of creating a new album.
  const showMatches = () => {
    const q = nameInput.value.trim().toLocaleLowerCase();
    const found = q ? albums.filter((a) => a.name.toLocaleLowerCase().includes(q)) : [];
    // The album with exactly this name first, then the ones that start with it.
    const rank = (a) => { const n = a.name.toLocaleLowerCase(); return n === q ? 0 : n.startsWith(q) ? 1 : 2; };
    found.sort((a, b) => rank(a) - rank(b));
    matches.replaceChildren(...found.slice(0, ALBUM_MATCHES).map(row));
    rovingTabs(matches);
    matches.hidden = !found.length;
    newBtn.textContent = found.some((a) => rank(a) === 0) ? (create ? "Add" : "Choose") : create ? "Create & add" : "Use new album";
  };
  nameInput.oninput = showMatches;
  showMatches();

  const result = new Promise((resolve) => d.addEventListener("close", () => {
    const v = d.returnValue;
    d.returnValue = "";
    resolve(v);
  }, { once: true }));
  d.showModal();
  (albums.length ? list.querySelector("button") : nameInput).focus();
  const value = await result;
  if (value.startsWith("a:")) return albums.find((a) => a.id === Number(value.slice(2)));
  const name = nameInput.value.trim();
  if (value !== "new" || !name) return null;
  // Typing the name of an existing album adds to it instead of creating a twin.
  return albums.find((a) => a.name.toLocaleLowerCase() === name.toLocaleLowerCase())
    ?? (create ? { ...(await api.post("/api/albums", { name })), created: true } : { name });
}

// Roving tabindex: only one album of a list is a Tab stop; arrows move between albums.
function rovingTabs(list) {
  list.querySelectorAll("button").forEach((b, i) => { b.tabIndex = i ? -1 : 0; });
}

// Enter in the name field would "submit" with the form's first submit button - the first album.
// Create the album instead, and do nothing while the name is blank. Down arrow goes to the matches.
listen(document.getElementById("album-new-name"), "keydown", (e) => {
  if (e.key === "ArrowDown") {
    const first = document.querySelector("#album-matches:not([hidden]) button");
    if (first) { e.preventDefault(); first.focus(); }
    return;
  }
  if (!isEnter(e)) return;
  e.preventDefault();
  if (e.currentTarget.value.trim()) document.getElementById("album-picker").close("new");
});

for (const id of ["album-choices", "album-matches"]) {
  listen(document.getElementById(id), "keydown", (e) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (!step && e.key !== "Home" && e.key !== "End") return;
    const buttons = [...e.currentTarget.querySelectorAll("button")];
    const i = buttons.indexOf(e.target.closest("button"));
    if (i < 0) return;
    e.preventDefault(); // keep the list from scrolling on its own
    // Up from the first match goes back to the name field.
    if (id === "album-matches" && i === 0 && e.key === "ArrowUp") {
      document.getElementById("album-new-name").focus();
      return;
    }
    const next = buttons[e.key === "Home" ? 0 : e.key === "End" ? buttons.length - 1
      : Math.min(Math.max(i + step, 0), buttons.length - 1)];
    buttons[i].tabIndex = -1;
    next.tabIndex = 0;
    next.focus();
    next.scrollIntoView({ block: "nearest" });
  });
}

// ------------------------------------------------------------------ viewer

const viewer = new Viewer({
  pickAlbum,
  onChange: (item, grid) => {
    if (!grid) return;
    if (grid === current.grid && current.ctx === "favorites" && !item.favorite) return; // keep it while viewing; gone on next load
    grid.update(item);
  },
  onRemove: (ids, grid) => { grid?.remove(ids); if (grid === current.grid) current.afterRemove?.(); },
  onRestore: (ids) => restore(ids),
});

// ------------------------------------------------------------------ global wiring

const ZOOM_KEY = "phobos.zoom";
const zoom = document.getElementById("zoom");
const applyZoom = (v) => document.documentElement.style.setProperty("--tile", `${v}px`);
try { zoom.value = localStorage.getItem(ZOOM_KEY) ?? zoom.value; } catch { /* storage unavailable */ }
applyZoom(zoom.value);
listen(zoom, "input", () => {
  applyZoom(zoom.value);
  current.grid?.layout();
  try { localStorage.setItem(ZOOM_KEY, zoom.value); } catch { /* ignore */ }
});

const onSearch = debounce(() => navigateWithParams({ q: searchInput.value.trim() }), 300);
listen(searchInput, "input", onSearch);
listen(document.getElementById("search-form"), "submit", (e) => {
  e.preventDefault();
  navigateWithParams({ q: searchInput.value.trim() });
});

listen(document, "keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;
  const typing = e.target.closest?.("input, textarea, select, [contenteditable]");
  if (e.key === "Escape" && current.grid?.selecting) current.grid.clearSelection();
  else if (!typing && gridShortcut(e)) { /* handled */ }
  else if (e.key === "/" && !typing) { e.preventDefault(); searchInput.focus(); }
  else if ((e.ctrlKey || e.metaKey) && e.key === "a" && !typing && current.grid) {
    e.preventDefault();
    for (const it of current.grid.items) current.grid.selected.add(it.id);
    for (const t of current.grid.el.querySelectorAll(".tile")) t.setAttribute("aria-pressed", "true");
    current.grid.el.classList.add("selecting");
    updateSelectionBar(current.grid);
  }
});

// Drop files anywhere to import them.
const overlay = document.getElementById("drop-overlay");
let dragDepth = 0;
const hasFiles = (e) => e.dataTransfer?.types.includes("Files");
listen(window, "dragenter", (e) => { if (hasFiles(e)) { dragDepth++; overlay.hidden = false; } });
listen(window, "dragleave", (e) => { if (hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; overlay.hidden = true; } });
listen(window, "dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
listen(window, "drop", async (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  overlay.hidden = true;
  const album = importAlbum(); // the one picked when dropping; reading folders takes a moment
  const files = await filesFromDrop(e.dataTransfer);
  uploader.add(files, album);
  if (parseRoute().name !== "import") location.hash = "#/import";
});

listen(window, "phobos:library-changed", () => {
  invalidatePlaces(); // new imports may come from new places
  if (["library", "photos", "videos", "favorites"].includes(parseRoute().name) && !current.grid?.selecting) render();
});
listen(window, "hashchange", render);
listen(document.querySelector(".skip-link"), "click", (e) => {
  e.preventDefault(); // the #hash is the router's: following the link would open the library
  view.focus();
});
// Going to another tab closes the results waiting to be read (moving within one doesn't).
let lastTab = parseRoute().name;
listen(window, "hashchange", () => {
  const tab = parseRoute().name;
  if (tab !== lastTab) dismissSticky();
  lastTab = tab;
});
// A conversion finished: the converted copies take the originals' places.
listen(window, "phobos:converted", () => {
  invalidatePeople();
  if (current.grid && !current.grid.selecting) render();
});
// A face-finding job finished: People and Unknown's page show what it found.
listen(window, "phobos:faces-found", () => {
  if (parseRoute().name === "people" && !current.grid?.selecting) render();
});
// Other modules (e.g. the duplicates list) open items in the viewer with a grid-like list.
listen(window, "phobos:view", (e) => viewer.open(e.detail.grid, e.detail.index));

listen(document.getElementById("theme-btn"), "click", toggleTheme);
listen(window, "storage", themeFromOtherTab);
listen(document.getElementById("exit-btn"), "click", () => exitApp(() => {
  dispose(); // stops the current view's timers (e.g. import progress polling)
  app.abort();
}));
// The actions offered depend on what this computer can do (a face detector, converting).
api.get("/api/info").then((info) => {
  setDetectors(info);
  setConversions(info);
}).catch(() => { /* those actions stay off */ }).finally(() => {
  render();
  resumeFaceJobs();
  resumeConversions();
  resumeImports();
});
