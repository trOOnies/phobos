// Metrics tab: library overview (tiles, items per year, file types, cameras, date
// sources) and the cleanup tool (black borders to crop, several screens, posts, blank/broken shots, empty,
// small and low-resolution files, short videos, the largest files).

import { api, qs } from "./api.js";
import { CompareDialog } from "./compare.js";
import { screenNames, sideBySide } from "./editor.js";
import {
  button, confirmDialog, formatBytes, formatDuration, formatLongDate, h, icon, plural, progressBar, toast, toastError,
} from "./ui.js";

const SMALL_KEY = "phobos.cleanup.smallKb";
const SMALL_OPTIONS = [20, 50, 100, 500];
const LIST_LIMIT = 200;
const BUSY_DELAY = 150; // ms before a running heuristic shows its progress (no flash when it's quick)
// Categories whose items can all be cropped at once: each has a single box to keep.
const BULK_CROP = {
  croppable: { what: "The black borders are cut off.", title: "Cut the black border off the selected photos (the originals go to the Trash)" },
  post: { what: "Only the picture of each post is kept.", title: "Keep just the picture of each selected post (the originals go to the Trash)" },
};
// A post is two things in one (the picture and the app around it): trashing it drops both.
const TRASH_LABEL = { post: "Trash both" };
const AFTER_LABEL = { croppable: "Without the border", post: "Just the picture" };
let compare = null; // the before / after dialog, made when first needed
const DATE_SOURCES = {
  exif: "Camera (EXIF)", video: "Video file", filename: "File name",
  file: "Modified time", manual: "Set by you",
};

export async function renderMetrics(view, { onDispose }) {
  let alive = true;
  onDispose(() => { alive = false; });

  const overview = h("div.metrics-overview", {}, h("p.loading", { text: "Loading…" }));
  const cleanup = new Cleanup(() => alive, () => loadOverview());
  view.replaceChildren(h("div.page.metrics", {},
    h("div.page-head", {}, h("h1", { text: "Metrics" }), h("span.meta", { text: "Your library at a glance" })),
    overview,
    cleanup.el));

  async function loadOverview() {
    try {
      const m = await api.get("/api/metrics");
      if (alive) overview.replaceChildren(...overviewNodes(m));
    } catch (err) { toastError(err); }
  }
  await Promise.all([loadOverview(), cleanup.start()]);
}

// ------------------------------------------------------------------ overview

function overviewNodes(m) {
  const t = m.totals;
  const items = t.photos + t.videos;
  const bytes = t.photo_bytes + t.video_bytes;
  const pct = (n) => (items ? `${Math.round((n / items) * 100)}%` : "–");
  const tiles = [
    tile("Photos", t.photos.toLocaleString(), formatBytes(t.photo_bytes)),
    tile("Videos", t.videos.toLocaleString(), formatBytes(t.video_bytes)),
    tile("Library size", formatBytes(bytes), m.disk ? `${formatBytes(m.disk.free)} free on this drive` : ""),
    tile("In albums", pct(t.in_albums), `${plural(t.in_albums, "item")} in ${plural(t.albums, "album")}`),
    tile("Favorites", t.favorites.toLocaleString(), pct(t.favorites) + " of the library"),
    tile("Tagged", t.tagged.toLocaleString(), plural(t.tags, "different tag")),
    tile("With a place", t.with_place.toLocaleString(), `${pct(t.with_place)} · ${t.with_location.toLocaleString()} with GPS`),
    tile("People & pets", t.people.toLocaleString(), `in ${plural(t.with_people, "item")}`, "#/people"),
    tile("Trash", t.trash.toLocaleString(), t.trash ? `${formatBytes(t.trash_bytes)} to free up` : "Empty", "#/trash"),
    deletedTile(m.savings.deleted, t),
    savedTile(m.savings),
  ];
  const span = t.oldest ? `${formatLongDate(t.oldest)} – ${formatLongDate(t.newest)}` : "";
  return [
    h("div.tiles-row", {}, tiles),
    h("div.metrics-grid", {},
      h("section.card.wide", {},
        h("h2", { text: "Items per year" }),
        span ? h("p.chart-sub", { text: `Photos and videos by the year they were taken · ${span}` }) : null,
        yearChart(m.by_year)),
      h("section.card", {}, h("h2", { text: "File types" }),
        hbars(m.by_type.map((r) => ({ label: typeLabel(r.mime), value: r.count, note: formatBytes(r.bytes) })))),
      h("section.card", {}, h("h2", { text: "Cameras" }),
        m.cameras.length
          ? hbars(m.cameras.map((r) => ({ label: r.camera, value: r.count })))
          : h("p.muted", { text: "No camera information in your files." })),
      h("section.card", {}, h("h2", { text: "Top countries" }),
        m.countries.length
          ? hbars(m.countries.map((r) => ({ label: r.country, value: r.count })))
          : h("p.muted", { text: "No places yet. Photos with GPS get one automatically; you can also set it in the viewer." })),
      h("section.card", {}, h("h2", { text: "Where the dates come from" }),
        hbars(m.date_sources.map((r) => ({ label: DATE_SOURCES[r.source] ?? r.source, value: r.count }))),
        h("p.card-note", { text: "Dates from the file name or modified time are guesses. Fix them in the viewer's details." })),
      savingsCard(m.savings)),
  ];
}

