// Behaviour that used to live in inline handlers. The CSP forbids inline
// scripts, so everything is wired up here by delegation (works for htmx swaps).

// Opening an article marks it read.
document.addEventListener("click", (ev) => {
  const a = ev.target.closest("a[data-read]");
  if (!a) return;
  fetch("/read/" + encodeURIComponent(a.dataset.read), { method: "POST", keepalive: true });
});

// Drop thumbnails whose image fails to load (error events don't bubble, so capture).
document.addEventListener("error", (ev) => {
  const img = ev.target;
  if (img instanceof HTMLImageElement && img.closest("a.thumb")) img.closest("a.thumb").remove();
}, true);
