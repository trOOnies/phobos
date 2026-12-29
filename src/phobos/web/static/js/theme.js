// Light or dark: the top bar's sun and moon button.
//
// The theme lives in <meta name="color-scheme">: "light dark" follows the system, and "light" or
// "dark" is what the button picked. app.css turns it into colors and shows the right icon, and
// index.html puts the saved pick back before anything is drawn.

const KEY = "phobos-theme";
const meta = document.querySelector('meta[name="color-scheme"]');

const apply = (pick) => { meta.content = pick === "light" || pick === "dark" ? pick : "light dark"; };

/** Switch to the other theme from the one on screen. Going back to the system's own forgets
 * the pick, so Phobos follows the system again; a pick the system later matches is kept. */
export function toggleTheme() {
  const system = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  const shown = meta.content === "light dark" ? system : meta.content;
  const next = shown === "dark" ? "light" : "dark";
  const pick = next === system ? null : next;
  apply(pick);
  try {
    if (pick) localStorage.setItem(KEY, pick);
    else localStorage.removeItem(KEY);
  } catch { /* storage unavailable: the theme lasts as long as the page */ }
}

/** Another tab switched the theme (a `storage` event; its key is null when all was cleared). */
export function themeFromOtherTab(e) {
  if (e.key === KEY || e.key === null) apply(e.newValue);
}
