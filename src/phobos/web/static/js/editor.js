// Photo editor (crop), shown over the viewer. The crop box is kept as fractions of
// the upright picture, which is what the server's /edit endpoint takes.
//
// Drag the box to move it, drag a corner or edge to resize. Pick an aspect ratio to lock the
// box's shape (like other photo editors: one entry per shape, plus a portrait/landscape
// switch, X). In Free, hold Shift while dragging to keep the current shape. With the box
// focused, arrow keys move it and Shift+arrow keys resize it. Esc cancels.

import { api } from "./api.js";
import { button, h, icon, toast, toastError } from "./ui.js";

const MIN = 0.02; // smallest box side, as a fraction of the picture
const STEP = 0.01; // keyboard nudge
const HANDLES = ["nw", "n", "ne", "e", "se", "s", "sw", "w"];
// Ratios are written landscape (long side first); the orientation switch turns them.
const ASPECTS = [
  { id: "free", label: "Free" },
  { id: "original", label: "Original" },
  { id: "square", label: "Square", w: 1, h: 1 },
  { id: "16:9", w: 16, h: 9, hint: "widescreen" },
  { id: "3:2", w: 3, h: 2, hint: "4×6 in" },
  { id: "4:3", w: 4, h: 3 },
  { id: "5:4", w: 5, h: 4, hint: "8×10 in" },
  { id: "7:5", w: 7, h: 5, hint: "5×7 in" },
];
const FULL = { l: 0, t: 0, r: 1, b: 1 };

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/** Whether the screens of a several-screens screenshot are side by side (else stacked). */
export const sideBySide = (screens) => screens[1].left >= screens[0].right - 1e-3;

/** What to call each screen: "left", "right"... or "screen 3" when there are many. */
export function screenNames(screens) {
  const names = sideBySide(screens) ? ["left", "middle", "right"] : ["top", "middle", "bottom"];
  if (screens.length === 2) return [names[0], names[2]];
  if (screens.length === 3) return names;
  return screens.map((_, i) => `screen ${i + 1}`);
}

export class CropEditor {
  /** @param {HTMLDialogElement} dialog  the viewer, which hosts the editor */
  constructor(dialog) {
    this.dialog = dialog;
    this.root = null;
  }

  get open() { return !!this.root; }

  /** Resolve with the /edit response ({media, replaced}) or null when cancelled. */
  edit(item) {
    this.item = item;
    this.rect = { ...FULL };
    this.aspectId = "free";
    this.portrait = false; // orientation of a fixed ratio
    return new Promise((resolve) => {
      this.resolve = resolve;
      this.#build();
    });
  }

  cancel() { this.#finish(null); }

  #finish(result) {
    this.root?.remove();
    this.root = null;
    // Focus would fall back to <body> (outside the viewer) and its shortcuts would stop working.
    const edit = this.dialog.querySelector('[data-v="edit"]');
    (edit && !edit.hidden ? edit : this.dialog.querySelector('[data-v="close"]'))?.focus();
    this.resolve?.(result);
    this.resolve = null;
  }

  // ---------------------------------------------------------------- DOM

  #build() {
    const item = this.item;
    this.img = h("img", { src: item.preview_url, alt: item.description || item.original_name, draggable: false });
    this.box = h("div.crop-box", {
      tabindex: 0, role: "group",
      "aria-label": "Crop area. Arrow keys move it, Shift and arrow keys resize it.",
    }, h("div.crop-grid"), HANDLES.map((dir) => h("span.crop-handle", { dataset: { dir } })));
    this.hole = h("div.crop-hole");
    // The shade is clipped to the picture; the box (and its handles) is not.
    this.wrap = h("div.crop-wrap", {}, this.img, h("div.crop-shade", {}, this.hole), this.box);
    this.readout = h("span.crop-size", { "aria-live": "polite" });