// ------------------------------------------------------------------ space deleted and saved

/** Like formatBytes, but a crop that came out bigger than its original can go below zero. */
function signedBytes(n) {
  return n < 0 ? `−${formatBytes(-n)}` : formatBytes(n);
}

/** Everything deleted for good from the Trash, however it got there, at its full size. */
function deletedTile(d, t) {
  const pending = t.trash ? `${formatBytes(t.trash_bytes)} more when you empty the Trash` : "";
  const sub = pending || (d.items ? `${plural(d.items, "item")} deleted for good` : "Nothing deleted for good yet");
  return tile("Storage deleted", formatBytes(d.bytes), sub, pending ? "#/trash" : undefined);
}

/** What Clean up and converting saved, net of the copies kept instead. */
function savedTile(s) {
  const pending = s.pending.bytes > 0 ? `${formatBytes(s.pending.bytes)} more when you empty the Trash` : "";
  if (!s.freed.items) {
    return tile("Heuristics savings", "0 B", pending || "Nothing removed with Clean up or converted yet", pending ? "#/trash" : undefined);
  }
  return tile("Heuristics savings", signedBytes(s.freed.bytes),
    pending || `${plural(s.freed.items, "item")} cleaned up or converted`, pending ? "#/trash" : undefined);
}

/** Where the heuristics savings came from, by cleanup category (and converting): freed for good, plus what's still in the Trash. */
function savingsCard(s) {
  if (!s.by_category.length) return null;
  const rows = s.by_category
    .map((c) => ({ ...c, total: c.freed.bytes + c.pending.bytes }))
    .sort((a, b) => b.total - a.total);
  const max = Math.max(1, ...rows.map((r) => r.total));
  const note = [];
  if (s.since) note.push(`Counting since ${formatLongDate(s.since)}.`);
  if (s.pending.items) {
    const one = s.pending.items === 1;
    note.push(`${plural(s.pending.items, "item")} removed with Clean up or converted ${one ? "is" : "are"} still in the Trash and ${one ? "keeps" : "keep"} using space until you empty it.`);
  }
  return h("section.card", {},
    h("h2", { text: "Heuristics savings" }),
    h("ul.hbars.savings", {}, rows.map((r) => {
      const parts = [];
      if (r.freed.items) parts.push(`${signedBytes(r.freed.bytes)} freed`);
      if (r.pending.items) parts.push(`${signedBytes(r.pending.bytes)} in Trash`);
      const title = `${r.label}: ${plural(r.freed.items, "item")} deleted, ${plural(r.pending.items, "item")} in the Trash`;
      return h("li", { title },
        h("span.hbar-label", { text: r.label }),
        h("span.hbar-track", {},
          h("span.hbar-fill", { style: `width:${Math.max(0, r.freed.bytes) / max * 100}%` }),
          h("span.hbar-fill.pending", { style: `width:${Math.max(0, r.pending.bytes) / max * 100}%` })),
        h("span.hbar-value", { text: parts.join(" · ") }));
    })),
    note.length ? h("p.card-note", { text: note.join(" ") }) : null);
}

function tile(label, value, sub, href) {
  return h(href ? "a.stat" : "div.stat", { href },
    h("span.stat-label", { text: label }), h("strong.stat-value", { text: value }),
    sub ? h("span.stat-sub", { text: sub }) : null);
}

