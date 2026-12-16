// Month-grouped thumbnail grid with multi-select.
//
// The whole timeline is laid out up front: one section per month, its thumbnails area sized
// for the month's count (placeholders). A month's items are fetched only when its section
// comes near the screen, so jumping to a date is just scrolling, and the scrollbar spans
// everything.

import { api } from "./api.js";
import { formatDuration, formatMonth, h, icon, plural, toastError } from "./ui.js";

const PAGE = 500; // most items per request; neighboring small months share one

export class MediaGrid {
  /**
   * @param {object} opts
   * @param {object} opts.filter   query params for /api/media
   * @param {(grid: MediaGrid, index: number) => void} opts.onOpen
   * @param {(grid: MediaGrid) => void} opts.onSelectionChange
   * @param {Node} opts.empty      shown when there is nothing to list
   */
  constructor({ filter, onOpen, onSelectionChange, empty }) {
    this.filter = filter;
    this.onOpen = onOpen;
    this.onSelectionChange = onSelectionChange;
    this.emptyNode = empty;
    this.items = []; // loaded items, newest first (months that aren't loaded yet are gaps)
    this.index = new Map(); // id -> item
    this.selected = new Set();
    this.anchor = null; // id of the last clicked item, for shift-range selection
    this.timeline = []; // [{month, count}], newest first
    this.months = new Map(); // "YYYY-MM" -> {section, tiles, countEl, count, pos, state, promise}
    this.queue = new Set(); // months that came near the screen, fetched together
    this.flushing = null;
    this.headHeight = 0;
    this.tileSize = undefined; // thumbnail size at the last layout()
    this.relayout = null;

    this.el = h("div.grid-root");
    this.observer = new IntersectionObserver((entries) => {
      for (const e of entries) if (e.isIntersecting) this.#want(e.target.dataset.month);
    }, { rootMargin: "1600px 0px" });
    this.resizer = new ResizeObserver(() => this.layout());
    this.resizer.observe(this.el);
    this.el.addEventListener("click", (e) => this.#onClick(e));
    this.el.addEventListener("keydown", (e) => this.#onKey(e));
  }

  /** Lay out every month of the timeline (empty), then load what's on screen. Returns the timeline. */
  async reset() {
    this.observer.disconnect();
    this.items = [];
    this.index.clear();
    this.months.clear();
    this.queue.clear();
    this.clearSelection();
    this.el.replaceChildren();
    this.timeline = await api.timeline(this.filter);
    if (!this.timeline.length) {
      if (this.emptyNode) this.el.append(this.emptyNode);
      return this.timeline;
    }
    this.timeline.forEach(({ month, count }, pos) => {
      const countEl = h("span.count", { text: plural(count, "item") });
      const selectBtn = h("button.btn.select-month", { type: "button", text: "Select", dataset: { month } });
      const tiles = h("div.tiles.pending");
      const section = h("section.month", { dataset: { month } },
        h("div.month-head", {}, h("h2", { text: formatMonth(month) }), countEl, selectBtn), tiles);
      this.months.set(month, { section, tiles, countEl, count, pos, state: null, promise: null });
      this.el.append(section);
    });
    this.layout();
    for (const m of this.months.values()) this.observer.observe(m.section);
    return this.timeline;
  }

  /**
   * Size the placeholders of months not loaded yet as if their thumbnails were there, so
   * the page doesn't jump when they load. Call again when the width or tile size changes.
   */
  layout() {
    const width = this.el.clientWidth;
    if (!width || !this.months.size) return;
    const css = getComputedStyle(this.el);
    const tile = parseFloat(css.getPropertyValue("--tile")) || 180;
    const gap = parseFloat(css.getPropertyValue("--gap")) || 0;
    const cols = Math.max(1, Math.floor((width + gap) / (tile + gap)));
    const size = (width - gap * (cols - 1)) / cols;
    const resized = this.tileSize !== undefined && size !== this.tileSize;
    this.tileSize = size;
    if (!this.headHeight) {
      const head = this.el.querySelector(".month-head");
      const hs = head && getComputedStyle(head);
      const measured = head ? head.getBoundingClientRect().height + parseFloat(hs.marginTop) + parseFloat(hs.marginBottom) : 0;
      if (measured) this.headHeight = measured;
    }
    for (const m of this.months.values()) {
      const n = m.state === "loaded" ? m.tiles.childElementCount : m.count;
      const rows = Math.ceil(n / cols);
      const height = rows * size + Math.max(0, rows - 1) * gap;
      if (m.state !== "loaded") {
        m.tiles.style.height = `${height}px`;
        m.tiles.style.backgroundSize = `${size}px ${size}px`;
        const blank = rows * cols - n; // empty places on the last row
        m.tiles.style.setProperty("--blank-w", `${blank * (size + gap)}px`);
        m.tiles.style.setProperty("--blank-h", `${size}px`);
      }
      // Sections off screen aren't rendered (content-visibility): this is their size meanwhile.
      m.section.style.containIntrinsicSize = `${height + (this.headHeight || 40)}px`;
    }
    // Off-screen months that were shown before keep the size they had then (Chrome remembers it
    // for content-visibility: auto). Lay them out once at the new size so the page doesn't jump.
    if (resized && !this.relayout) {
      const shown = [...this.months.values()].filter((m) => m.state === "loaded").map((m) => m.section);
      for (const s of shown) s.style.contentVisibility = "visible";
      this.relayout = requestAnimationFrame(() => requestAnimationFrame(() => {
        this.relayout = null;
        for (const s of shown) s.style.contentVisibility = "";
      }));
    }
  }

  /** Scroll to a month (the date rail). Its items load as it comes into view. */
  scrollToMonth(month) {
    this.months.get(month)?.section.scrollIntoView({ block: "start" });
  }

  // ------------------------------------------------------------------ loading

  #want(month) {
    const m = this.months.get(month);
    if (!m || m.state) return;
    m.state = "queued";
    this.queue.add(month);
    // Wait a tick so every month that appeared at once is fetched in as few requests as possible.
    this.flushing ??= Promise.resolve().then(() => this.#flush());
  }

  #flush() {
    this.flushing = null;
    const runs = [];
    let run = null;
    for (const { month } of this.timeline) {
      const m = this.months.get(month);
      if (!this.queue.has(month) || !m) { run = null; continue; }
      if (!run || run.count + m.count > PAGE) runs.push(run = { months: [], count: 0 });
      run.months.push(month);
      run.count += m.count;
    }
    this.queue.clear();
    return Promise.all(runs.map((r) => this.#load(r.months)));
  }

  /** Fetch consecutive months (newest first) in one go. */
  #load(months) {
    const ms = months.map((mo) => this.months.get(mo));
    const promise = (async () => {
      const filter = { ...this.filter, from: `${months.at(-1)}-01`, to: monthAfter(months[0]) };
      let cursor = null;
      try {
        do {
          const page = await api.media(filter, cursor, PAGE);
          if (this.months.get(months[0]) !== ms[0]) return; // the grid was reset meanwhile
          cursor = page.next_cursor;
          this.#insert(page.items, months.at(-1));
        } while (cursor);
        for (const m of ms) {
          m.state = "loaded";
          m.tiles.classList.remove("pending");
          m.tiles.removeAttribute("style");
          this.observer.unobserve(m.section);
        }
      } catch (err) {
        for (const m of ms) { m.state = "failed"; m.promise = null; }
        toastError(err);
      }
    })();
    for (const m of ms) { m.state = "loading"; m.promise = promise; }
    return promise;
  }

  /** Load ``month`` now if it isn't (the viewer walking past what's loaded). */
  #ensure(month) {
    const m = this.months.get(month);
    if (!m || m.state === "loaded") return Promise.resolve();
    if (m.promise) return m.promise;
    this.queue.delete(month);
    return this.#load([month]);
  }

  /** Put a page in place: ``items`` are newest first and all in or after ``oldestMonth``. */
  #insert(items, oldestMonth) {
    const fresh = items.filter((it) => !this.index.has(it.id) && this.months.has(monthOf(it)));
    if (!fresh.length) return;
    let at = this.items.findIndex((it) => monthOf(it) < oldestMonth);
    if (at < 0) at = this.items.length;
    this.items.splice(at, 0, ...fresh);
    for (const item of fresh) {
      this.index.set(item.id, item);
      this.months.get(monthOf(item)).tiles.append(this.#tile(item));
    }
  }

  /** The month after the oldest loaded item (the viewer reaching the end of what's loaded). */
  loadMore() {
    const next = this.#neighbor(this.items.at(-1), 1);
    return next ? this.#ensure(next) : Promise.resolve();
  }

  /** Nothing older left to load. */
  get done() {
    return !this.#neighbor(this.items.at(-1), 1);
  }

  /** Something newer than the first loaded item is still to load. */
  get hasNewer() {
    return !!this.#neighbor(this.items[0], -1);
  }

  /** Before stepping from ``id`` by ``delta`` (the viewer): load the next month if that crosses into it. */
  loadAround(id, delta) {
    const item = this.index.get(id);
    const at = this.items.indexOf(item);
    const step = this.items[at + delta];
    if (step && monthOf(step) === monthOf(item)) return Promise.resolve(); // still inside its month
    const next = this.#neighbor(item, delta);
    return next ? this.#ensure(next) : Promise.resolve();
  }

  /** The closest month in direction ``delta`` from ``item``'s that isn't loaded, if it's next to it. */
  #neighbor(item, delta) {
    if (!item) return delta > 0 ? this.timeline.find((t) => this.months.get(t.month)?.state !== "loaded")?.month : null;
    const m = this.months.get(monthOf(item));
    if (!m) return null;
    for (let pos = m.pos + delta; pos >= 0 && pos < this.timeline.length; pos += delta) {
      const other = this.months.get(this.timeline[pos].month);
      if (!other) continue; // emptied (everything in it was trashed)
      return other.state === "loaded" ? null : this.timeline[pos].month;
    }
    return null;
  }

