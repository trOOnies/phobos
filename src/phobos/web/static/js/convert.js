// File formats: the format filter on grid pages, and converting selected photos and videos
// to another format (a background job; the originals go to the Trash).

import { api } from "./api.js";
import { followJob, toastLink } from "./jobtoast.js";
import { h, icon, plural, toast } from "./ui.js";

let targets = { image: [], video: [] };

/** What this computer can convert to, from /api/info's "conversions". */
export function setConversions(info) {
  targets = { image: info.conversions?.image ?? [], video: info.conversions?.video ?? [] };
}

/** Whether any of these items could be converted to some format. */
export const canConvert = (items) => items.some((i) => targets[i.kind]?.length);

// ------------------------------------------------------------------ filter

/**
 * "Any format" / JPEG (120) / HEIC (40)... The choice lives in the URL (?format=).
 * @param {string|undefined} current  the format shown now
 * @param {(format: string) => void} onChange
 */
export function formatFilter(current, onChange) {
  const select = h("select", { "aria-label": "File format" }, h("option", { value: "", text: "Any format" }));
  const wrap = h("label.place-filter.format-filter", { hidden: true, title: "Show only one file format" }, icon("file"), select);
  api.get("/api/formats").then((list) => {
    if (list.length < 2 && !current) return; // nothing to choose between
    const group = (label, kind) => {
      const items = list.filter((f) => (f.kind ?? "image") === kind);
      return items.length ? h("optgroup", { label }, items.map((f) => h("option", { value: f.name, text: `${f.name} (${f.count.toLocaleString()})` }))) : null;
    };
    select.append(...[group("Photos", "image"), group("Videos", "video")].filter(Boolean));
    if (current && !list.some((f) => f.name.toLowerCase() === current.toLowerCase())) {
      select.append(h("option", { value: current, text: `${current.toUpperCase()} (0)` }));
    }
    const match = [...select.options].find((o) => o.value.toLowerCase() === (current ?? "").toLowerCase());
    select.value = match?.value ?? "";
    wrap.hidden = false;
  }).catch(() => { /* the filter is optional */ });
  select.addEventListener("change", () => onChange(select.value));
  return wrap;
}

// ------------------------------------------------------------------ converting

const KIND = {
  image: { one: "photo", many: "photos", hint: "" },
  video: { one: "video", many: "videos", hint: "Videos can take a while: they're re-encoded unless they only need a new container." },
};

/** "3 HEIC, 2 PNG" */
function breakdown(items) {
  const counts = new Map();
  for (const i of items) counts.set(i.format, (counts.get(i.format) ?? 0) + 1);
  return [...counts].sort((a, b) => b[1] - a[1]).map(([f, n]) => `${n.toLocaleString()} ${f}`).join(", ");
}

/** The best default: the first format most of them aren't in already. */
function defaultTarget(kind, items) {
  const options = targets[kind];
  const preferred = kind === "image" ? ["JPEG", "WebP"] : ["MP4"];
  const common = new Set(items.map((i) => i.format));
  return preferred.find((f) => options.includes(f) && !(common.size === 1 && common.has(f)))
    ?? options.find((f) => !common.has(f)) ?? options[0];
}

/**
 * Ask which format the selected photos and videos should become, then start converting.
 * @param {object[]} items  the selected items (with kind and format)
 * @returns {Promise<boolean>} whether anything was started
 */
export async function convertItems(items) {
  const d = document.getElementById("convert-dialog");
  const rows = d.querySelector("#convert-rows");
  const kinds = ["image", "video"].filter((k) => targets[k].length && items.some((i) => i.kind === k));
  const left = items.filter((i) => !targets[i.kind]?.length);
  d.querySelector("#convert-title").textContent = `Convert ${plural(items.length - left.length, "item")}`;
  const selects = {};
  rows.replaceChildren(...kinds.map((kind) => {
    const these = items.filter((i) => i.kind === kind);
    const k = KIND[kind];
    const select = h("select", { name: kind },
      h("option", { value: "", text: "Leave as they are" }),
      targets[kind].map((f) => h("option", { value: f, text: f })));
    select.value = defaultTarget(kind, these);
    selects[kind] = select;
    return h("label.convert-row", {},
      h("span", {}, h("strong", { text: plural(these.length, k.one) }), ` · ${breakdown(these)}`),
      h("span.convert-to", {}, h("span", { text: "to" }), select),
      k.hint ? h("small", { text: k.hint }) : null);
  }));
  if (left.length) rows.append(h("p.muted", { text: `${plural(left.length, "video")} can't be converted here: that needs ffmpeg. The Import page says how to install it.` }));

  const result = new Promise((resolve) => d.addEventListener("close", () => {
    const v = d.returnValue;
    d.returnValue = "";
    resolve(v);
  }, { once: true }));
  d.showModal();
  if ((await result) !== "ok") return false;

  let started = false;
  for (const kind of kinds) {
    const to = selects[kind].value;
    if (!to) continue;
    const ids = items.filter((i) => i.kind === kind && i.format !== to).map((i) => i.id);
    if (!ids.length) {
      toast(`The ${KIND[kind].many} are already ${to}.`);
      continue;
    }
    const job = await api.post("/api/jobs/convert", { ids, to });
    follow(job);
    started = true;
  }
  return started;
}

/** Keep following conversions that were running when the page was (re)loaded. */
export async function resumeConversions() {
  try {
    for (const job of await api.get("/api/jobs")) {
      if (job.kind === "convert" && !job.finished_at) follow(job);
    }
  } catch { /* nothing to resume */ }
}

function follow(job) {
  followJob(job, {
    label: "Converting",
    progress: (j) => `Converting ${j.path}${j.total > 1 ? ` · ${j.processed.toLocaleString()} of ${j.total.toLocaleString()}` : ""}`,
    done: (j) => {
      dispatchEvent(new CustomEvent("phobos:converted", { detail: j }));
      const problems = j.errors.length ? ` First problem: ${j.errors[0].file}: ${j.errors[0].error}` : "";
      if (j.status === "failed") {
        toast(`Converting stopped: ${j.message}`, { error: true });
        return;
      }
      const what = j.status === "cancelled" ? `Stopped converting. ${j.message}` : j.message;
      const msg = j.converted ? [`${what}. `, toastLink("#/trash", "Open the Trash")] : `${what}.`;
      toast(msg, { error: !j.converted && j.failed > 0, timeout: 20000 });
      if (problems) toast(problems.trim(), { error: true });
    },
  });
}
