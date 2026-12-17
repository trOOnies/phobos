// Before / after for a Clean up suggestion that crops (black borders, several screens, posts):
// the photo as it is, with the part that would be kept outlined, next to that part alone.
// Keys: ←/→ previous/next, C or Enter crop (1, 2… with several choices), Del trash, Esc close.

import { button, h, icon } from "./ui.js";

export class CompareDialog {
  constructor() {
    this.title = h("strong");
    this.counter = h("span.muted");
    this.before = h("figure.cmp-before");
    this.after = h("figure.cmp-after");
    this.actions = h("div.row.cmp-actions");
    this.prevBtn = button("Previous", { cls: "btn", icon: "left", title: "Previous (←)", onclick: () => this.#go(-1) });
    this.nextBtn = button("Skip", { cls: "btn", icon: "right", title: "Leave this one and show the next (→)", onclick: () => this.#go(1) });
    this.dialog = h("dialog.compare", { "aria-labelledby": "cmp-title", closedby: "any" },
      h("div.cmp-head", {},
        h("div.cmp-title", { id: "cmp-title" }, this.title, this.counter),
        h("button.icon-btn", { type: "button", "aria-label": "Close (Esc)", title: "Close (Esc)", onclick: () => this.dialog.close() }, icon("close"))),
      h("div.cmp-body", {}, this.before, h("div.cmp-arrow", { "aria-hidden": "true" }, icon("right")), this.after),
      h("div.cmp-foot", {}, h("div.row", {}, this.prevBtn, this.nextBtn), this.actions));
    this.dialog.addEventListener("keydown", (e) => this.#onKey(e));
    this.dialog.addEventListener("close", () => this.onClose?.(this.item));
    document.body.append(this.dialog);
    this.busy = false;
  }

  /**
   * Show ``list.items[index]``. ``choices(item)`` gives what can be kept: [{ label, title, box }]
   * (box in fractions of the photo); ``keep(item, box)`` and ``trash(item)`` resolve true once
   * done, and the item has then left ``list.items``. ``onClose(item)`` gets the one on screen.
   */
  open({ list, index, choices, keep, trash, trashLabel = "Trash", afterLabel = "After cropping", onClose }) {
    Object.assign(this, { list, idx: index, choices, keep, trash, trashLabel, afterLabel, onClose });
    if (!this.dialog.open) this.dialog.showModal();
    this.#render();
  }

  get item() { return this.list?.items[this.idx]; }

  #go(delta) {
    const next = this.idx + delta;
    if (this.busy || next < 0 || next >= this.list.items.length) return;
    this.idx = next;
    this.#render();
  }

  async #run(action) {
    if (this.busy) return;
    this.busy = true;
    this.dialog.classList.add("busy");
    try {
      if (!(await action())) return;
      // The item left the list: the next one moves into its place.
      if (!this.list.items.length) return this.dialog.close();
      this.idx = Math.min(this.idx, this.list.items.length - 1);
      this.#render();
    } finally {
      this.busy = false;
      this.dialog.classList.remove("busy");
    }
  }

  #render() {
    const item = this.item;
    if (!item) return this.dialog.close();
    const choices = this.choices(item);
    this.title.textContent = item.original_name;
    this.counter.textContent = `${this.idx + 1} of ${this.list.items.length}`;
    this.prevBtn.disabled = this.idx === 0;
    this.nextBtn.disabled = this.idx >= this.list.items.length - 1;

    const W = item.width || 0, Hh = item.height || 0;
    const size = (box) => W && Hh ? `${Math.round((box.right - box.left) * W)} × ${Math.round((box.bottom - box.top) * Hh)}` : "";
    const many = choices.length > 1;

    // Before: the photo, the part to keep outlined (and the rest dimmed, with one choice).
    const img = h("img", { src: item.preview_url, alt: item.description || item.original_name, draggable: false });
    const boxes = choices.map((c, i) => h(`div.cmp-box${many ? "" : ".dim"}`, {
      style: `left:${c.box.left * 100}%;top:${c.box.top * 100}%;width:${(c.box.right - c.box.left) * 100}%;height:${(c.box.bottom - c.box.top) * 100}%`,
    }, many ? h("span", { text: String(i + 1) }) : null));
    this.before.replaceChildren(
      h("figcaption", {}, h("span", { text: "Now" }), h("span.muted", { text: W && Hh ? `${W} × ${Hh}` : "" })),
      h("div.cmp-frame", {}, img, ...boxes));

    // After: each part alone, drawn from the same picture once it has loaded.
    const canvases = choices.map(() => h("canvas"));
    this.after.replaceChildren(...choices.map((c, i) => h("div.cmp-choice", {},
      h("figcaption", {},
        h("span", { text: many ? `${i + 1}. ${c.label.replace(/^Keep /, "")}` : this.afterLabel }),
        h("span.muted", { text: size(c.box) })),
      canvases[i])));
    this.after.style.setProperty("--choices", String(choices.length));
    const draw = () => {
      if (this.item?.id !== item.id) return;
      const [iw, ih] = [img.naturalWidth, img.naturalHeight];
      choices.forEach((c, i) => {
        const sx = c.box.left * iw, sy = c.box.top * ih;
        const sw = Math.max(1, (c.box.right - c.box.left) * iw), sh = Math.max(1, (c.box.bottom - c.box.top) * ih);
        const cv = canvases[i];
        cv.width = Math.round(sw);
        cv.height = Math.round(sh);
        cv.getContext("2d").drawImage(img, sx, sy, sw, sh, 0, 0, cv.width, cv.height);
      });
    };
    if (img.complete && img.naturalWidth) draw(); else img.addEventListener("load", draw, { once: true });

    this.actions.replaceChildren(
      button(this.trashLabel, { cls: "btn danger", icon: "trash", title: `${this.trashLabel} (Del)`, onclick: () => this.#run(() => this.trash(item)) }),
      ...choices.map((c, i) => button(c.label, {
        cls: "btn primary", icon: "crop", title: `${c.title} (${many ? i + 1 : "C"})`,
        onclick: () => this.#run(() => this.keep(item, c.box)),
      })));
    this.actions.lastElementChild?.focus();
  }

  #onKey(e) {
    if (e.ctrlKey || e.metaKey || e.altKey || !this.item) return;
    const choices = this.choices(this.item);
    let act = null;
    if (e.key === "ArrowLeft") act = () => this.#go(-1);
    else if (e.key === "ArrowRight") act = () => this.#go(1);
    else if (e.key === "Delete") act = () => this.#run(() => this.trash(this.item));
    else if ((e.key === "c" || e.key === "C" || (e.key === "Enter" && !e.target.closest("button"))) && choices.length === 1) {
      act = () => this.#run(() => this.keep(this.item, choices[0].box));
    } else if (/^[1-9]$/.test(e.key) && choices[Number(e.key) - 1]) {
      act = () => this.#run(() => this.keep(this.item, choices[Number(e.key) - 1].box));
    }
    if (!act) return;
    e.preventDefault();
    act();
  }
}