    this.aspectSelect = h("select.aspect-select", {
      "aria-label": "Aspect ratio", title: "Aspect ratio",
      onchange: () => this.#setAspect(this.aspectSelect.value),
    }, ASPECTS.map((a) => h("option", { value: a.id })));
    this.orientBtns = ["portrait", "landscape"].map((o) => h("button.icon-btn.orient", {
      type: "button", dataset: { o }, "aria-label": o[0].toUpperCase() + o.slice(1), title: `${o[0].toUpperCase()}${o.slice(1)} (X switches)`,
      onclick: () => { if (this.portrait !== (o === "portrait")) this.#flip(); },
    }, icon(o)));
    const trim = button("Trim black borders", { cls: "btn small", icon: "crop", onclick: () => this.#trim() });
    const reset = button("Reset", { cls: "btn small", icon: "restore", onclick: () => { this.rect = { ...FULL }; this.#setAspect("free"); } });
    // A screenshot of several monitors: one button per screen, once the analysis is in.
    const screens = h("div.editor-tools", { role: "group", "aria-label": "Screens", hidden: true });

    this.saveBtns = [
      button("Cancel", { onclick: () => this.cancel() }),
      button("Save as copy", { onclick: () => this.#save("copy"), title: "Keep the original and add the cropped photo next to it" }),
      button("Save", { cls: "btn primary", icon: "check", onclick: () => this.#save("replace"), title: "Keep the cropped photo; the original goes to the Trash" }),
    ];

    this.root = h("div.editor", { role: "region", "aria-label": "Crop photo" },
      h("div.editor-bar", {},
        h("strong", { text: "Crop" }),
        h("div.editor-tools.aspect", { role: "group", "aria-label": "Shape" }, this.aspectSelect,
          h("div.orient-group", { role: "group", "aria-label": "Orientation" }, this.orientBtns)),
        h("div.editor-tools", {}, trim, reset),
        screens),
      h("div.editor-stage", {}, this.wrap),
      h("div.editor-bar.bottom", {}, this.readout, h("div.editor-tools", {}, this.saveBtns)));
    this.dialog.append(this.root);

    this.box.addEventListener("pointerdown", (e) => this.#onPointerDown(e));
    this.box.addEventListener("keydown", (e) => this.#onKey(e));
    this.root.addEventListener("keydown", (e) => {
      if ((e.key === "x" || e.key === "X") && !e.ctrlKey && !e.metaKey && !e.altKey && e.target.tagName !== "SELECT") {
        e.preventDefault();
        this.#flip();
      }
    });
    this.#renderAspect();
    this.img.addEventListener("load", () => this.#draw(), { once: true });
    if (this.img.complete) this.#draw();
    this.box.focus({ preventScroll: true });
    this.#loadScreens(screens);
  }

  async #loadScreens(group) {
    let a;
    try { a = await api.get(`/api/media/${this.item.id}/analysis`); } catch { return; /* optional */ }
    if (!this.open || !group.isConnected || !a.screens) return;
    group.replaceChildren(...screenNames(a.screens).map((name, i) => h("button.btn.small", {
      type: "button", text: `${name[0].toUpperCase()}${name.slice(1)} screen`,
      title: `Keep just the ${name} screen`,
      onclick: () => {
        const s = a.screens[i];
        this.#setAspect("free");
        this.rect = { l: s.left, t: s.top, r: s.right, b: s.bottom };
        this.#draw();
      },
    })));
    group.hidden = false;
  }

  /** Crop-box aspect in fraction units for a pixel aspect (fractions stretch with the picture). */
  #fracRatio(pixelRatio) {
    const { naturalWidth: w, naturalHeight: h } = this.img;
    return w && h ? pixelRatio * (h / w) : pixelRatio;
  }

  #draw() {
    const { l, t, r, b } = this.rect;
    const pos = { left: `${l * 100}%`, top: `${t * 100}%`, width: `${(r - l) * 100}%`, height: `${(b - t) * 100}%` };
    Object.assign(this.box.style, pos);
    Object.assign(this.hole.style, pos);
    const w = Math.round((r - l) * (this.item.width || this.img.naturalWidth));
    const hh = Math.round((b - t) * (this.item.height || this.img.naturalHeight));
    const shape = this.aspectId === "free" ? "" : `${this.#aspectName()} · `;
    this.readout.textContent = `${shape}${w.toLocaleString()} × ${hh.toLocaleString()} px`;
  }

  // ---------------------------------------------------------------- shape

  /** The picture's size in pixels (of the preview, which has the original's shape). */
  #dims() {
    return { W: this.img.naturalWidth || this.item.width || 1, H: this.img.naturalHeight || this.item.height || 1 };
  }

  /** The locked shape as width / height in pixels, or null in Free. */
  get aspect() {
    const a = ASPECTS.find((x) => x.id === this.aspectId);
    let long = a.w / a.h;
    if (a.id === "original") { const { W, H } = this.#dims(); long = Math.max(W, H) / Math.min(W, H); }
    if (!long) return null;
    return this.portrait ? 1 / long : long;
  }

  /** "3:2" or "2:3", as the box is turned. */
  #aspectName(a = ASPECTS.find((x) => x.id === this.aspectId)) {
    if (a.id === "original") {
      const { W, H } = this.#dims();
      return this.portrait === H > W ? a.label : `${a.label}, turned`;
    }
    if (!a.w || a.w === a.h) return a.label;
    return this.portrait ? `${a.h}:${a.w}` : `${a.w}:${a.h}`;
  }

  /** Option labels follow the orientation; the switch only makes sense for non-square ratios. */
  #renderAspect() {
    for (const [i, a] of ASPECTS.entries()) {
      const opt = this.aspectSelect.options[i];
      opt.textContent = a.hint ? `${this.#aspectName(a)} (${a.hint})` : this.#aspectName(a);
    }
    this.aspectSelect.value = this.aspectId;
    this.turnable = this.aspectId !== "free" && this.aspectId !== "square";
    for (const b of this.orientBtns) {
      b.disabled = !this.turnable;
      b.setAttribute("aria-pressed", String(this.turnable && (b.dataset.o === "portrait") === this.portrait));
    }
  }

  /**
   * Lock the box to a ratio: the largest box of that shape inside the current one, centred
   * on it (so a framing you already made is kept). The orientation follows the current box.
   */
  #setAspect(id) {
    this.aspectId = id;
    const { W, H } = this.#dims();
    const cw = (this.rect.r - this.rect.l) * W, ch = (this.rect.b - this.rect.t) * H;
    if (id === "original") this.portrait = H > W;
    else if (id !== "free" && id !== "square") {
      // A square box (or nearly) has no orientation: use the picture's.
      this.portrait = Math.abs(cw - ch) <= 0.01 * Math.max(cw, ch) ? H > W : ch > cw;
    }
    const ratio = this.aspect;
    if (ratio) {
      const w = Math.min(cw, ch * ratio), hh = w / ratio;
      this.rect = placed(this.rect, w / W, hh / H);
    }
    this.#renderAspect();
    this.#draw();
  }

  /** Portrait <-> landscape: the same box turned on its centre, shrunk if it no longer fits. */
  #flip() {
    if (!this.turnable) return;
    this.portrait = !this.portrait;
    const { W, H } = this.#dims();
    let w = (this.rect.b - this.rect.t) * H, hh = (this.rect.r - this.rect.l) * W; // swapped
    const ratio = this.aspect;
    hh = w / ratio; // exact ratio, whatever rounding the old box had
    const s = Math.min(1, W / w, H / hh);
    this.rect = placed(this.rect, (w * s) / W, (hh * s) / H);
    this.#renderAspect();
    this.#draw();
  }

  async #trim() {
    try {
      const a = await api.get(`/api/media/${this.item.id}/analysis`);
      if (!this.open) return;
      if (!a.crop) { toast("No black border found around this photo."); return; }
      this.#setAspect("free");
      this.rect = { l: a.crop.left, t: a.crop.top, r: a.crop.right, b: a.crop.bottom };
      this.#draw();
    } catch (err) { toastError(err); }
  }

  // ---------------------------------------------------------------- dragging

  #onPointerDown(e) {
    if (e.button !== 0) return;
    e.preventDefault();
    const dir = e.target.closest(".crop-handle")?.dataset.dir ?? "move";
    const bounds = this.wrap.getBoundingClientRect();
    const start = { ...this.rect };
    const startRatio = (start.r - start.l) / (start.b - start.t); // fraction units
    const x0 = e.clientX, y0 = e.clientY;
    this.box.setPointerCapture(e.pointerId);
    this.box.focus({ preventScroll: true });
    const move = (ev) => {
      const dx = (ev.clientX - x0) / bounds.width, dy = (ev.clientY - y0) / bounds.height;
      // A locked ratio always holds; in Free, Shift holds the shape the box had.
      const ratio = this.aspect ? this.#fracRatio(this.aspect) : ev.shiftKey ? startRatio : null;
      this.rect = dir === "move" ? moved(start, dx, dy) : resized(start, dir, dx, dy, ratio);
      this.#draw();
    };
    const up = () => {
      this.box.removeEventListener("pointermove", move);
      this.box.removeEventListener("pointerup", up);
      this.box.removeEventListener("pointercancel", up);
    };
    this.box.addEventListener("pointermove", move);
    this.box.addEventListener("pointerup", up);
    this.box.addEventListener("pointercancel", up);
  }

  #onKey(e) {
    const d = { ArrowLeft: [-STEP, 0], ArrowRight: [STEP, 0], ArrowUp: [0, -STEP], ArrowDown: [0, STEP] }[e.key];
    if (!d) return;
    e.preventDefault();
    e.stopPropagation();
    const ratio = this.aspect && this.#fracRatio(this.aspect);
    // With a locked shape, one arrow resizes both sides together.
    const [dx, dy] = ratio ? (d[0] ? [d[0], d[0] / ratio] : [d[1] * ratio, d[1]]) : d;
    this.rect = e.shiftKey ? resized(this.rect, "se", dx, dy, ratio) : moved(this.rect, d[0], d[1]);
    this.#draw();
  }

  // ---------------------------------------------------------------- saving

  async #save(mode) {
    const { l, t, r, b } = this.rect;
    for (const btn of this.saveBtns) btn.disabled = true;
    try {
      const result = await api.post(`/api/media/${this.item.id}/edit`, {
        crop: { left: l, top: t, right: r, bottom: b }, mode,
      });
      this.#finish(result);
    } catch (err) {
      toastError(err);
      for (const btn of this.saveBtns) btn.disabled = false;
    }
  }
}

function moved(rect, dx, dy) {
  const w = rect.r - rect.l, hh = rect.b - rect.t;
  const l = clamp(rect.l + dx, 0, 1 - w), t = clamp(rect.t + dy, 0, 1 - hh);
  return { l, t, r: l + w, b: t + hh };
}

/** Drag edge(s) named by ``dir`` (n/e/s/w, or corners); ``ratio`` keeps the shape (fraction units). */
function resized(rect, dir, dx, dy, ratio) {
  if (!ratio) {
    let { l, t, r, b } = rect;
    if (dir.includes("w")) l = clamp(l + dx, 0, r - MIN);
    if (dir.includes("e")) r = clamp(r + dx, l + MIN, 1);
    if (dir.includes("n")) t = clamp(t + dy, 0, b - MIN);
    if (dir.includes("s")) b = clamp(b + dy, t + MIN, 1);
    return { l, t, r, b };
  }
  // Keep the opposite side (or the centre line, for edge handles) fixed.
  const horiz = dir.includes("e") || dir.includes("w"), vert = dir.includes("n") || dir.includes("s");
  const ax = dir.includes("w") ? rect.r : dir.includes("e") ? rect.l : (rect.l + rect.r) / 2;
  const ay = dir.includes("n") ? rect.b : dir.includes("s") ? rect.t : (rect.t + rect.b) / 2;
  let w = rect.r - rect.l + (dir.includes("w") ? -dx : dir.includes("e") ? dx : 0);
  let hh = rect.b - rect.t + (dir.includes("n") ? -dy : dir.includes("s") ? dy : 0);
  if (horiz && vert) w = Math.max(w, hh * ratio);
  else if (vert) w = hh * ratio;
  const room = (a, side) => (side === "start" ? 1 - a : side === "end" ? a : 2 * Math.min(a, 1 - a));
  const maxW = room(ax, dir.includes("e") ? "start" : dir.includes("w") ? "end" : "mid");
  const maxH = room(ay, dir.includes("s") ? "start" : dir.includes("n") ? "end" : "mid");
  w = clamp(w, Math.max(MIN, MIN * ratio), Math.min(maxW, maxH * ratio));
  hh = w / ratio;
  const l = dir.includes("w") ? ax - w : dir.includes("e") ? ax : ax - w / 2;
  const t = dir.includes("n") ? ay - hh : dir.includes("s") ? ay : ay - hh / 2;
  return { l, t, r: l + w, b: t + hh };
}

/** A box of ``w`` × ``hh`` (fractions) centred where ``rect`` is, kept inside the picture. */
function placed(rect, w, hh) {
  const l = clamp((rect.l + rect.r) / 2 - w / 2, 0, 1 - w);
  const t = clamp((rect.t + rect.b) / 2 - hh / 2, 0, 1 - hh);
  return { l, t, r: l + w, b: t + hh };
}