function typeLabel(mime) {
  const sub = mime.split("/")[1] ?? mime;
  const names = { jpeg: "JPEG", png: "PNG", heic: "HEIC", heif: "HEIF", webp: "WebP", gif: "GIF", tiff: "TIFF",
    avif: "AVIF", bmp: "BMP", mp4: "MP4 video", quicktime: "MOV video", webm: "WebM video",
    "x-matroska": "MKV video", "x-msvideo": "AVI video", "3gpp": "3GP video", "mp2t": "MTS video" };
  return names[sub] ?? sub.toUpperCase();
}

/** Single-series horizontal bars; the value sits at the bar's end in text ink. */
function hbars(rows) {
  if (!rows.length) return h("p.muted", { text: "Nothing yet." });
  const max = Math.max(...rows.map((r) => r.value));
  return h("ul.hbars", {}, rows.map((r) => h("li", {},
    h("span.hbar-label", { text: r.label, title: r.label }),
    h("span.hbar-track", {}, h("span.hbar-fill", { style: `width:${Math.max(1, (r.value / max) * 100)}%` })),
    h("span.hbar-value", { text: r.value.toLocaleString() + (r.note ? ` · ${r.note}` : "") }))));
}

function niceMax(v) {
  if (v <= 4) return 4;
  const mag = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * mag >= v) return m * mag;
  return 10 * mag;
}

/** Items per year: one series (columns), hover/focus tooltip, table view. */
function yearChart(rows) {
  if (!rows.length) return h("p.muted", { text: "Nothing imported yet." });
  const totals = rows.map((r) => r.photos + r.videos);
  const top = niceMax(Math.max(...totals));
  const peak = totals.indexOf(Math.max(...totals));
  const every = Math.ceil(rows.length / 14); // thin out year labels on long timelines
  const tip = h("div.chart-tip", { hidden: true });
  const plot = h("div.chart-plot", {},
    [0, 0.5, 1].map((f) => h("div.gridline", { style: `bottom:${f * 100}%` },
      h("span", { text: (top * f).toLocaleString() }))));
  const cols = h("div.chart-cols");
  const labels = h("div.chart-labels");
  rows.forEach((r, i) => {
    const total = totals[i];
    const text = `${r.year}: ${plural(total, "item")} (${plural(r.photos, "photo")}, ${plural(r.videos, "video")}) · ${formatBytes(r.bytes)}`;
    const col = h("div.chart-col", { tabindex: 0, "aria-label": text },
      h("span.chart-bar", { style: `height:${(total / top) * 100}%` },
        i === peak ? h("span.chart-peak", { text: total.toLocaleString() }) : null));
    const show = () => {
      tip.replaceChildren(h("strong", { text: r.year }),
        h("span", { text: `${plural(r.photos, "photo")} · ${plural(r.videos, "video")}` }),
        h("span", { text: formatBytes(r.bytes) }));
      tip.hidden = false;
      const x = col.offsetLeft + col.offsetWidth / 2;
      tip.style.left = `${x}px`;
      col.classList.add("on");
    };
    const hide = () => { tip.hidden = true; col.classList.remove("on"); };
    col.addEventListener("pointerenter", show);
    col.addEventListener("pointerleave", hide);
    col.addEventListener("focus", show);
    col.addEventListener("blur", hide);
    cols.append(col);
    labels.append(h("span", { text: i % every === 0 || i === rows.length - 1 ? r.year : "" }));
  });
  plot.append(cols, tip);
  const table = h("details.chart-table", {}, h("summary", { text: "Show as a table" }),
    h("table", {},
      h("thead", {}, h("tr", {}, ["Year", "Photos", "Videos", "Size"].map((c) => h("th", { scope: "col", text: c })))),
      h("tbody", {}, rows.map((r) => h("tr", {},
        h("th", { scope: "row", text: r.year }), h("td", { text: r.photos.toLocaleString() }),
        h("td", { text: r.videos.toLocaleString() }), h("td", { text: formatBytes(r.bytes) }))))));
  return h("div.chart", {}, plot, labels, table);
}

// ------------------------------------------------------------------ cleanup

