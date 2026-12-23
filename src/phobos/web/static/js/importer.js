// Import page: browser uploads (drag & drop, file/folder pickers) and server-side
// folder imports (paths like C:\Users\me\Pictures or /mnt/c/... ). Zip files are
// opened by the server in both cases: an uploaded zip becomes its own background job.

import { api, qs } from "./api.js";
import { displayPath, showDuplicates } from "./duplicates.js";
import { pickFolder } from "./folderpicker.js";
import { button, formatBytes, formatDateTime, h, icon, plural, progressBar, toast, toastError } from "./ui.js";

const MEDIA_EXT = new Set([
  "jpg", "jpeg", "png", "webp", "gif", "bmp", "tif", "tiff", "heic", "heif", "avif",
  "mp4", "m4v", "mov", "webm", "mkv", "avi", "3gp", "mts", "m2ts", "wmv",
]);
const CONCURRENCY = 3;

const extOf = (file) => file.name.split(".").pop().toLowerCase();
const isMedia = (file) => MEDIA_EXT.has(extOf(file));
const isZip = (file) => extOf(file) === "zip";

// Dropped folders: File -> "Trip/IMG_1.jpg". Browsers never reveal the full path on disk.
const sourcePaths = new WeakMap();
const sourceOf = (file) => sourcePaths.get(file) ?? file.name;

/** History label for a batch: the dropped folder names, or how many loose files. */
function describeBatch(files) {
  const folders = new Set();
  let loose = 0;
  for (const f of files) {
    const path = sourcePaths.get(f);
    if (path?.includes("/")) folders.add(path.split("/")[0]);
    else loose++;
  }
  const parts = [];
  if (folders.size) parts.push(`${folders.size === 1 ? "Folder" : "Folders"} ${[...folders].map((n) => `“${n}”`).join(", ")}`);
  if (loose) parts.push(`${plural(loose, "file")}`);
  return `${parts.join(" + ")} (from the browser)`;
}

// ------------------------------------------------------------------ album to import into

// What's picked on the Import page: {id, name}, {name} for an album that doesn't exist until an
// import starts, or null. Every way of importing uses it; leaving the page forgets it.
let target = null;
export const importAlbum = () => target;
const albumChanged = () => dispatchEvent(new CustomEvent("phobos:import-album"));

/** Create a picked album that doesn't exist yet. Imports started meanwhile share it. */
function ensureAlbum(album) {
  if (album.id) return Promise.resolve(album);
  album.creating ??= api.post("/api/albums", { name: album.name })
    .then((a) => { album.id = a.id; albumChanged(); return album; })
    .finally(() => { album.creating = null; });
  return album.creating;
}

// ------------------------------------------------------------------ results (survive navigation)

const JOB_LABEL = { import: "Import", upload: "Unzip", rescan: "Rescan" };
const isImportJob = (j) => j.kind in JOB_LABEL; // finding faces and converting show their own progress
const following = new Set();

/** Say how an import job ended, whatever tab is open by then. */
function followImport(job) {
  if (following.has(job.id)) return;
  following.add(job.id);
  let misses = 0;
  const check = async () => {
    let j;
    try {
      j = await api.get(`/api/jobs/${job.id}`);
      misses = 0;
    } catch (err) {
      // Forgotten by a restarted server, or the server is gone (Exit).
      if (err.status === 404 || ++misses >= 5) following.delete(job.id);
      else setTimeout(check, 1000);
      return;
    }
    if (!j.finished_at) {
      setTimeout(check, 1000);
      return;
    }
    following.delete(job.id);
    showJobResult(j);
    dispatchEvent(new CustomEvent("phobos:imports-changed"));
    if (j.imported) dispatchEvent(new CustomEvent("phobos:library-changed"));
  };
  setTimeout(check, 300); // small imports are done almost at once
}

/** Follow the imports still running after the page is reloaded. */
export async function resumeImports() {
  try {
    for (const job of await api.get("/api/jobs")) if (isImportJob(job) && !job.finished_at) followImport(job);
  } catch { /* nothing to resume */ }
}

