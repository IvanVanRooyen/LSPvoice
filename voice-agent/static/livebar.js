// The live call panel on the right of every page (base.html): polls /live/feed, every second while
// open and every 3 seconds while closed, so the tab turns red as soon as a call starts.
(() => {
  const bar = document.getElementById('livebar');
  if (!bar) return;
  const tab = bar.querySelector('.lb-tab'), label = bar.querySelector('.lb-label');
  const state = bar.querySelector('.lb-state'), feed = bar.querySelector('.lb-feed');
  let sig = '', timer = null, open = false;

  function setOpen(value) {
    open = value;
    bar.classList.toggle('open', open);
    tab.setAttribute('aria-expanded', String(open));
    try { localStorage.setItem('livebar', open ? 'open' : 'closed'); } catch (err) { /* private mode */ }
    if (open) poll();
  }

  async function poll() {
    clearTimeout(timer);
    try {
      const r = await fetch('/live/feed?since=' + encodeURIComponent(sig), { headers: { Accept: 'application/json' } });
      if (!r.ok || r.redirected) throw new Error('not signed in');
      const j = await r.json();
      bar.classList.remove('offline');
      if (!j.same) {
        sig = j.sig;
        bar.classList.toggle('active', j.active);
        label.textContent = j.active ? 'Call in progress' : 'Live call';
        state.textContent = j.active ? 'Call in progress' : 'No call in progress';
        const atEnd = feed.scrollTop + feed.clientHeight >= feed.scrollHeight - 60;
        feed.innerHTML = j.html;
        if (j.active && atEnd) feed.scrollTop = feed.scrollHeight;
      }
    } catch (err) {
      bar.classList.add('offline');
      state.textContent = 'Dashboard not reachable';
    }
    timer = setTimeout(poll, open ? 1000 : 3000);
  }

  tab.addEventListener('click', () => setOpen(!open));
  bar.querySelector('.lb-close').addEventListener('click', () => setOpen(false));
  document.querySelectorAll('[data-open-live]').forEach(a => a.addEventListener('click', ev => { ev.preventDefault(); setOpen(true); }));
  let saved = null;
  try { saved = localStorage.getItem('livebar'); } catch (err) { /* private mode */ }
  if (saved === 'open') setOpen(true); else poll();
})();