class Cleanup {
  constructor(isAlive, onChanged) {
    this.isAlive = isAlive;
    this.onChanged = onChanged; // something was trashed or cropped: refresh the overview
    this.summary = null;
    this.category = null;
    this.selected = new Set();
    this.list = null;
    this.analysing = false;
    this.paused = false;
    try { this.smallKb = Number(localStorage.getItem(SMALL_KEY)) || 50; } catch { this.smallKb = 50; }

    // Checking photos (black borders, screens, posts, blank, broken): one bar, so it glides along.
    this.checkBar = progressBar("Checking photos", 0);
    this.checkText = h("span");
    this.checkToggle = h("span");
    this.progress = h("div.analysis", { hidden: true },
      h("div.row", {}, this.checkText, this.checkToggle), this.checkBar.el);
    // A longer action on several items (cropping), with its own progress.
    this.taskText = h("span", { "aria-live": "polite" });
    this.taskBar = progressBar("Progress");
    this.task = h("div.analysis", { hidden: true }, this.taskText, this.taskBar.el);
    this.chips = h("div.cleanup-chips", { role: "group", "aria-label": "What to look for" });
    this.panel = h("div.cleanup-panel");
    const small = h("select", { "aria-label": "Very small means under" },
      SMALL_OPTIONS.map((kb) => h("option", { value: kb, text: `${kb} KB`, selected: kb === this.smallKb })));
    small.addEventListener("change", () => {
      this.smallKb = Number(small.value);
      try { localStorage.setItem(SMALL_KEY, String(this.smallKb)); } catch { /* ignore */ }
      this.refresh(true);
    });
    this.el = h("section.card.cleanup", { "aria-labelledby": "cleanup-title" },
      h("div.cleanup-head", {},
        h("div", {},
          h("h2", { id: "cleanup-title", text: "Clean up" }),
          h("p", { text: "Things you might not want to keep. Nothing is deleted from here: whatever you remove goes to the Trash first." })),
        h("label.cleanup-option", {}, h("span", { text: "“Very small” means under" }), small)),
      this.progress, this.chips, this.task, this.panel);
  }

  async start() {
    await this.refresh();
    if (this.summary?.analysis.pending) this.analyse();
  }

  async refresh(reloadList = false) {
    try {
      this.summary = await api.get(`/api/cleanup${qs({ small_kb: this.smallKb })}`);
    } catch (err) { toastError(err); return; }
    if (!this.isAlive()) return;
    const cats = this.summary.categories;
    // First visit: open the first category with something in it; afterwards keep the user's pick.
    if (!cats.some((c) => c.id === this.category)) this.category = (cats.find((c) => c.count) ?? cats[0]).id;
    this.#drawChips();
    this.#drawProgress();
    if (reloadList || !this.list || this.list.category !== this.category) await this.#loadList();
  }

  // ---------------------------------------------------------------- analysis

  async analyse() {
    if (this.analysing) return;
    this.analysing = true;
    this.paused = false;
    this.#drawProgress();
    let rounds = 0;
    try {
      while (this.isAlive() && !this.paused) {
        const r = await api.post("/api/analysis/run");
        this.summary.analysis.pending = r.remaining;
        this.#drawProgress();
        if (!r.remaining) break;
        if (++rounds % 4 === 0) await this.refresh(); // counts fill in as we go
      }
    } catch (err) {
      toastError(err);
    } finally {
      this.analysing = false;
    }
    if (this.isAlive()) await this.refresh(true);
  }