function showJobResult(j) {
  const title = `${JOB_LABEL[j.kind]} ${j.status === "done" ? "finished" : j.status}`;
  const text = `${title}${j.album_id ? ` (album “${j.album_name}”)` : ""}: ${plural(j.imported, "new item")}, `
    + `${plural(j.duplicates, "duplicate")}, ${j.failed} failed`
    + `${j.failed ? " (see Import history for the problems)" : ""}${j.message ? `. ${j.message}` : ""}`;
  const trouble = j.status === "failed" || j.failed > 0 || !!j.message;
  toast(text, {
    sticky: true, error: trouble, success: !trouble && j.status === "done",
    ...(j.duplicates ? { action: "Show duplicates", onAction: () => showDuplicates({ ...j, id: j.import_id }) } : {}),
  });
}

// ------------------------------------------------------------------ uploader (survives navigation)

class Uploader {
  queue = [];
  active = 0;
  stats = null;
  session = null; // Promise of the import-history entry this batch reports into
  entry = null; // that entry once known ({id, path, ...})
  listeners = new Set();

  /** @param album  where the files go too: {id, name}, {name} for a new one, or null */
  async add(files, album = null) {
    const wanted = [...files].filter((f) => isMedia(f) || isZip(f));
    const ignored = files.length - wanted.length;
    if (ignored) toast(`Ignoring ${plural(ignored, "file")} that aren't photos, videos or zip files`);
    if (!wanted.length) return;
    if (album) {
      try { await ensureAlbum(album); } catch (err) {
        toast(`Nothing was imported: couldn't create the album “${album.name}” (${err.message})`, { error: true, sticky: true });
        return;
      }
    }
    if (!this.stats || (!this.active && !this.queue.length)) {
      this.stats = { total: 0, done: 0, imported: 0, duplicate: 0, skipped: 0, error: 0, unpacking: 0,
        bytes: 0, sent: 0, errors: [], albums: new Map() };
      this.entry = null;
      this.session = null;
    }
    // Loose photos share one history entry; each zip gets its own (the server unpacks it as a job).
    const media = wanted.filter(isMedia);
    if (media.length && !this.session) {
      // Uploads still work if the history entry can't be created.
      this.session = api.post("/api/uploads", { label: describeBatch(media) })
        .then((entry) => { this.entry = entry; return entry; }, () => null);
    }
    this.stats.albums.set(album?.id ?? null, album?.name);
    this.stats.total += wanted.length;
    this.stats.bytes += wanted.reduce((s, f) => s + f.size, 0);
    this.queue.push(...wanted.map((file) => ({ file, album_id: album?.id })));
    this.#pump();
    this.#emit();
  }

