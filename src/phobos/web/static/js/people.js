// People and pets: who is in a photo, each tagged by a box around their face (see
// faces.js). Names are whatever the user likes.

import { api } from "./api.js";
import { button, h, icon, plural, toastError } from "./ui.js";

let cache = null;

/** Everyone, sorted by name (cached until something changes). */
export function loadPeople() {
  cache ??= api.get("/api/people").catch((err) => { cache = null; throw err; });
  return cache;
}

export function invalidatePeople() {
  cache = null;
}

export const kindIcon = (kind) => (kind === "animal" ? "paw" : "person");
export const kindLabel = (kind) => (kind === "animal" ? "Animal" : "Person");

const sameName = (a, b) => a.trim().toLocaleLowerCase() === b.trim().toLocaleLowerCase();

export async function createPerson(name, kind) {
  const person = await api.post("/api/people", { name, kind });
  invalidatePeople();
  return person;
}

function closed(dialog) {
  return new Promise((resolve) => dialog.addEventListener("close", () => {
    const v = dialog.returnValue;
    dialog.returnValue = "";
    resolve(v);
  }, { once: true }));
}

function cover(person, size = "") {
  return person.cover_id
    ? h("img", { src: `/api/media/${person.cover_id}/thumb`, alt: "", loading: "lazy" })
    : h(`span.ph${size}`, {}, icon(kindIcon(person.kind)));
}

// ------------------------------------------------------------------ picker

/**
 * "Whose face is this?" - pick someone, or add someone new. The built-in "Unknown" is
 * only offered when ``unknown`` is set (marking a face to name later).
 * @param {{contains?: number[], title?: string, unknown?: boolean}} opts
 *   contains: people already tagged in the photo
 * @returns {Promise<object|null>} the person (created if new)
 */
export async function pickPerson({ contains = [], title = "Whose face is this?", unknown = false } = {}) {
  const d = document.getElementById("person-picker");
  const list = d.querySelector("#person-choices");
  const filter = d.querySelector("#person-filter");
  const nameInput = d.querySelector("#person-new-name");
  d.querySelector("#person-picker-title").textContent = title;
  const people = (await loadPeople()).filter((p) => unknown || !p.is_unknown);
  const already = new Set(contains);
  nameInput.value = "";
  filter.value = "";
  filter.hidden = people.length < 8;
  d.querySelector('input[name="picker-kind"][value="person"]').checked = true;

  const rows = people.map((p) => h("button", { type: "submit", value: `p:${p.id}`, dataset: { name: p.name.toLocaleLowerCase() } },
    cover(p),
    h("span", {}, h("strong", { text: p.name }),
      h("small", { text: `${kindLabel(p.kind)} · ${plural(p.count, "item")}${already.has(p.id) ? " · already tagged" : ""}` })),
    already.has(p.id) ? icon("check") : null));
  list.replaceChildren(...rows);
  if (!people.length) list.append(h("p.muted", { text: "Nobody yet - add the first person or pet below." }));
  filter.oninput = () => {
    const q = filter.value.trim().toLocaleLowerCase();
    for (const r of rows) r.hidden = !r.dataset.name.includes(q);
  };

  const result = closed(d);
  d.showModal();
  (people.length >= 8 ? filter : people.length ? list.querySelector("button") : nameInput).focus();
  const value = await result;
  if (value.startsWith("p:")) return people.find((p) => p.id === Number(value.slice(2))) ?? null;
  const name = nameInput.value.trim();
  if (value !== "new" || !name) return null;
  // Typing a name that's taken picks that person instead of failing.
  const existing = (await loadPeople()).find((p) => sameName(p.name, name));
  if (existing?.is_unknown && !unknown) return null;
  if (existing) return existing;
  const kind = d.querySelector('input[name="picker-kind"]:checked')?.value ?? "person";
  return createPerson(name, kind);
}

// ------------------------------------------------------------------ card photo

const COVER_CHOICES = 500;

/**
 * Pick the photo on someone's card, from the photos they're tagged in.
 * @returns {Promise<{media_id: number|null}|null>} the photo (null id: back to the first
 *   photo they were tagged in), or null when cancelled
 */