  #drawProgress() {
    const a = this.summary?.analysis;
    if (!a || (!a.pending && !this.analysing)) { this.progress.hidden = true; return; }
    const done = a.total - a.pending;
    this.checkText.textContent = this.analysing
      ? `Looking at your photos for black borders, several screens, posts, blank and broken shots… ${done.toLocaleString()} of ${a.total.toLocaleString()}`
      : `${plural(a.pending, "photo")} not checked yet for black borders, several screens, posts, blank and broken shots.`;
    this.checkToggle.replaceChildren(this.analysing
      ? button("Pause", { cls: "btn small", onclick: () => { this.paused = true; } })
      : button("Continue", { cls: "btn small", onclick: () => this.analyse() }));
    this.checkBar.set(a.total ? done / a.total : 1);
    this.progress.hidden = false;
  }

  // ---------------------------------------------------------------- categories

  #drawChips() {
    this.chips.replaceChildren(...this.summary.categories.map((c) => h("button.chip-btn", {
      type: "button", "aria-pressed": String(c.id === this.category), title: c.description,
      onclick: () => { this.category = c.id; this.#drawChips(); this.#loadList(); },
    }, h("span", { text: c.label }), h("span.count", { text: c.count.toLocaleString() }))));
  }

  async #loadList() {
    const cat = this.summary.categories.find((c) => c.id === this.category);
    // Running the heuristic can take a moment on a big library: show it's at work.
    const busy = setTimeout(() => {
      if (this.isAlive() && this.category === cat.id) this.#drawSearching(cat);
    }, BUSY_DELAY);
    let page;
    try {
      page = await api.get(`/api/cleanup/${cat.id}${qs({ small_kb: this.smallKb, limit: LIST_LIMIT })}`);
    } catch (err) {
      toastError(err);
      if (this.isAlive() && this.category === cat.id && this.panel.hasAttribute("aria-busy")) {
        this.panel.removeAttribute("aria-busy");
        this.panel.replaceChildren(h("p.muted", { text: "Couldn't look for these. Pick the category again to retry." }));
      }
      return;
    } finally { clearTimeout(busy); }
    if (!this.isAlive() || this.category !== cat.id) return;
    this.selected.clear();
    this.list = new CleanupList(cat.id, page.items, (ids) => this.#removed(ids), this.selected);
    this.#drawPanel(cat, page.total);
  }

  #drawSearching(cat) {
    const bar = progressBar(`Finding ${cat.label.toLowerCase()}`);
    this.panel.setAttribute("aria-busy", "true");
    this.panel.replaceChildren(
      h("p.cleanup-desc", {}, h("strong", { text: cat.label }), " – ", cat.description),
      h("div.analysis.cleanup-searching", {},
        h("span", { text: `Finding ${cat.label.toLowerCase()}…` }), bar.el));
  }

  /** Show a running action ("Cropping 3 of 12…"); ``text`` null hides it. */
  #showTask(text, fraction = null) {
    this.task.hidden = text === null;
    this.panel.inert = text !== null; // no second action while one is running
    if (text === null) return;
    this.taskText.textContent = text;
    this.taskBar.el.setAttribute("aria-label", text);
    this.taskBar.set(fraction);
  }

  #drawPanel(cat, total) {
    this.panel.removeAttribute("aria-busy");
    const list = this.list;
    const bulkCrop = BULK_CROP[cat.id];
    const selectAll = h("input", { type: "checkbox", "aria-label": "Select all" });
    const trashSel = button("Trash", { cls: "btn small", icon: "trash", disabled: true, title: "Move the selected items to the trash (Del)", onclick: () => this.#trash([...this.selected]) });
    const cropSel = bulkCrop ? button("Crop", {
      cls: "btn small primary", icon: "crop", disabled: true, title: bulkCrop.title,
      onclick: () => this.#crop([...this.selected], (item) => soleChoice(cat.id, item)),
    }) : null;
    const sync = () => {
      const n = this.selected.size;
      trashSel.disabled = !n;
      trashSel.querySelector("span").textContent = n ? `Trash ${n}` : "Trash";
      if (cropSel) {
        cropSel.disabled = !n;
        cropSel.querySelector("span").textContent = n ? `Crop ${n}` : "Crop";
      }
      selectAll.checked = n > 0 && n === list.items.length;
      selectAll.indeterminate = n > 0 && n < list.items.length;
    };
    selectAll.addEventListener("change", () => list.selectAll(selectAll.checked));
    list.onSelect = sync;
    list.sync = sync;
    const keep = (id, box) => this.#crop([id], () => box);
    list.render({
      choices: (item) => choices(cat.id, item),
      onKeep: keep,
      onTrash: (ids) => this.#trash(ids),
      trashLabel: TRASH_LABEL[cat.id] ?? "Trash",
      onOpen: (index) => this.#open(cat.id, index),
    });

    const empty = !list.items.length;
    this.panel.replaceChildren(
      h("p.cleanup-desc", {}, h("strong", { text: cat.label }), " – ", cat.description),
      empty
        ? h("div.empty.small", {}, icon("check"), h("p", { text: emptyText(cat.id, this.summary.analysis.pending) }))
        : h("div", {},
          h("div.cleanup-toolbar", {},
            h("label.row", {}, selectAll, h("span", { text: total > list.items.length ? `Showing ${list.items.length} of ${total.toLocaleString()}` : plural(total, "item") })),
            h("span.muted.cleanup-hint", { text: "Click a row to select it, Shift+click to select a range" }),
            h("div.row", {}, cropSel, trashSel)),
          list.el));
  }

  /** Open an item: a before / after comparison when there's a crop to suggest, otherwise the viewer. */
  #open(category, index) {
    const list = this.list;
    const item = list.items[index];
    if (!item) return;
    if (!choices(category, item).length) {
      dispatchEvent(new CustomEvent("phobos:view", { detail: { grid: list, index } }));
      return;
    }
    compare ??= new CompareDialog();
    compare.open({
      list, index,
      choices: (it) => choices(category, it),
      keep: (it, box) => this.#crop([it.id], () => box),
      trash: (it) => this.#trash([it.id]),
      trashLabel: TRASH_LABEL[category] ?? "Trash",
      afterLabel: AFTER_LABEL[category],
      onClose: (it) => { if (it && this.list === list) list.focusRow(it.id); },
    });
  }

  // ---------------------------------------------------------------- actions

  async #trash(ids) {
    if (!ids.length) return false;
    const busy = ids.length > 1
      ? setTimeout(() => this.#showTask(`Moving ${plural(ids.length, "item")} to the trash…`), BUSY_DELAY) : null;
    try {
      // counted as saved by Clean up
      try { await api.action(ids, "trash", { reason: this.list.category }); } finally {
        clearTimeout(busy);
        this.#showTask(null);
      }
      this.list.remove(ids);
      toast(`Moved ${plural(ids.length, "item")} to the trash`, {
        action: "Undo",
        onAction: async () => {
          try { await api.action(ids, "restore"); await this.refresh(true); this.onChanged(); } catch (err) { toastError(err); }
        },
      });
      return true;
    } catch (err) { toastError(err); return false; }
  }

  /** Crop photos to the box ``boxOf(item)`` gives. Resolves true if any was cropped. */
  async #crop(ids, boxOf) {
    const items = ids.map((id) => this.list.items.find((i) => i.id === id)).filter((i) => i && boxOf(i));
    if (!items.length) return false;
    if (items.length > 1 && !(await confirmDialog({
      title: `Crop ${plural(items.length, "photo")}?`,
      message: `${BULK_CROP[this.list.category]?.what ?? ""} The originals go to the Trash, so you can restore them if a crop isn't right.`.trim(),
      confirm: "Crop",
    }))) return false;
    const done = [];
    for (const [i, item] of items.entries()) {
      if (items.length > 1) this.#showTask(`Cropping ${i + 1} of ${items.length}…`, i / items.length);
      try {
        const { left, top, right, bottom } = boxOf(item);
        await api.post(`/api/media/${item.id}/edit`, {
          crop: { left, top, right, bottom }, mode: "replace", reason: this.list.category,
        });
        done.push(item.id);
      } catch (err) {
        toastError(`${item.original_name}: ${err.message}`);
      }
    }
    this.#showTask(null);
    if (done.length) {
      this.list.remove(done);
      toast(`Cropped ${plural(done.length, "photo")}. The originals are in the Trash.`, {
        action: "Trash", onAction: () => { location.hash = "#/trash"; }, timeout: 10000,
      });
    }
    return done.length > 0;
  }

  async #removed(ids) {
    for (const id of ids) this.selected.delete(id);
    this.list.sync?.();
    this.onChanged();
    await this.refresh(!this.list.items.length);
  }
}