  #pump() {
    while (this.active < CONCURRENCY && this.queue.length) {
      const { file, album_id } = this.queue.shift();
      this.active++;
      let last = 0;
      const onProgress = (p) => {
        this.stats.sent += (p - last) * file.size;
        last = p;
        this.#emit();
      };
      const sent = isZip(file)
        ? api.upload(file, onProgress, { album_id })
        : this.session.then((entry) => api.upload(file, onProgress, { import_id: entry?.id, source: sourceOf(file), album_id }));
      sent
        .then((r) => {
          this.stats[r.status] = (this.stats[r.status] ?? 0) + 1;
          if (r.status === "error") this.stats.errors.push(`${r.name}: ${r.message}`);
          if (r.status === "unpacking") {
            followImport(r.job);
            dispatchEvent(new CustomEvent("phobos:jobs-changed"));
          }
        })
        .catch((err) => {
          this.stats.error++;
          this.stats.errors.push(`${file.name}: ${err.message}`);
        })
        .finally(() => {
          this.stats.sent += (1 - last) * file.size;
          this.stats.done++;
          this.active--;
          this.#pump();
          this.#emit();
          if (!this.active && !this.queue.length) this.#finished();
        });
    }
  }

  async #finished() {
    const s = this.stats;
    const entry = await this.session;
    if (entry) {
      try { this.entry = await api.post(`/api/uploads/${entry.id}/finish`); } catch { /* history only */ }
      this.#emit();
    }
    dispatchEvent(new CustomEvent("phobos:imports-changed"));
    const parts = [];
    if (s.unpacking < s.total) parts.push(`${plural(s.imported, "new item")}`);
    if (s.duplicate) parts.push(`${s.duplicate} already in library`);
    if (s.error) parts.push(`${s.error} failed (listed on the Import page)`);
    if (s.unpacking) parts.push(`${plural(s.unpacking, "zip file")} unpacking in the background (progress on the Import page)`);
    // Everything went to one album: say so, and open that instead of the library.
    const [albumId, albumName] = s.albums.size === 1 ? [...s.albums][0] : [null];
    const into = albumId && s.imported + s.duplicate + s.unpacking ? ` (album “${albumName}”)` : "";
    let action = {};
    if (s.imported) action = { action: "View", onAction: () => { location.hash = albumId ? `#/albums/${albumId}` : "#/library"; } };
    else if (s.duplicate && this.entry) {
      const entry = this.entry;
      action = { action: "Show duplicates", onAction: () => showDuplicates(entry) };
    }
    toast(`Upload finished${into}: ${parts.join(", ")}`, {
      // Only zips: the result comes when they're unpacked.
      ...action, sticky: s.unpacking < s.total, error: s.error > 0, success: !s.error,
    });
    dispatchEvent(new CustomEvent("phobos:library-changed"));
  }

  #emit() {
    for (const fn of this.listeners) fn(this.stats);
  }
}

export const uploader = new Uploader();