export async function pickCover(person) {
  const d = document.getElementById("cover-picker");
  const list = d.querySelector("#cover-choices");
  const page = await api.media({ person: person.id, kind: "image" }, null, COVER_CHOICES);
  d.querySelector("#cover-picker-title").textContent = `Choose ${person.name}'s photo`;
  // Only offered while a photo other than the default one is picked.
  d.querySelector("#cover-reset").hidden = person.cover_media_id === null || person.cover_media_id !== person.cover_id;
  list.replaceChildren(...page.items.map((m) => {
    const current = m.id === person.cover_id;
    return h("button", {
      type: "submit", value: `m:${m.id}`, "aria-current": String(current),
      "aria-label": `${m.original_name}${current ? " (the photo now)" : ""}`, title: m.original_name,
    }, h("img", { src: m.thumb_url, alt: "", loading: "lazy" }), current ? icon("check") : null);
  }));
  if (!page.items.length) list.append(h("p.muted", { text: `No photos of ${person.name} yet.` }));

  const result = closed(d);
  d.showModal();
  (list.querySelector('[aria-current="true"]') ?? list.querySelector("button"))?.focus();
  const value = await result;
  if (value === "reset") return { media_id: null };
  if (value.startsWith("m:")) return { media_id: Number(value.slice(2)) };
  return null;
}

// ------------------------------------------------------------------ add / edit form

/** @returns {Promise<{name: string, kind: string} | null>} */
export async function personForm({ title = "Add someone", name = "", kind = "person", confirm = "Save" } = {}) {
  const d = document.getElementById("person-form");
  d.querySelector("#person-form-title").textContent = title;
  d.querySelector("#person-form-ok").textContent = confirm;
  const input = d.querySelector("#person-form-name");
  input.value = name;
  d.querySelector(`input[name="form-kind"][value="${kind}"]`).checked = true;
  const result = closed(d);
  d.showModal();
  input.focus();
  input.select();
  if ((await result) !== "ok" || !input.value.trim()) return null;
  return { name: input.value.trim(), kind: d.querySelector('input[name="form-kind"]:checked').value };
}

// ------------------------------------------------------------------ people page (#/people)

export async function renderPeople(view) {
  invalidatePeople();
  const people = await loadPeople();
  const add = button("Add someone", {
    cls: "btn primary", icon: "plus",
    onclick: async () => {
      const form = await personForm({ confirm: "Add" });
      if (!form) return;
      try {
        const p = await createPerson(form.name, form.kind);
        location.hash = `#/people/${p.id}`;
      } catch (err) { toastError(err); }
    },
  });
  const card = (p) => h("a.album-card.person-card", { href: `#/people/${p.id}` },
    h("div.cover", {}, cover(p)),
    h("h3", {}, h("span", { text: p.name })),
    h("p", {}, icon(kindIcon(p.kind)), h("span", { text: plural(p.count, "item") })));
  const named = people.filter((p) => !p.is_unknown);
  const unknown = people.find((p) => p.is_unknown);
  const humans = named.filter((p) => p.kind !== "animal");
  const animals = named.filter((p) => p.kind === "animal");
  const group = (title, list) => (list.length
    ? h("section.people-group", {}, h("h2", { text: `${title} · ${list.length.toLocaleString()}` }), h("div.albums.people", {}, list.map(card)))
    : null);
  const meta = `${humans.length.toLocaleString()} ${humans.length === 1 ? "person" : "people"} · ${plural(animals.length, "animal")}`;
  // "You" is always there, so the hint shows until someone else is added or you're tagged.
  const started = named.some((p) => !p.is_self || p.count) || unknown?.faces;
  // Faces found in photos that nobody has named yet (see facefinder.js).
  const toName = unknown?.faces
    ? h("a.unknown-banner", { href: `#/people/${unknown.id}` },
      h("div.cover", {}, cover(unknown)),
      h("span", {}, h("strong", { text: `${plural(unknown.faces, "face")} to name` }),
        h("small", { text: `Found in ${plural(unknown.count, "photo")}. Open Unknown to say who they are.` })),
      icon("right"))
    : null;
  view.replaceChildren(h("div.page", {},
    h("div.page-head", {}, h("h1", { text: "People & pets" }), h("span.meta", { text: meta }), h("div.actions", {}, add)),
    toName,
    h("div", {}, group("People", humans), group("Animals", animals)),
    started ? null : h("div.empty", {}, icon("people"),
      h("h2", { text: "Who's in your photos?" }),
      h("p", { text: "Open a photo and press P to add the people and pets in it – type “You” for yourself – or select several and choose “People”." }),
      add.cloneNode(true)),
  ));
  // cloneNode drops listeners: wire the empty-state copy too.
  view.querySelector(".empty .btn")?.addEventListener("click", () => add.click());
}