function emptyText(category, pending) {
  if (pending && ["croppable", "screens", "post", "blank", "broken"].includes(category)) {
    return "Nothing found so far. Some photos haven't been checked yet.";
  }
  return "Nothing here. All good!";
}

function reason(category, item, a) {
  switch (category) {
    case "croppable": {
      const { left, top, right, bottom } = a.crop;
      const cut = Math.round((1 - (right - left) * (bottom - top)) * 100);
      return `Black border: ${cut}% of the picture`;
    }
    case "screens": {
      const n = a.screens.length;
      return `${n} screens ${sideBySide(a.screens) ? "side by side" : "one above the other"}`;
    }
    case "post": {
      const { top, bottom } = a.post;
      return `A post: the picture is ${Math.round((bottom - top) * 100)}% of the screenshot`;
    }
    case "blank": return a.mean < 60 ? "Almost completely dark" : a.mean > 200 ? "Almost completely white" : "Almost a single colour";
    case "broken": return a.error ? `Can't be opened: ${a.error}` : "Can't be opened";
    case "empty": return "0 bytes";
    case "lowres": return `${item.width} × ${item.height} (${((item.width * item.height) / 1e6).toFixed(2)} MP)`;
    case "short": return `${(item.duration ?? 0).toFixed(1)} seconds long`;
    default: return formatBytes(item.size);
  }
}