/** Collect files from a drop, descending into dropped folders. */
export async function filesFromDrop(dataTransfer) {
  const entries = [...dataTransfer.items].map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) return [...dataTransfer.files];
  const out = [];
  const walk = async (entry) => {
    if (entry.isFile) {
      const file = await new Promise((res, rej) => entry.file(res, rej));
      sourcePaths.set(file, entry.fullPath.replace(/^\//, ""));
      out.push(file);
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      // readEntries returns results in batches until it yields an empty array.
      for (;;) {
        const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        for (const child of batch) await walk(child);
      }
    }
  };
  for (const e of entries) await walk(e);
  return out;
}

// ------------------------------------------------------------------ page

export function renderImport(container, { onDispose, pickAlbum }) {
  const page = h("div.page");
  container.replaceChildren(page);
  page.append(h("div.page-head", {}, h("h1", { text: "Import" })));

  const infoCard = h("section.card", {}, h("h2", { text: "Library" }), h("p", { text: "Loading…" }));
  const historyList = h("ul.history", {}, h("li.history-empty", { text: "Loading…" }));
  const historyCard = h("section.card.history-card", {},
    h("h2", { text: "Import history" }),
    h("p", { text: "Every folder import, browser upload and rescan, with the folder it came from. Kept across restarts." }),
    historyList);
  const grid = h("div.import-grid", {}, uploadCard(), folderCard(), infoCard, historyCard);
  page.append(albumCard(pickAlbum, onDispose), grid);

  const jobsBox = grid.querySelector("#jobs");
  let timer = null;
  let disposed = false;
  let jobs = [];
  const loadHistory = async () => {
    try {
      renderHistory(historyList, await api.get(`/api/imports${qs({ limit: 100 })}`), jobs);
    } catch (err) {
      toastError(err);
    }
  };
  const poll = async () => {
    try {
      jobs = (await api.get("/api/jobs")).filter(isImportJob);
      const active = jobs.filter((j) => !j.finished_at);
      renderJobs(jobsBox, active);
      active.forEach(followImport); // also those started elsewhere (another window)
      clearTimeout(timer); // another poll may have finished meanwhile: keep a single timer
      if (!disposed) timer = setTimeout(poll, active.length ? 1000 : 5000);
    } catch (err) {
      toastError(err);
    }
  };
  const onJobsChanged = () => { clearTimeout(timer); return poll(); };
  // The jobs first: the history shows their problems.
  const onImportsChanged = () => { loadInfo(infoCard); onJobsChanged().then(loadHistory); };
  addEventListener("phobos:imports-changed", onImportsChanged);
  addEventListener("phobos:jobs-changed", onJobsChanged);
  page.addEventListener("job-started", onJobsChanged);
  poll().then(loadHistory);
  loadInfo(infoCard);
  onDispose(() => {
    disposed = true;
    clearTimeout(timer);
    removeEventListener("phobos:imports-changed", onImportsChanged);
    removeEventListener("phobos:jobs-changed", onJobsChanged);
  });
}

const KIND_LABEL = { import: "Folder import", upload: "Browser upload", rescan: "Library rescan" };

function countsText(r) {
  return `${plural(r.imported, "new item")} · ${plural(r.duplicates, "duplicate")}`
    + `${r.skipped ? ` · ${r.skipped} skipped` : ""}${r.failed ? ` · ${r.failed} failed` : ""}`;
}

function renderHistory(list, rows, jobs) {
  const finished = rows.filter((r) => r.finished_at); // running ones show live above
  if (!finished.length) {
    list.replaceChildren(h("li.history-empty", { text: "Nothing imported yet." }));
    return;
  }
  list.replaceChildren(...finished.map((r) => {
    const job = jobs.find((j) => j.import_id === r.id); // errors are only kept in memory
    const where = r.kind === "upload" ? r.path : displayPath(r.path) + (r.recursive ? "" : " (top folder only)");
    return h("li", {},
      h("div.history-head", {},
        h("strong", { text: KIND_LABEL[r.kind] ?? r.kind }),
        r.status === "done" ? null : h("span", { class: `history-status ${r.status}`, text: r.status }),
        h("time", { datetime: r.started_at, text: formatDateTime(r.started_at) })),
      h("div.path", { text: where, title: r.path }),
      h("div.history-foot", {},
        h("span.stats", { text: countsText(r) }),
        r.duplicates ? button("Show duplicates", { cls: "btn small", onclick: () => showDuplicates(r) }) : null),
      job?.errors.length ? h("details", {}, h("summary", { text: `Problems (${job.errors.length})` }),
        h("ul", {}, job.errors.map((e) => h("li", { text: `${e.file}: ${e.error}` })))) : null);
  }));
}

/** Which album the next imports go into; applies to every way of importing on this page. */
function albumCard(pickAlbum, onDispose) {
  const status = h("p", { role: "status" });
  const choose = button("Choose album", { icon: "album", onclick: async () => {
    try {
      const album = await pickAlbum({ create: false, title: "Import into an album" });
      if (album && choose.isConnected) { target = { id: album.id, name: album.name }; render(); }
    } catch (err) {
      toastError(err);
    }
  } });
  const clear = button("Don't use an album", { onclick: () => {
    target = null;
    render();
    choose.focus(); // this button just disappeared
  } });
  const render = () => {
    choose.querySelector("span").textContent = target ? "Change album" : "Choose album";
    clear.hidden = !target;
    status.replaceChildren(...(!target
      ? ["Optional: pick an album, or name a new one, before importing. Everything you import from this page goes into it."]
      : target.id
        ? ["Everything you import from this page goes into ", h("strong", { text: target.name }), ", also what was already in your library."]
        : ["The new album ", h("strong", { text: target.name }), " is created when the import starts, and everything you import from this page goes into it."]));
  };
  render();
  addEventListener("phobos:import-album", render);
  onDispose(() => { removeEventListener("phobos:import-album", render); target = null; });
  return h("section.card.import-album", {},
    h("div", {}, h("h2", { text: "Album" }), status), h("div.row", {}, choose, clear));
}

function uploadCard() {
  const fileInput = h("input", { type: "file", multiple: true, accept: "image/*,video/*,.heic,.heif,.zip", hidden: true });
  fileInput.addEventListener("change", () => { uploader.add([...fileInput.files], target); fileInput.value = ""; });
  const zone = h("div.dropzone", {},
    icon("import"),
    h("strong", { text: "Drag photos, videos, whole folders or .zip files here" }),
    h("span", { text: "or" }),
    h("div.row", {},
      button("Choose files", { cls: "btn primary", onclick: () => fileInput.click() }),
      button("Choose folder", { icon: "folder", onclick: (e) => chooseAndImport(e.currentTarget) })),
    fileInput);
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("over"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("over"));
  zone.addEventListener("drop", () => zone.classList.remove("over")); // the window handler imports

  const summary = h("div.upload-summary");
  const progress = progressBar("Uploading");
  progress.el.hidden = true;
  const errors = h("details", { hidden: true }, h("summary", { text: "Errors" }), h("ul"));
  const dupBtn = button("Show duplicates", { cls: "btn small", hidden: true,
    onclick: () => uploader.entry && showDuplicates({ ...uploader.entry, duplicates: uploader.stats.duplicate }) });
  const render = (s) => {
    if (!s) return;
    dupBtn.hidden = !(s.duplicate && uploader.entry);
    const running = s.done < s.total;
    progress.el.hidden = !running;
    // Everything sent, but Phobos is still saving the last files: working, not stuck at 100%.
    progress.set(s.sent < s.bytes ? s.sent / s.bytes : null);
    summary.textContent = `${running ? "" : "Last upload: "}${s.done}/${s.total} files (${formatBytes(s.sent)} of ${formatBytes(s.bytes)}) · `
      + `${s.imported} new · ${s.duplicate} duplicates${s.skipped ? ` · ${s.skipped} skipped` : ""}${s.error ? ` · ${s.error} failed` : ""}`
      + `${s.unpacking ? ` · ${plural(s.unpacking, "zip")} ${running ? "unpacking" : "sent to unpack"}` : ""}`;
    errors.hidden = !s.errors.length;
    errors.querySelector("ul").replaceChildren(...s.errors.slice(-100).map((e) => h("li", { text: e })));
  };
  uploader.listeners.add(render);
  render(uploader.stats);

  return h("section.card", {},
    h("h2", { text: "Upload from this browser" }),
    h("p", { text: "Files are copied into the library; your originals are not touched. Duplicates are detected and skipped. "
      + "Photos and videos inside .zip files are unpacked for you." }),
    zone, progress.el, h("div.upload-foot", {}, summary, dupBtn), errors);
}

async function startImport(origin, path, recursive) {
  const album = target;
  try {
    await album?.creating; // a new album an upload is creating right now
    const into = !album ? {} : album.id ? { album_id: album.id } : { new_album: album.name };
    const job = await api.post("/api/imports", { path, recursive, ...into });
    if (album && !album.id) { album.id = job.album_id; albumChanged(); }
    toast(`Import started${job.album_id ? ` into “${job.album_name}”` : ""}: ${job.path}`);
    origin.dispatchEvent(new CustomEvent("job-started", { bubbles: true }));
    followImport(job);
  } catch (err) {
    toast(`Nothing was imported: ${err.message}`, { error: true, sticky: true });
  }
}

async function chooseAndImport(origin) {
  const picked = await pickFolder();
  if (picked) await startImport(origin, picked.path, picked.recursive);
}

function folderCard() {
  const input = h("input", { type: "text", name: "path", required: true, spellcheck: false,
    placeholder: "C:\\Users\\you\\Pictures  or  /mnt/c/Users/you/Pictures" });
  const recursive = h("input", { type: "checkbox", checked: true });
  const form = h("form", {},
    h("label.field", {}, h("span", { text: "Folder path (Windows or Linux)" }),
      h("div.row.nowrap", {}, input, button("Browse…", { icon: "folder", onclick: async () => {
        const picked = await pickFolder(input.value.trim());
        if (!picked) return;
        input.value = picked.path;
        recursive.checked = picked.recursive;
        startImport(form, picked.path, picked.recursive);
      } }))),
    h("div.row", {},
      h("label.row", {}, recursive, h("span", { text: "Include subfolders" })),
      h("button.btn.primary", { type: "submit" }, icon("import"), h("span", { text: "Start import" }))));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    startImport(form, input.value, recursive.checked);
  });
  return h("section.card", {},
    h("h2", { text: "Import a folder on this computer" }),
    h("p", { text: "Best for large collections: the server reads the folder directly. Paste a path from Windows Explorer's address bar. "
      + "Zip files in the folder are opened too." }),
    form, h("div", { id: "jobs" }));
}

