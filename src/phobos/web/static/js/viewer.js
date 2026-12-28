// Full-screen viewer (<dialog> opened with showModal()).
// Keys: ←/→ navigate, F favorite, I info, T tag a person or pet (box around a face),
// A add to album, E edit (crop and rotate), Del trash, Esc close.

import { api } from "./api.js";
import { CropEditor } from "./editor.js";
import { canFindFaces, findFaces } from "./facefinder.js";
import { FaceLayer } from "./faces.js";
import { invalidatePeople, kindIcon, pickPerson } from "./people.js";
import { editPlace, formatPlace, invalidatePlaces, placeHref } from "./places.js";
import {
  albumToast, formatBytes, formatDateTime, formatDuration, formatLongDate, h, icon, isEnter, toast,
  toastError,
} from "./ui.js";

const INFO_KEY = "phobos.viewer.info";

export class Viewer {
  constructor({ pickAlbum, onChange, onRemove, onRestore }) {
    this.onRestore = onRestore; // (ids) => void, "Undo" after trashing
    this.dialog = document.getElementById("viewer");
    this.stage = document.getElementById("v-stage");
    this.info = document.getElementById("v-info");
    this.pickAlbum = pickAlbum;
    this.onChange = onChange; // (item, grid) => void, after an edit
    this.onRemove = onRemove; // (ids, grid) => void, after trash/restore
    this.grid = null;
    this.idx = 0;
    this.id = null; // id of items[idx]: loads can insert items before it while open
    this.detail = null; // full record of the current item (tags, albums)
    this.btn = Object.fromEntries([...this.dialog.querySelectorAll("[data-v]")].map((b) => [b.dataset.v, b]));
    // Name suggestions for the people & pets field.
    this.faces = null; // FaceLayer over the current photo

    try { this.info.hidden = localStorage.getItem(INFO_KEY) !== "1"; } catch { /* storage unavailable */ }
    this.btn.info.setAttribute("aria-pressed", String(!this.info.hidden));

    this.dialog.addEventListener("click", (e) => {
      const action = e.target.closest("[data-v]")?.dataset.v;
      if (action && action !== "download") this.#act(action);
    });
    this.editor = new CropEditor(this.dialog);
    this.dialog.addEventListener("keydown", (e) => this.#onKey(e));
    // Esc while cropping (or drawing a face box) stops that, not the viewer.
    this.dialog.addEventListener("cancel", (e) => {
      if (this.editor.open) { e.preventDefault(); this.editor.cancel(); }
      else if (this.faces?.drawing) { e.preventDefault(); this.faces.cancel(); }
    });
    this.dialog.addEventListener("close", () => this.#onClose());
    // A face-finding job may have tagged faces in the photo on screen.
    addEventListener("phobos:faces-found", () => { if (this.dialog.open && this.item) this.#loadDetail(); });
  }

  get item() {
    const items = this.grid?.items;
    if (!items) return undefined;
    if (this.id !== null && items[this.idx]?.id !== this.id) {
      const at = items.findIndex((i) => i.id === this.id);
      if (at >= 0) this.idx = at;
    }
    return items[this.idx];
  }

  open(grid, idx) {
    this.grid = grid;
    this.idx = idx;
    if (!this.dialog.open) this.dialog.showModal();
    this.#render();
  }

  #onClose() {
    if (this.editor.open) this.editor.cancel();
    this.faces?.destroy();
    this.faces = null;
    this.stage.replaceChildren(); // stops video playback
    const tile = this.item && this.grid.tileFor(this.item.id);
    if (tile) {
      tile.scrollIntoView({ block: "nearest" });
      tile.focus({ preventScroll: true });
    }
  }

  #onKey(e) {
    if (this.editor.open || this.faces?.drawing) return;
    if (e.target.closest("input, textarea")) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const map = { ArrowLeft: "prev", ArrowRight: "next", f: "favorite", i: "info", t: "face", a: "album", e: "edit", Delete: "trash" };
    const action = map[e.key] ?? map[e.key.toLowerCase()];
    if (!action) return;
    // Let the video element handle arrow keys (seeking) when it has focus.
    if (e.target.tagName === "VIDEO" && e.key.startsWith("Arrow")) return;
    e.preventDefault();
    this.#act(action);
  }

  async #act(action) {
    const item = this.item;
    try {
      switch (action) {
        case "close": return this.dialog.close();
        case "prev": return this.#go(-1);
        case "next": return this.#go(1);
        case "info": {
          this.info.hidden = !this.info.hidden;
          this.btn.info.setAttribute("aria-pressed", String(!this.info.hidden));
          try { localStorage.setItem(INFO_KEY, this.info.hidden ? "0" : "1"); } catch { /* ignore */ }
          if (!this.info.hidden) this.#renderInfo();
          this.#renderFaces();
          return;
        }
        case "face": return this.#tagFace();
        case "favorite": {
          const updated = await api.patch(`/api/media/${item.id}`, { favorite: !item.favorite });
          this.#updated(updated);
          return;
        }
        case "album": {
          const album = await this.pickAlbum({ contains: (this.detail?.albums ?? []).map((x) => x.id) });
          if (!album) return;
          const r = await api.action([item.id], "add_to_album", { album_id: album.id });
          albumToast(album, { added: r.affected, onOpen: () => this.dialog.close() });
          // A list that hides items in albums (the Library, unless "Show items in albums" is on)
          // drops it, and the viewer moves on to the next one.
          if (this.grid.hidesAlbumItems) return this.#removeCurrent(item);
          this.#loadDetail();
          return;
        }
        case "edit": {
          if (!editable(item)) return;
          const result = await this.editor.edit(item);
          if (result) this.#edited(item, result);
          return;
        }
        case "trash": {
          if (item.deleted_at) return;
          await api.action([item.id], "trash", { reason: this.grid.trashReason });
          toast("Moved to trash", {
            action: "Undo",
            onAction: () => this.onRestore([item.id]),
          });
          return this.#removeCurrent(item);
        }
      }
    } catch (err) {
      toastError(err);
    }
  }

  /** ``item`` (the one on screen) left the list: show the next one, or the previous if it was last. */
  #removeCurrent(item) {
    const wasLast = this.idx >= this.grid.items.length - 1;
    this.onRemove([item.id], this.grid);
    if (!this.grid.items.length) return this.dialog.close();
    if (wasLast) this.idx = this.grid.items.length - 1;
    this.#render();
  }

