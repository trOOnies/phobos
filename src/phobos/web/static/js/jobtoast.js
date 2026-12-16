// Background jobs (finding faces, converting) show their progress in a toast that stays
// until they finish, with a Cancel button; then they say what they did.

import { api } from "./api.js";
import { h, progressBar, toast, toastError } from "./ui.js";

const POLL_MS = 1000;
const following = new Set();

/**
 * Follow a job until it finishes.
 * @param {object} job  as the server returned it
 * @param {{label: string, progress: (job) => string, done: (job) => void}} opts
 *   label: what it's doing ("Finding faces"); progress: the text while it runs;
 *   done: called once with the finished job
 */
export function followJob(job, { label, progress, done }) {
  if (following.has(job.id)) return;
  following.add(job.id);
  const bar = progressBar(label, null);
  const text = h("span");
  const show = (j) => {
    text.textContent = progress(j);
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
    done(j);
  };
  setTimeout(poll, POLL_MS);
}

/** A link in a toast that also closes the toast (and the viewer, if it's open). */
export function toastLink(href, text) {
  return h("a", {
    href, text,
    onclick: (e) => {
      e.currentTarget.closest(".toast")?.remove();
      const viewer = document.getElementById("viewer");
      if (viewer.open) viewer.close();
    },
  });
}