function renderJobs(box, jobs) {
  box.replaceChildren(...jobs.map((j) => {
    const pct = j.total ? (j.processed / j.total) * 100 : 0;
    const running = !j.finished_at;
    return h("div.job", {},
      h("div.row", {},
        h("strong", { text: `${JOB_LABEL[j.kind] ?? "Import"} · ${j.status}` }),
        running ? button("Cancel", {
          onclick: async () => { try { await api.post(`/api/jobs/${j.id}/cancel`); } catch (err) { toastError(err); } },
        }) : null),
      h("div.path", { text: displayPath(j.path) }),
      j.album_id ? h("div.stats", { text: `Into the album “${j.album_name}”` }) : null,
      running ? h("div.progress", {}, h("div", { style: `width:${pct}%` })) : null,
      h("div.stats", { text: `${j.processed}/${j.total || "?"} processed · ${j.imported} new · ${j.duplicates} duplicates`
        + `${j.skipped ? ` · ${j.skipped} skipped` : ""}${j.failed ? ` · ${j.failed} failed` : ""}${j.missing ? ` · ${j.missing} missing on disk` : ""}` }),
      j.message ? h("div.stats", { text: j.message }) : null,
      j.duplicates && j.import_id ? button("Show duplicates so far", { cls: "btn small",
        onclick: () => showDuplicates({ ...j, id: j.import_id }) }) : null,
      j.errors.length ? h("details", {}, h("summary", { text: `Problems (${j.errors.length})` }),
        h("ul", {}, j.errors.map((e) => h("li", { text: `${e.file}: ${e.error}` })))) : null);
  }));
}

