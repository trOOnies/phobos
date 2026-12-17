// Photo editor (crop and rotate), shown over the viewer.
//
// The picture is turned first (quarter turns, then mirrored, then straightened by a small
// angle about its centre, the way the server applies it), and the crop box is kept as
// fractions of that turned frame, which is what the server's /edit endpoint takes. Like
// other photo editors, the crop box always stays inside the straightened picture, so the
// result has no empty corners.
//
// Drag the box to move it, drag a corner or edge to resize. Pick an aspect ratio to lock the
// box's shape (one entry per shape, plus a portrait/landscape switch, X). In Free, hold Shift
// while dragging to keep the current shape. [ and ] rotate a quarter turn. With the box
// focused, arrow keys move it and Shift+arrow keys resize it. Esc cancels.

import { api } from "./api.js";
import { button, h, icon, toast, toastError } from "./ui.js";

const MIN = 0.02; // smallest box side, as a fraction of the picture
const STEP = 0.01; // keyboard nudge
const MAX_ANGLE = 45; // straighten range, degrees either way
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
const formatAngle = (a) => `${a > 0 ? "+" : a < 0 ? "−" : ""}${Math.abs(a).toFixed(1)}°`;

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
    this.turns = 0; // quarter turns clockwise
    this.mirror = false; // flipped left-right, after the turns
    this.angle = 0; // straightening, degrees clockwise
    this.base = null; // the crop before straightening started (it shrinks to stay inside)
    return new Promise((resolve) => {
      this.resolve = resolve;
      this.#build();
    });
  }

  cancel() { this.#finish(null); }

  #finish(result) {
    this.resizer?.disconnect();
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
    // The frame is the turned picture; the photo inside is clipped to it, and so is the shade.
    // The box (and its handles) is not.
    this.wrap = h("div.crop-wrap", {},
      h("div.crop-image", {}, this.img), h("div.crop-shade", {}, this.hole), this.box);
    this.readout = h("span.crop-size", { "aria-live": "polite" });

    this.aspectSelect = h("select.aspect-select", {
      "aria-label": "Aspect ratio", title: "Aspect ratio",
      onchange: () => this.#setAspect(this.aspectSelect.value),
    }, ASPECTS.map((a) => h("option", { value: a.id })));
    this.orientBtns = ["portrait", "landscape"].map((o) => h("button.icon-btn.orient", {
      type: "button", dataset: { o }, "aria-label": o[0].toUpperCase() + o.slice(1), title: `${o[0].toUpperCase()}${o.slice(1)} (X switches)`,
      onclick: () => { if (this.portrait !== (o === "portrait")) this.#turnShape(); },
    }, icon(o)));

    const tool = (name, label, onclick) => h("button.icon-btn.tool", { type: "button", "aria-label": label, title: label, onclick }, icon(name));
    const turnTools = [
      tool("rotate-left", "Rotate left 90° ([)", () => this.#rotate(-1)),
      tool("rotate-right", "Rotate right 90° (])", () => this.#rotate(1)),
      tool("flip-h", "Flip horizontally", () => this.#mirror(false)),
      tool("flip-v", "Flip vertically", () => this.#mirror(true)),
    ];

    // Straighten: a slider of degrees, like a photo editor's dial. Double-click it to level.
    this.angleInput = h("input.angle-input", {
      type: "range", min: -MAX_ANGLE, max: MAX_ANGLE, step: 0.1, value: 0, list: "angle-ticks",
      "aria-label": "Straighten (degrees)",
      oninput: () => this.#setAngle(Number(this.angleInput.value)),
      ondblclick: () => this.#setAngle(0),
    });
    this.angleOut = h("button.angle-out", {
      type: "button", title: "Back to 0°", onclick: () => this.#setAngle(0),
    });
    const ticks = h("datalist#angle-ticks", {},
      [-45, -30, -15, 0, 15, 30, 45].map((v) => h("option", { value: v })));
    const straighten = h("div.straighten", {},
      h("span.straighten-label", { text: "Straighten" }), this.angleInput, ticks, this.angleOut);

    const trim = button("Trim black borders", { cls: "btn small", icon: "crop", onclick: () => this.#trim() });
    const reset = button("Reset", { cls: "btn small", icon: "restore", title: "Undo every change: crop, rotation and flips", onclick: () => this.#reset() });
    // A screenshot of several monitors: one button per screen, once the analysis is in; a
    // screenshot of a post: one for its picture.
    const screens = h("div.editor-tools", { role: "group", "aria-label": "Keep part", hidden: true });

    this.saveBtns = [
      button("Cancel", { onclick: () => this.cancel() }),
      button("Save as copy", { onclick: () => this.#save("copy"), title: "Keep the original and add the edited photo next to it" }),
      button("Save", { cls: "btn primary", icon: "check", onclick: () => this.#save("replace"), title: "Keep the edited photo; the original goes to the Trash" }),
    ];

    this.stage = h("div.editor-stage", {}, this.wrap);
    this.root = h("div.editor", { role: "region", "aria-label": "Crop and rotate photo" },
      h("div.editor-bar", {},
        h("strong", { text: "Crop & rotate" }),
        h("div.editor-tools.aspect", { role: "group", "aria-label": "Shape" }, this.aspectSelect,
          h("div.orient-group", { role: "group", "aria-label": "Orientation" }, this.orientBtns)),
        h("div.editor-tools.turn", { role: "group", "aria-label": "Rotate and flip" }, turnTools),
        h("div.editor-tools", {}, trim, reset),
        screens),
      this.stage,
      h("div.editor-bar.bottom", {}, this.readout, straighten, h("div.editor-tools", {}, this.saveBtns)));
    this.dialog.append(this.root);

    this.box.addEventListener("pointerdown", (e) => this.#onPointerDown(e));
    this.box.addEventListener("keydown", (e) => this.#onKey(e));
    this.root.addEventListener("keydown", (e) => this.#onShortcut(e));
    this.#renderAspect();
    this.#renderAngle();
    this.resizer = new ResizeObserver(() => this.#layout());
    this.resizer.observe(this.stage);
    this.img.addEventListener("load", () => this.#layout(), { once: true });
    if (this.img.complete) this.#layout();
    this.box.focus({ preventScroll: true });
    this.#loadScreens(screens);
  }

  #onShortcut(e) {
    if (e.ctrlKey || e.metaKey || e.altKey || e.target.tagName === "SELECT") return;
    const act = { x: () => this.#turnShape(), "[": () => this.#rotate(-1), "]": () => this.#rotate(1) }[e.key.toLowerCase()];
    if (!act || (e.target === this.angleInput && e.key.startsWith("Arrow"))) return;
    e.preventDefault();
    act();
  }

  async #loadScreens(group) {
    let a;
    try { a = await api.get(`/api/media/${this.item.id}/analysis`); } catch { return; /* optional */ }
    if (!this.open || !group.isConnected || !(a.screens || a.post)) return;
    const keep = (s) => () => {
      this.#reset();
      this.rect = { l: s.left, t: s.top, r: s.right, b: s.bottom };
      this.#draw();
    };
    const buttons = a.screens ? screenNames(a.screens).map((name, i) => h("button.btn.small", {
      type: "button", text: `${name[0].toUpperCase()}${name.slice(1)} screen`,
      title: `Keep just the ${name} screen`, onclick: keep(a.screens[i]),
    })) : [];
    if (a.post) {
      buttons.push(h("button.btn.small", {
        type: "button", text: "Post's picture", title: "Keep just the picture of the post", onclick: keep(a.post),
      }));
    }
    group.replaceChildren(...buttons);
    group.hidden = false;
  }

  // ---------------------------------------------------------------- drawing

  /** The upright picture's size in pixels (of the preview, which has the original's shape). */
  #picture() {
    return { W: this.img.naturalWidth || this.item.width || 1, H: this.img.naturalHeight || this.item.height || 1 };
  }

  /** The frame's size in pixels: the picture after its quarter turns. */
  #dims() {
    const { W, H } = this.#picture();
    return this.turns % 2 ? { W: H, H: W } : { W, H };
  }

  /** Size the frame to the stage and draw the photo turned inside it. */
  #layout() {
    if (!this.open) return;
    const { W, H } = this.#dims();
    const pad = 48; // the stage's padding, both sides
    const scale = Math.min(1, (this.stage.clientWidth - pad) / W, (this.stage.clientHeight - pad) / H) || 1;
    const fw = W * scale, fh = H * scale;
    Object.assign(this.wrap.style, { width: `${fw}px`, height: `${fh}px` });
    const pic = this.#picture();
    const iw = pic.W * scale, ih = pic.H * scale;
    Object.assign(this.img.style, {
      width: `${iw}px`, height: `${ih}px`, left: `${(fw - iw) / 2}px`, top: `${(fh - ih) / 2}px`,
      // Applied right to left: the quarter turns, then the mirror, then the straightening.
      transform: `rotate(${this.angle}deg) scaleX(${this.mirror ? -1 : 1}) rotate(${this.turns * 90}deg)`,
    });
    this.#draw();
  }

  /** Crop-box aspect in fraction units for a pixel aspect (fractions stretch with the frame). */
  #fracRatio(pixelRatio) {
    const { W, H } = this.#dims();
    return pixelRatio * (H / W);
  }

  #draw() {
    const { l, t, r, b } = this.rect;
    const pos = { left: `${l * 100}%`, top: `${t * 100}%`, width: `${(r - l) * 100}%`, height: `${(b - t) * 100}%` };
    Object.assign(this.box.style, pos);
    Object.assign(this.hole.style, pos);
    const [iw, ih] = [this.item.width || this.img.naturalWidth, this.item.height || this.img.naturalHeight];
    const [fw, fh] = this.turns % 2 ? [ih, iw] : [iw, ih];
    const w = Math.round((r - l) * fw), hh = Math.round((b - t) * fh);
    const shape = this.aspectId === "free" ? "" : `${this.#aspectName()} · `;
    this.readout.textContent = `${shape}${w.toLocaleString()} × ${hh.toLocaleString()} px`;
  }

  // ---------------------------------------------------------------- staying inside the picture

  /** Whether every corner of ``rect`` is on the (straightened) picture. */
  #fits(rect) {
    if (rect.l < -1e-9 || rect.t < -1e-9 || rect.r > 1 + 1e-9 || rect.b > 1 + 1e-9) return false;
    if (!this.angle) return true;
    const { W, H } = this.#dims();
    const a = (this.angle * Math.PI) / 180, c = Math.cos(a), s = Math.sin(a);
    for (const [x, y] of [[rect.l, rect.t], [rect.r, rect.t], [rect.l, rect.b], [rect.r, rect.b]]) {
      // Turn the corner back by the angle: it must land inside the unturned picture.
      const px = (x - 0.5) * W, py = (y - 0.5) * H;
      const qx = px * c + py * s, qy = -px * s + py * c;
      if (Math.abs(qx) > W / 2 + 1e-6 || Math.abs(qy) > H / 2 + 1e-6) return false;
    }
    return true;
  }

  /** As far from ``from`` (which fits) towards ``to`` as the picture allows. */
  #constrain(from, to) {
    if (this.#fits(to)) return to;
    const at = (k) => ({ l: from.l + (to.l - from.l) * k, t: from.t + (to.t - from.t) * k,
      r: from.r + (to.r - from.r) * k, b: from.b + (to.b - from.b) * k });
    let lo = 0, hi = 1;
    for (let i = 0; i < 20; i++) {
      const mid = (lo + hi) / 2;
      if (this.#fits(at(mid))) lo = mid; else hi = mid;
    }
    return at(lo);
  }

  /** ``rect`` shrunk about its centre (same shape) until it fits; moved to the middle if need be. */
  #fitInside(rect) {
    if (this.#fits(rect)) return rect;
    let cx = (rect.l + rect.r) / 2, cy = (rect.t + rect.b) / 2;
    const w = rect.r - rect.l, hh = rect.b - rect.t;
    const sized = (k) => ({ l: cx - (w * k) / 2, t: cy - (hh * k) / 2, r: cx + (w * k) / 2, b: cy + (hh * k) / 2 });
    if (!this.#fits(sized(1e-4))) { cx = 0.5; cy = 0.5; }
    let lo = 0, hi = 1;
    for (let i = 0; i < 24; i++) {
      const mid = (lo + hi) / 2;
      if (this.#fits(sized(mid))) lo = mid; else hi = mid;
    }
    return sized(lo);
  }

  // ---------------------------------------------------------------- rotate and flip

  /** A quarter turn, clockwise (1) or counter-clockwise (-1). The crop turns with the photo. */
  #rotate(dir) {
    // Turning a mirrored photo clockwise is the same as mirroring one turned the other way.
    this.turns = (this.turns + (this.mirror ? -dir : dir) + 4) % 4;
    const { l, t, r, b } = this.rect;
    this.rect = dir > 0 ? { l: 1 - b, t: l, r: 1 - t, b: r } : { l: t, t: 1 - r, r: b, b: 1 - l };
    this.base = null;
    if (this.aspectId !== "free" && this.aspectId !== "square") this.portrait = !this.portrait;
    this.#renderAspect();
    this.#layout();
  }

  /** Flip left-right, or (``vertical``) upside down. The straightening mirrors too. */
  #mirror(vertical) {
    if (vertical) this.turns = (this.turns + 2) % 4; // upside down = mirrored and half a turn
    this.mirror = !this.mirror;
    this.angle = -this.angle;
    const { l, t, r, b } = this.rect;
    this.rect = vertical ? { l, t: 1 - b, r, b: 1 - t } : { l: 1 - r, t, r: 1 - l, b };
    if (this.base) {
      const o = this.base;
      this.base = vertical ? { l: o.l, t: 1 - o.b, r: o.r, b: 1 - o.t } : { l: 1 - o.r, t: o.t, r: 1 - o.l, b: o.b };
    }
    this.#renderAngle();
    this.#layout();
  }

  /** Straighten: the crop shrinks to stay on the picture, and grows back when you level it. */
  #setAngle(deg) {
    this.base ??= { ...this.rect };
    this.angle = clamp(Math.round(deg * 10) / 10, -MAX_ANGLE, MAX_ANGLE);
    this.rect = this.#fitInside(this.base);
    this.#renderAngle();
    this.#layout();
    // A finer grid while straightening, to line things up against.
    this.box.classList.add("fine");
    clearTimeout(this.fineTimer);
    this.fineTimer = setTimeout(() => this.box.classList.remove("fine"), 900);
  }

  #renderAngle() {
    this.angleInput.value = String(this.angle);
    this.angleOut.textContent = formatAngle(this.angle);
    this.angleInput.setAttribute("aria-valuetext", `${formatAngle(this.angle)}`);
  }

  #reset() {
    Object.assign(this, { turns: 0, mirror: false, angle: 0, base: null, rect: { ...FULL } });
    this.#setAspect("free");
    this.#renderAngle();
    this.#layout();
  }

  // ---------------------------------------------------------------- shape

  /** The locked shape as width / height in pixels, or null in Free. */
  get aspect() {
    const a = ASPECTS.find((x) => x.id === this.aspectId);
    let long = a.w / a.h;
    if (a.id === "original") { const { W, H } = this.#picture(); long = Math.max(W, H) / Math.min(W, H); }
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
      // A square box (or nearly) has no orientation: use the frame's.
      this.portrait = Math.abs(cw - ch) <= 0.01 * Math.max(cw, ch) ? H > W : ch > cw;
    }
    const ratio = this.aspect;
    if (ratio) {
      const w = Math.min(cw, ch * ratio), hh = w / ratio;
      this.rect = placed(this.rect, w / W, hh / H); // inside the current box, so it still fits
      this.base = null;
    }
    this.#renderAspect();
    this.#draw();
  }

  /** Portrait <-> landscape box: the same box turned on its centre, shrunk if it no longer fits. */
  #turnShape() {
    if (!this.turnable) return;
    this.portrait = !this.portrait;
    const { W, H } = this.#dims();
    const w = (this.rect.b - this.rect.t) * H; // the old height becomes the width
    const hh = w / this.aspect; // exact ratio, whatever rounding the old box had
    const s = Math.min(1, W / w, H / hh);
    this.rect = this.#fitInside(placed(this.rect, (w * s) / W, (hh * s) / H));
    this.base = null;
    this.#renderAspect();
    this.#draw();
  }

  async #trim() {
    try {
      const a = await api.get(`/api/media/${this.item.id}/analysis`);
      if (!this.open) return;
      if (!a.crop) { toast("No black border found around this photo."); return; }
      this.#reset(); // the suggestion is for the photo as it was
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
    this.base = null;
    const move = (ev) => {
      const dx = (ev.clientX - x0) / bounds.width, dy = (ev.clientY - y0) / bounds.height;
      // A locked ratio always holds; in Free, Shift holds the shape the box had.
      const ratio = this.aspect ? this.#fracRatio(this.aspect) : ev.shiftKey ? startRatio : null;
      const want = dir === "move" ? moved(start, dx, dy) : resized(start, dir, dx, dy, ratio);
      this.rect = this.#constrain(start, want);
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
    const want = e.shiftKey ? resized(this.rect, "se", dx, dy, ratio) : moved(this.rect, d[0], d[1]);
    this.rect = this.#constrain(this.rect, want);
    this.base = null;
    this.#draw();
  }

  // ---------------------------------------------------------------- saving

  async #save(mode) {
    const { l, t, r, b } = this.rect;
    for (const btn of this.saveBtns) btn.disabled = true;
    try {
      const result = await api.post(`/api/media/${this.item.id}/edit`, {
        crop: { left: clamp(l, 0, 1), top: clamp(t, 0, 1), right: clamp(r, 0, 1), bottom: clamp(b, 0, 1) },
        rotate: this.turns * 90, flip: this.mirror, angle: this.angle, mode,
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

/** A box of ``w`` × ``hh`` (fractions) centred where ``rect`` is, kept inside the frame. */
function placed(rect, w, hh) {
  const l = clamp((rect.l + rect.r) / 2 - w / 2, 0, 1 - w);
  const t = clamp((rect.t + rect.b) / 2 - hh / 2, 0, 1 - hh);
  return { l, t, r: l + w, b: t + hh };
}
