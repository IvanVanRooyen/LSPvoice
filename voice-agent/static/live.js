let sig = '', stick = true;
window.addEventListener('scroll', () => { stick = window.innerHeight + window.scrollY >= document.body.scrollHeight - 80; });
async function poll() {
  try {
    const r = await fetch('/live/feed?since=' + encodeURIComponent(sig));
    const j = await r.json();
    if (!j.same) {
      sig = j.sig;
      document.getElementById('live').innerHTML = j.html;
      document.getElementById('badge').innerHTML = j.active ? '<span class="pill bad">● in progress</span>' : '<span class="pill grey">no call in progress</span>';
      if (j.active && stick) window.scrollTo(0, document.body.scrollHeight);
    }
  } catch (err) { document.getElementById('badge').innerHTML = '<span class="pill warn">dashboard not reachable</span>'; }
  setTimeout(poll, 1000);
}
poll();