async function loadInfo(card) {
  try {
    const info = await api.get("/api/info");
    const s = info.stats;
    const copy = (text) => button("Copy", {
      onclick: async () => {
        try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Copy failed", { error: true }); }
      },
    });
    card.replaceChildren(
      h("h2", { text: "Library" }),
      ...info.warnings.map((w) => h("div.notice.warn", { text: w })),
      h("dl.kv", {},
        h("dt", { text: "Items" }), h("dd", { text: `${plural(s.photos, "photo")}, ${plural(s.videos, "video")} · ${formatBytes(s.bytes)}` }),
        h("dt", { text: "Albums" }), h("dd", { text: String(s.albums) }),
        h("dt", { text: "In trash" }), h("dd", { text: String(s.trash) }),
        h("dt", { text: "Originals" }), h("dd", {}, h("code.path", { text: info.library_dir })),
        info.library_dir_windows ? h("dt", { text: "From Windows" }) : null,
        info.library_dir_windows ? h("dd", {}, h("code.path", { text: info.library_dir_windows }), " ", copy(info.library_dir_windows)) : null,
        h("dt", { text: "Database" }), h("dd", {}, h("code.path", { text: info.data_dir }))),
      h("p", { style: "margin-top:12px", text: "Added files to the library folder yourself (e.g. from Explorer)? Rescan to index them." }),
      button("Rescan library", {
        icon: "restore",
        onclick: async () => {
          try {
            followImport(await api.post("/api/rescan"));
            toast("Rescan started");
            card.dispatchEvent(new CustomEvent("job-started", { bubbles: true }));
          } catch (err) {
            toastError(err);
          }
        },
      }),
      h("p", { style: "margin-top:12px; font-size:.85rem",
        text: `Phobos ${info.version} · video thumbnails ${info.video_thumbnails ? "on" : "off (install ffmpeg)"}` }),
    );
  } catch (err) {
    toastError(err);
  }
}