  async #go(delta) {
    const item = this.item;
    if (!item) return;
    // The grid loads months as they scroll into view: load the next one if it isn't yet.
    await this.grid.loadAround?.(item.id, delta);
    if (this.item?.id !== item.id) return; // moved on meanwhile
    const next = this.idx + delta;
    if (next < 0) return;
    if (next >= this.grid.items.length) {
      if (this.grid.done) return;
      await this.grid.loadMore();
      if (next >= this.grid.items.length) return;
    }
    this.idx = next;
    this.#render();
  }

  /** After a crop: show the new photo where the old one was (or right after it, for a copy). */
  #edited(old, { media, replaced }) {
    if (replaced) {
      toast("Cropped. The original is in the Trash.", {
        action: "Undo",
        onAction: async () => {
          try {
            await api.action([media.id], "trash");
            if (this.dialog.open) this.dialog.close();
            this.onRestore([old.id]); // brings the original back and reloads the view
          } catch (err) { toastError(err); }
        },
      });
      if (this.grid.swap?.(old.id, media)) return this.#render();
      this.onRemove([old.id], this.grid); // a list that can't show the new item: drop the old one
      if (!this.grid.items.length) return this.dialog.close();
      this.idx = Math.min(this.idx, this.grid.items.length - 1);
      return this.#render();
    }
    toast("Saved a cropped copy next to the original.");
    if (this.grid.insertAfter?.(old.id, media)) {
      this.idx += 1;
      this.#render();
    }
  }

  #updated(item) {
    this.detail = item;
    this.onChange(item, this.grid);
    this.#renderBar();
    if (!this.info.hidden) this.#renderInfo();
    this.#renderFaces();
  }

  /** Face boxes on the photo: shown while the details panel is open, or while drawing. */
  #renderFaces() {
    if (!this.faces) return;
    this.faces.show(this.detail?.people ?? []);
    this.stage.classList.toggle("show-faces", !this.info.hidden);
    this.faces.layout(); // the panel opening or closing resizes the photo
  }

  /**
   * Drag a box around a face, then say whose it is (or pass a face already tagged, to
   * move its box). Tags them in the photo if they weren't yet. "Unknown" can be picked
   * too, to name the face later.
   */
  async #tagFace(tagged = null) {
    const item = this.item;
    if (!this.faces || !canTagFaces(item)) return;
    if (this.info.hidden) await this.#act("info"); // show the other boxes and the names
    const whose = tagged?.unknown ? "this" : tagged ? `${tagged.name}'s` : "a";
    const face = await this.faces.draw(`Drag a box around ${whose} face`);
    if (!face || this.item?.id !== item.id) return;
    try {
      if (tagged) {
        this.#updated(await api.patch(`/api/faces/${tagged.face_id}`, { face }));
        return;
      }
      const who = await pickPerson({ contains: this.#taggedIds(), unknown: true });
      if (!who) return this.#renderFaces(); // drops the drawn box
      const updated = await api.put(`/api/media/${item.id}/people/${who.id}`, { face });
      invalidatePeople();
      this.#updated(updated);
    } catch (err) { toastError(err); this.#renderFaces(); }
  }

  /** People tagged in the photo (not "Unknown", which can be there more than once). */
  #taggedIds() {
    return (this.detail?.people ?? []).filter((p) => !p.unknown).map((p) => p.id);
  }

  /** Say who an "Unknown" face is. */
  async #nameFace(p) {
    const item = this.item;
    const who = await pickPerson({ title: "Who is this?", contains: this.#taggedIds() });
    if (!who || this.item?.id !== item.id) return;
    try {
      this.#updated(await api.patch(`/api/faces/${p.face_id}`, { person_id: who.id }));
      invalidatePeople();
    } catch (err) { toastError(err); }
  }

  #render() {
    this.id = this.grid.items[this.idx]?.id ?? null;
    const item = this.item;
    if (!item) return;
    this.detail = null;
    this.#renderBar();
    this.#renderMedia(item);
    if (!this.info.hidden) this.#renderInfo();
    this.#loadDetail();
    // Near the end of what's loaded? Fetch the next page in the background.
    if (this.grid.items.length - this.idx < 10) this.grid.loadMore();
    this.#prefetch();
  }

  async #loadDetail() {
    const id = this.item.id;
    try {
      const detail = await api.get(`/api/media/${id}`);
      if (this.item?.id !== id) return;
      this.detail = detail;
      if (!this.info.hidden) this.#renderInfo();
      this.#renderFaces();
    } catch (err) {
      toastError(err);
    }
  }

  #prefetch() {
    for (const d of [1, -1, 2]) {
      const it = this.grid.items[this.idx + d];
      if (it?.kind === "image") new Image().src = it.preview_url;
    }
  }

  #renderBar() {
    const item = this.item;
    document.getElementById("v-date").textContent = formatLongDate(item.taken_at);
    document.getElementById("v-name").textContent = item.original_name;
    this.btn.favorite.setAttribute("aria-pressed", String(!!item.favorite));
    this.btn.download.href = item.download_url;
    this.btn.trash.hidden = !!item.deleted_at;
    this.btn.album.hidden = !!item.deleted_at;
    this.btn.face.hidden = !canTagFaces(item);
    this.btn.edit.hidden = !editable(item);
    this.btn.prev.disabled = this.idx === 0 && !this.grid.hasNewer;
    this.btn.next.disabled = this.grid.done && this.idx >= this.grid.items.length - 1;
  }

  #renderMedia(item) {
    this.faces?.destroy();
    this.faces = null;
    if (item.kind === "image") {
      const img = h("img", { src: item.preview_url, alt: item.description || item.original_name });
      this.stage.replaceChildren(img);
      this.faces = new FaceLayer(img, this.stage, {
        onOpen: (p) => { this.dialog.close(); location.hash = `#/people/${p.id}`; },
        onName: (p) => this.#nameFace(p),
      });
      this.#renderFaces();
      return;
    }
    const video = h("video", {
      src: item.original_url, controls: true, autoplay: true, playsInline: true, preload: "metadata",
      poster: item.thumb_url,
    });
    video.addEventListener("error", () => {
      this.stage.replaceChildren(h("div.unplayable", {},
        icon("video"),
        h("p", { text: "This browser can't play this video format (e.g. HEVC, AVI, MKV codecs)." }),
        h("a.btn.primary", { href: item.download_url, download: "" }, icon("download"), h("span", { text: "Download original" }))));
    });
    this.stage.replaceChildren(video);
  }

  #renderInfo() {
    const item = this.detail ?? this.item;
    const save = async (body) => {
      try {
        this.#updated(await api.patch(`/api/media/${item.id}`, body));
      } catch (err) {
        toastError(err);
      }
    };

    const desc = h("textarea", { rows: 3, placeholder: "Add a description", value: item.description ?? "", maxLength: 5000 });
    desc.addEventListener("change", () => save({ description: desc.value }));

    const when = h("input", { type: "datetime-local", step: 1, value: item.taken_at });
    when.addEventListener("change", () => when.value && save({ taken_at: when.value }));

    const tags = this.detail?.tags ?? [];
    const tagInput = h("input", { placeholder: "Add tag, press Enter", maxLength: 64, "aria-label": "Add tag" });
    tagInput.addEventListener("keydown", (e) => {
      if (isEnter(e) && tagInput.value.trim()) {
        e.preventDefault();
        save({ tags: [...tags, tagInput.value.trim()] });
      }
    });
    const tagChips = tags.map((t) =>
      h("span.chip", {},
        h("a", { href: `#/library?tag=${encodeURIComponent(t)}`, text: t, onclick: () => this.dialog.close() }),
        h("button", { type: "button", "aria-label": `Remove tag ${t}`, onclick: () => save({ tags: tags.filter((x) => x !== t) }) }, icon("close"))));

    const albums = (this.detail?.albums ?? []).map((a) =>
      h("a.chip", { href: `#/albums/${a.id}`, onclick: () => this.dialog.close() }, icon("album"), h("span", { text: a.name })));

    const rows = [
      ["Taken", `${formatDateTime(item.taken_at)}${item.taken_at_source === "exif" || item.taken_at_source === "video" ? "" : ` (from ${item.taken_at_source})`}`],
      ["File", item.original_name],
      item.format ? ["Format", `${item.format} · ${item.mime}`] : null,
      ["Size", `${item.width && item.height ? `${item.width} × ${item.height} · ` : ""}${formatBytes(item.size)}`],
      item.duration ? ["Length", formatDuration(item.duration)] : null,
      item.camera_model || item.camera_make ? ["Camera", [item.camera_make, item.camera_model].filter(Boolean).join(" ")] : null,
      ["Stored as", item.rel_path],
    ].filter(Boolean);

    const location = this.#placeSection(item, save);
    const people = this.#peopleSection(item);

    this.info.replaceChildren(...[
      h("h2", { text: "Details" }),
      h("section", {}, h("span.label", { text: "Description" }), desc),
      h("dl.kv", {}, rows.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])),
      location,
      people,
      h("section", {}, h("span.label", { text: "Date & time" }), when),
      h("section", {}, h("span.label", { text: "Tags" }), h("div.chips", {}, tagChips), tagInput),
      h("section", {}, h("span.label", { text: "Albums" }),
        albums.length ? h("div.chips", {}, albums) : h("span", { text: "Not in any album", style: "color:#9a929c" })),
    ].filter(Boolean));
  }

  /** Where it was taken: the place name (links to everything from there) and the GPS spot. */
  #placeSection(item, save) {
    const hasGps = item.latitude !== null && item.latitude !== undefined;
    const name = formatPlace(item);
    const change = h("button.link-btn", {
      type: "button", text: name ? "Change" : "Add place",
      onclick: async () => {
        const answer = await editPlace({ current: item, canReset: item.place_source === "manual" });
        if (!answer) return;
        await save({ place: answer.reset ? null : answer.place });
        invalidatePlaces();
      },
    });
    let map = null;
    if (hasGps) {
      const { latitude: lat, longitude: lon } = item;
      map = h("a.coords", { href: `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=15/${lat}/${lon}`, target: "_blank", rel: "noopener noreferrer", title: "Open the map (OpenStreetMap, online)" },
        `${lat.toFixed(5)}, ${lon.toFixed(5)} ↗`);
    }
    const note = item.place_source === "manual" ? "typed in" : hasGps && !name ? "no town nearby" : "";
    return h("section.place", {},
      h("span.label", { text: "Place" }),
      name
        ? h("a.place-name", { href: placeHref(item), title: "Everything from here", onclick: () => this.dialog.close() }, icon("pin"), h("span", { text: name }))
        : h("span.muted-dark", { text: hasGps ? "Unknown place" : "No location saved" }),
      h("div.place-meta", {}, map, note ? h("small", { text: note }) : null, change));
  }

  /**
   * Who is in it: a chip for each person or pet tagged by their face (hovering one lights
   * up their box), and a button to tag someone else. Only photos can have people.
   */
  #peopleSection(item) {
    if (item.kind !== "image") return null;
    const people = this.detail?.people ?? [];
    const remove = async (p) => {
      try {
        this.#updated(await api.del(`/api/faces/${p.face_id}`));
        invalidatePeople();
      } catch (err) { toastError(err); }
    };
    const editable = canTagFaces(item);
    const chips = people.map((p) => {
      // An "Unknown" face: its name is a button that asks who it is.
      const name = p.unknown
        ? h("button.chip-name", { type: "button", onclick: () => this.#nameFace(p), title: "Who is this?" },
          icon("face"), h("span", { text: "Unknown · who is this?" }))
        : h("a", { href: `#/people/${p.id}`, onclick: () => this.dialog.close(), title: `Everything with ${p.name}` },
          icon(kindIcon(p.kind)), h("span", { text: p.name }));
      const whose = p.unknown ? "this" : `${p.name}'s`;
      return h("span.chip", {
        onpointerenter: () => this.faces?.highlight(p.face_id),
        onpointerleave: () => this.faces?.highlight(null),
      },
        name,
        editable ? h("button", { type: "button", "aria-label": `Move ${whose} face box`, title: `Move ${whose} face box`,
          onclick: () => this.#tagFace(p) }, icon("face")) : null,
        h("button", { type: "button", "aria-label": p.unknown ? "Untag this face" : `${p.name} isn't in this`,
          title: p.unknown ? "Not a face, or nobody to name" : `${p.name} isn't in this`,
          onclick: () => remove(p) }, icon("close")));
    });
    const tagFace = editable
      ? h("button.link-btn.tag-face", { type: "button", onclick: () => this.#tagFace() }, icon("face"), h("span", { text: "Tag someone (T)" }))
      : null;
    const find = editable && canFindFaces()
      ? h("button.link-btn.tag-face", {
        type: "button", title: "Ask the face detector for the faces in this photo; new ones are tagged Unknown",
        onclick: () => findFaces({ ids: [item.id], again: true }).catch(toastError),
      }, icon("search"), h("span", { text: "Find faces" }))
      : null;
    if (!chips.length && !tagFace) return null;
    return h("section.people-field", {},
      h("span.label", { text: "People & pets" }),
      chips.length ? h("div.chips", {}, chips) : null,
      h("div.row", {}, tagFace, find));
  }
}

/** Photos whose faces can be marked (not videos or trashed items). */
function canTagFaces(item) {
  return item.kind === "image" && !item.deleted_at;
}

/** Photos that can be cropped (not videos, GIFs or trashed items). */
function editable(item) {
  return item.kind === "image" && item.mime !== "image/gif" && !item.deleted_at;
}