/** What can be kept of an item by cropping it: [{ label, title, box }], empty if nothing. */
function choices(category, item) {
  const a = item.analysis;
  switch (category) {
    case "croppable":
      return a?.crop ? [{ label: "Crop", title: "Cut off the black border (the original goes to the Trash)", box: a.crop }] : [];
    case "post":
      return a?.post ? [{ label: "Crop", title: "Keep just the post's picture (the original goes to the Trash)", box: a.post }] : [];
    case "screens":
      return a?.screens ? screenNames(a.screens).map((name, i) => ({
        label: `Keep ${name}`, title: `Crop to the ${name} screen (the original goes to the Trash)`, box: a.screens[i],
      })) : [];
    default: return [];
  }
}

/** The box to crop to when there's exactly one choice. */
function soleChoice(category, item) {
  const c = choices(category, item);
  return c.length === 1 ? c[0].box : null;
}

/**
 * The rows of one category; also stands in for a grid when opened in the viewer.
 * Selecting: click a row (or its box) to select it, Shift+click selects everything from the
 * last one clicked, like it. On a row's box: ↑/↓ move, Shift+↑/↓ select along the way, Space
 * selects, Enter opens, Del trashes the selection (or that row), Ctrl+A selects all, Esc
 * unselects.
 */
class CleanupList {
  constructor(category, rows, onRemoved, selected = new Set()) {
    this.category = category;
    this.items = rows.map((r) => ({ ...r.media, analysis: r.analysis }));
    this.onRemoved = onRemoved;
    this.selected = selected;
    this.anchor = null; // the row a Shift+click selects from
    this.done = true;
    this.el = h("ul.cleanup-list", { "aria-multiselectable": "true" });
    this.rows = new Map();
    // Shift+click would select the text between the two rows too.
    this.el.addEventListener("mousedown", (e) => {
      if (e.shiftKey && e.target.closest(".cleanup-row") && !e.target.closest("button")) e.preventDefault();
    });
    this.el.addEventListener("click", (e) => this.#onClick(e));
    this.el.addEventListener("keydown", (e) => this.#onKey(e));
  }

  render({ choices: choicesOf, onKeep, onTrash, trashLabel, onOpen }) {
    this.onTrash = onTrash;
    this.onOpen = onOpen;
    this.el.replaceChildren(...this.items.map((item) => {
      const check = h("input", { type: "checkbox", "aria-label": `Select ${item.original_name}`, checked: this.selected.has(item.id) });
      const meta = [formatLongDate(item.taken_at), formatBytes(item.size)];
      if (item.kind === "video" && item.duration) meta.push(formatDuration(item.duration));
      const li = h("li.cleanup-row", { dataset: { id: item.id } },
        check,
        h("button.cleanup-thumb", {
          type: "button", "aria-label": `Open ${item.original_name}`,
          onclick: () => this.#open(item.id),
        },
        h("img", { src: item.thumb_url, alt: "", loading: "lazy" }),
        item.kind === "video" ? h("span.badge", {}, icon("play")) : null),
        h("div.cleanup-info", {},
          h("strong", { text: item.original_name }),
          h("span.cleanup-reason", { text: reason(this.category, item, item.analysis) }),
          h("span.muted", { text: meta.join(" · ") })),
        h("div.row.nowrap", {},
          ...choicesOf(item).map((c) => button(c.label, {
            cls: "btn small", icon: "crop", title: c.title, onclick: () => onKeep(item.id, c.box),
          })),
          button(trashLabel, { cls: "btn small", icon: "trash", onclick: () => onTrash([item.id]), title: "Move to the trash" })));
      li.classList.toggle("selected", this.selected.has(item.id));
      this.rows.set(item.id, li);
      return li;
    }));
  }

  #open(id) {
    const index = this.items.findIndex((x) => x.id === id);
    if (index >= 0) this.onOpen?.(index);
  }

  // ---------------------------------------------------------------- selecting

  #set(id, on) {
    if (on) this.selected.add(id);
    else this.selected.delete(id);
    const li = this.rows.get(id);
    if (!li) return;
    li.classList.toggle("selected", on);
    li.querySelector("input[type=checkbox]").checked = on;
  }

