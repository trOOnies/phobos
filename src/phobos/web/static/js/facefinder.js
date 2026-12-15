// Finding faces with the detection server set up in the config (detectors: faces: <url>),
// in picked photos or a whole album, as a background job. The faces it finds are tagged
// "Unknown" until they're named on Unknown's page (#/people/<id>), which lists them as
// "Faces to name".

import { api } from "./api.js";
import { invalidatePeople, pickPerson } from "./people.js";
import { button, h, icon, plural, progressBar, toast, toastError } from "./ui.js";

const POLL_MS = 1000;
const PAGE = 120;

let detectors = { faces: false, unknownId: null };

/** Ask the server what it can find (call once at startup; canFindFaces() is false until then). */
export async function loadDetectors() {
  try {
    const info = await api.get("/api/info");
    detectors = { faces: info.detectors.includes("faces"), unknownId: info.unknown_person_id };
  } catch { /* stays off */ }
  return detectors;
}

export const canFindFaces = () => detectors.faces;

/**
 * Find the faces in some photos (``ids``) or in an album (``album_id``) and follow the job.
 * Videos are left out; photos looked at before are skipped unless ``again``.
 */
export async function findFaces({ ids, album_id, again = false }) {
  const job = await api.post("/api/jobs/faces", { ids, album_id, again });
  follow(job);
  return job;
}

/** Keep following face jobs that were running when the page was (re)loaded. */
export async function resumeFaceJobs() {
  try {
    for (const job of await api.get("/api/jobs")) {
      if (job.kind === "faces" && !job.finished_at) follow(job);
    }
  } catch { /* nothing to resume */ }
}

const following = new Set();

/** A progress message while the job runs, then what it found, with a link to name them. */
function follow(job) {
  if (following.has(job.id)) return;
  following.add(job.id);
  const bar = progressBar("Finding faces", null);
  const text = h("span");
  const show = (j) => {
    text.textContent = `Finding faces · ${j.path}${j.total ? ` · ${j.processed.toLocaleString()} of ${plural(j.total, "photo")}` : ""}`;
    bar.set(j.status === "running" && j.total ? j.processed / j.total : null);
  };
  show(job);
  const el = toast(h("span.task-toast", {}, text, bar.el), {
    timeout: 0, action: "Cancel",
    onAction: () => api.post(`/api/jobs/${job.id}/cancel`).catch(toastError),
  });
  const poll = async () => {
    let j;
    try {
      j = await api.get(`/api/jobs/${job.id}`);
    } catch {
      following.delete(job.id);
      el.remove(); // the server went away (Exit) or forgot the job
      return;
    }
    if (!j.finished_at) {
      if (el.isConnected) show(j);
      setTimeout(poll, POLL_MS);
      return;
    }
    following.delete(job.id);
    el.remove();
    finished(j);
  };
  setTimeout(poll, POLL_MS);
}

function finished(job) {
  invalidatePeople();
  dispatchEvent(new CustomEvent("phobos:faces-found", { detail: job }));
  if (job.status === "failed") {
    toast(`Finding faces stopped: ${job.message}`, { error: true });
    return;
  }
  const what = job.status === "cancelled" ? `Stopped finding faces. ${job.message}` : job.message;
  if (!job.faces) {
    toast(`${what}.`);
    return;
  }
  // The link to name them: Unknown's page.
  const link = h("a", {
    href: `#/people/${job.unknown_person_id}`, text: "Name them",
    onclick: (e) => {
      e.currentTarget.closest(".toast")?.remove();
      const viewer = document.getElementById("viewer");
      if (viewer.open) viewer.close();
    },
  });
  toast([`${what}. `, link], { timeout: 20000 });
}

// ------------------------------------------------------------------ faces to name

// The viewer walks a grid-like object: this one is the photos of the faces listed.
class FacePhotos {
  items = [];
  done = true;
  tileFor() { return null; }
  loadMore() { return Promise.resolve(); }
  update(item) {
    const i = this.items.findIndex((x) => x.id === item.id);
    if (i >= 0) this.items[i] = { ...this.items[i], ...item };
  }
  remove(ids) { this.items = this.items.filter((x) => !ids.includes(x.id)); }
}

/**
 * "Faces to name": each face Unknown holds, cut out of its photo. Click one to say who it
 * is; × untags it (not a face, or nobody worth naming).
 * @param {{onChange?: () => void}} opts  called after a face is named or untagged
 */
export function facesToName({ onChange } = {}) {
  const list = h("div.face-cards");
  const count = h("span.meta");
  const more = button("Show more", { cls: "btn small", hidden: true, onclick: () => load() });
  const section = h("section.faces-to-name", { hidden: true },
    h("div.faces-head", {}, h("h2", { text: "Faces to name" }), count,
      h("p.muted", { text: "Click a face to say who it is. × if it isn't a face, or nobody you want to name." })),
    list, more);
  const photos = new FacePhotos();
  let offset = 0;
  let total = 0;

  const setTotal = (n) => {
    total = n;
    count.textContent = plural(total, "face");
    section.hidden = total === 0;
  };

  const done = (card) => {
    card.remove();
    offset = Math.max(0, offset - 1);
    setTotal(total - 1);
    invalidatePeople();
    onChange?.();
    if (!list.children.length && total) load();
  };

  const card = (f) => {
    const name = async () => {
      const person = await pickPerson({ title: "Who is this?" });
      if (!person) return;
      try {
        await api.patch(`/api/faces/${f.id}`, { person_id: person.id });
        done(el);
        toast(["Tagged ", h("a", { href: `#/people/${person.id}`, text: person.name })]);
      } catch (err) { toastError(err); }
    };
    const dismiss = async () => {
      try {
        await api.del(`/api/faces/${f.id}`);
        done(el);
      } catch (err) { toastError(err); }
    };
    const open = () => {
      const index = photos.items.findIndex((x) => x.id === f.media.id);
      if (index >= 0) dispatchEvent(new CustomEvent("phobos:view", { detail: { grid: photos, index } }));
    };
    const el = h("div.face-card", {},
      h("button.face-pick", { type: "button", onclick: name, title: "Who is this?", "aria-label": `Who is this? (in ${f.media.original_name})` },
        h("img", { src: f.thumb_url, alt: "", loading: "lazy" })),
      h("button.face-open", { type: "button", onclick: open, title: "Open the photo", "aria-label": `Open ${f.media.original_name}` }, icon("image")),
      h("button.face-dismiss", { type: "button", onclick: dismiss, title: "Not a face, or nobody to name", "aria-label": "Untag this face" }, icon("close")));
    return el;
  };

  const load = async () => {
    more.disabled = true;
    try {
      const page = await api.get(`/api/faces/unknown?offset=${offset}&limit=${PAGE}`);
      offset += page.items.length;
      for (const f of page.items) {
        if (!photos.items.some((x) => x.id === f.media.id)) photos.items.push(f.media);
      }
      list.append(...page.items.map(card));
      setTotal(page.total);
      more.hidden = offset >= page.total;
    } catch (err) {
      toastError(err);
    } finally {
      more.disabled = false;
    }
  };
  load();
  return section;
}