  #tile(item) {
    const label = `${item.kind === "video" ? "Video" : "Photo"} ${item.original_name}${item.format ? ` (${item.format})` : ""}, ${item.taken_at.replace("T", " ")}`;
    return h("button.tile", { type: "button", dataset: { id: item.id }, "aria-label": label, "aria-pressed": "false" },
      h("img", { src: item.thumb_url, alt: "", loading: "lazy", decoding: "async" }),
      h("span.check", {}, icon("check")),
      item.format ? h("span.format", { text: item.format, title: `${item.format} file` }) : null,
      item.favorite ? h("span.fav", {}, icon("heart")) : null,
      item.kind === "video" ? h("span.badge", {}, icon("play"), formatDuration(item.duration)) : null);
  }

  tileFor(id) {
    return this.el.querySelector(`.tile[data-id="${id}"]`);
  }

  /** Re-render one tile after an edit (favorite toggled, date changed...). */
  update(item) {
    const old = this.index.get(item.id);
    if (!old) return;
    Object.assign(old, item);
    const tile = this.tileFor(item.id);
    if (!tile) return;
    const fresh = this.#tile(old);
    fresh.setAttribute("aria-pressed", String(this.selected.has(item.id)));
    tile.replaceWith(fresh);
  }

  /** Drop items that no longer belong to this view (trashed, unfavorited...). */
  remove(ids) {
    const gone = new Set(ids);
    this.items = this.items.filter((i) => !gone.has(i.id));
    for (const id of gone) {
      this.index.delete(id);
      this.selected.delete(id);
      const tile = this.tileFor(id);
      const section = tile?.closest(".month");
      tile?.remove();
      const m = section && this.months.get(section.dataset.month);
      if (!m) continue;
      m.count = Math.max(0, m.count - 1);
      m.countEl.textContent = plural(m.count, "item");
      if (!m.tiles.childElementCount) {
        this.observer.unobserve(section);
        this.months.delete(section.dataset.month);
        section.remove();
      }
    }
    if (!this.months.size && this.emptyNode) this.el.prepend(this.emptyNode);
    this.#selectionChanged();
  }

  // ------------------------------------------------------------------ selection

  /** Put ``item`` where ``oldId`` was (an edit that replaced the original). */
  swap(oldId, item) {
    const idx = this.items.findIndex((i) => i.id === oldId);
    if (idx < 0) return false;
    this.items[idx] = item;
    this.index.delete(oldId);
    this.index.set(item.id, item);
    this.selected.delete(oldId);
    this.tileFor(oldId)?.replaceWith(this.#tile(item));
    return true;
  }

  /** Show ``item`` right after ``refId`` (an edit saved as a copy). */
  insertAfter(refId, item) {
    const idx = this.items.findIndex((i) => i.id === refId);
    if (idx < 0 || this.index.has(item.id)) return false;
    this.items.splice(idx + 1, 0, item);
    this.index.set(item.id, item);
    this.tileFor(refId)?.after(this.#tile(item));
    return true;
  }

  get selecting() {
    return this.selected.size > 0;
  }

  clearSelection() {
    for (const id of this.selected) this.tileFor(id)?.setAttribute("aria-pressed", "false");
    this.selected.clear();
    this.#selectionChanged();
  }

  #setSelected(id, on) {
    if (on) this.selected.add(id);
    else this.selected.delete(id);
    this.tileFor(id)?.setAttribute("aria-pressed", String(on));
  }

  #selectionChanged() {
    this.el.classList.toggle("selecting", this.selecting);
    this.onSelectionChange?.(this);
  }

  #onClick(e) {
    const monthBtn = e.target.closest(".select-month");
    if (monthBtn) {
      const ids = this.items.filter((i) => i.taken_at.startsWith(monthBtn.dataset.month)).map((i) => i.id);
      const allOn = ids.every((id) => this.selected.has(id));
      for (const id of ids) this.#setSelected(id, !allOn);
      this.#selectionChanged();
      return;
    }
    const tile = e.target.closest(".tile");
    if (!tile) return;
    const id = Number(tile.dataset.id);
    const toggle = this.selecting || e.ctrlKey || e.metaKey || e.target.closest(".check");
    if (e.shiftKey && this.index.has(this.anchor)) {
      this.#selectRange(this.anchor, id);
    } else if (toggle) {
      this.#setSelected(id, !this.selected.has(id));
      this.anchor = id;
      this.#selectionChanged();
    } else {
      this.anchor = id;
      this.onOpen?.(this, this.items.findIndex((i) => i.id === id));
    }
  }

  /** Select every loaded item between two (both included). */
  #selectRange(fromId, toId) {
    const a = this.items.findIndex((i) => i.id === fromId);
    const b = this.items.findIndex((i) => i.id === toId);
    for (let i = Math.min(a, b); i <= Math.max(a, b); i++) this.#setSelected(this.items[i].id, true);
    this.#selectionChanged();
  }

  // ------------------------------------------------------------------ keyboard

  /** The item whose tile has focus, if any. */
  get focused() {
    const tile = document.activeElement?.closest?.(".tile");
    return tile && this.el.contains(tile) ? this.index.get(Number(tile.dataset.id)) : null;
  }

  /**
   * On a thumbnail: arrows move between thumbnails, Home/End jump to the first/last one,
   * Shift+arrows select along the way, X selects or unselects the focused one.
   */
  #onKey(e) {
    const tile = e.target.closest(".tile");
    if (!tile || e.ctrlKey || e.metaKey || e.altKey) return;
    const id = Number(tile.dataset.id);
    if (e.key === "x" || e.key === "X") {
      e.preventDefault();
      this.#setSelected(id, !this.selected.has(id));
      this.anchor = id;
      this.#selectionChanged();
      return;
    }
    const tiles = [...this.el.querySelectorAll(".tile")];
    const at = tiles.indexOf(tile);
    let next;
    switch (e.key) {
      case "ArrowLeft": next = tiles[at - 1]; break;
      case "ArrowRight": next = tiles[at + 1]; break;
      case "ArrowUp": next = nearestInRow(tiles, at, -1); break;
      case "ArrowDown": next = nearestInRow(tiles, at, 1); break;
      case "Home": next = tiles[0]; break;
      case "End": next = tiles.at(-1); break;
      default: return;
    }
    e.preventDefault(); // the page would scroll otherwise
    if (!next) return;
    next.focus({ preventScroll: true });
    next.scrollIntoView({ block: "nearest" });
    if (e.shiftKey) {
      if (!this.index.has(this.anchor)) this.anchor = id;
      this.#selectRange(this.anchor, Number(next.dataset.id));
    }
  }

  destroy() {
    this.observer.disconnect();
    this.resizer.disconnect();
  }
}

/**
 * The tile in the row above (dir -1) or below (dir 1) that sits closest to tiles[at]
 * horizontally. Rows can belong to different months.
 */
function nearestInRow(tiles, at, dir) {
  const here = tiles[at].getBoundingClientRect();
  let rowTop = null, best = null, bestDist = Infinity;
  for (let i = at + dir; i >= 0 && i < tiles.length; i += dir) {
    const r = tiles[i].getBoundingClientRect();
    if (rowTop === null) {
      if (Math.abs(r.top - here.top) < 1) continue; // still on the same row
      rowTop = r.top;
    } else if (Math.abs(r.top - rowTop) >= 1) break; // past that row
    const dist = Math.abs(r.left - here.left);
    if (dist < bestDist) { best = tiles[i]; bestDist = dist; }
  }
  return best;
}

const monthOf = (item) => item.taken_at.slice(0, 7);

/** "2024-12" -> "2025-01-01" (the exclusive end of the month). */
function monthAfter(month) {
  let [y, m] = month.split("-").map(Number);
  m += 1;
  if (m > 12) { m = 1; y += 1; }
  return `${y}-${String(m).padStart(2, "0")}-01`;
}
