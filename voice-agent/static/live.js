// The full-page Live call view: polls /live/feed every second. With several calls in progress the
// page lists them; clicking one follows it.
let sig = '', stick = true, chosen = '';
window.addEventListener('scroll', () => { stick = window.innerHeight + window.scrollY >= document.body.scrollHeight - 80; });
document.getElementById('live').addEventListener('click', ev => {
  const button = ev.target.closest('[data-call]');
  if (button) { chosen = button.dataset.call; sig = ''; }
});
async function poll() {
  try {
    const r = await fetch('/live/feed?since=' + encodeURIComponent(sig) + '&call=' + encodeURIComponent(chosen));
    const j = await r.json();
    if (!j.same) {
      sig = j.sig;
      chosen = j.call || '';
      document.getElementById('live').innerHTML = j.html;
      document.getElementById('badge').innerHTML = j.active
        ? '<span class="pill bad">● ' + (j.active === 1 ? 'in progress' : j.active + ' calls in progress') + '</span>'
        : '<span class="pill grey">no call in progress</span>';
      if (j.active && stick) window.scrollTo(0, document.body.scrollHeight);
    }
  } catch (err) { document.getElementById('badge').innerHTML = '<span class="pill warn">dashboard not reachable</span>'; }
  setTimeout(poll, 1000);
}
poll();