  /** Select (or unselect) ``id``; with ``range``, everything from the anchor to it too. */
  #pick(id, on, range) {
    const from = range && this.anchor !== null ? this.items.findIndex((i) => i.id === this.anchor) : -1;
    const to = this.items.findIndex((i) => i.id === id);
    if (from >= 0 && to >= 0) {
      for (let i = Math.min(from, to); i <= Math.max(from, to); i++) this.#set(this.items[i].id, on);
    } else {
      this.#set(id, on);
    }
    this.anchor = id;
    this.onSelect?.();
  }

  selectAll(on) {
    for (const it of this.items) this.#set(it.id, on);
    this.onSelect?.();
  }

  #onClick(e) {
    const li = e.target.closest(".cleanup-row");
    if (!li || e.target.closest("button, a")) return;
    const id = Number(li.dataset.id);
    const box = e.target.closest("input[type=checkbox]");
    if (!box && getSelection()?.toString()) return; // selecting text, not the row
    // The box has already flipped by now; a click elsewhere on the row flips it.
    this.#pick(id, box ? box.checked : !this.selected.has(id), e.shiftKey);
  }

  focusRow(id) {
    this.rows.get(id)?.querySelector("input[type=checkbox]")?.focus();
  }

  #onKey(e) {
    const li = e.target.closest(".cleanup-row");
    if (!li || !e.target.matches("input[type=checkbox]") || e.altKey) return;
    const id = Number(li.dataset.id);
    const mod = e.ctrlKey || e.metaKey;
    if (mod && (e.key === "a" || e.key === "A")) {
      e.preventDefault();
      this.selectAll(true);
      return;
    }
    if (mod) return;
    if (e.key === "Escape" && this.selected.size) {
      e.preventDefault();
      this.selectAll(false);
      return;
    }
    if (e.key === "Enter") { e.preventDefault(); this.#open(id); return; }
    if (e.key === "Delete") {
      e.preventDefault();
      this.onTrash?.(this.selected.size ? [...this.selected] : [id]);
      return;
    }
    const at = this.items.findIndex((i) => i.id === id);
    let next;
    switch (e.key) {
      case "ArrowUp": next = this.items[at - 1]; break;
      case "ArrowDown": next = this.items[at + 1]; break;
      case "Home": next = this.items[0]; break;
      case "End": next = this.items.at(-1); break;
      default: return;
    }
    e.preventDefault();
    if (!next) return;
    this.focusRow(next.id);
    this.rows.get(next.id)?.scrollIntoView({ block: "nearest" });
    if (e.shiftKey) {
      if (this.anchor === null || !this.selected.has(this.anchor)) { this.anchor = id; }
      const anchor = this.anchor;
      this.#pick(next.id, true, true);
      this.anchor = anchor; // keep extending from the same row
    }
  }

  // grid interface used by the viewer
  get trashReason() { return this.category; } // trashing from the viewer counts for Clean up too
  tileFor() { return null; }
  loadMore() { return Promise.resolve(); }
  update(item) {
    const i = this.items.findIndex((x) => x.id === item.id);
    if (i >= 0) this.items[i] = { ...this.items[i], ...item };
  }
  remove(ids) {
    const gone = new Set(ids);
    // Keep the keyboard in the list: a removed row that had focus hands it to the next one.
    const focused = document.activeElement?.closest?.(".cleanup-row");
    const at = focused && gone.has(Number(focused.dataset.id))
      ? this.items.findIndex((i) => i.id === Number(focused.dataset.id)) : -1;
    const before = at >= 0 ? this.items.slice(0, at).filter((i) => !gone.has(i.id)).length : -1;
    this.items = this.items.filter((i) => !gone.has(i.id));
    if (before >= 0 && this.items.length) this.focusRow(this.items[Math.min(before, this.items.length - 1)].id);
    for (const id of gone) { this.rows.get(id)?.remove(); this.rows.delete(id); this.selected.delete(id); }
    if (gone.has(this.anchor)) this.anchor = null;
    this.onRemoved(ids);
  }
}
