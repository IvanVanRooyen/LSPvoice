// The live call panel on the right of every page (base.html): polls /live/feed, every second while
// open and every 3 seconds while closed, so the tab turns red as soon as a call starts. With several
// calls in progress the panel lists them; clicking one follows it.
(() => {
  const bar = document.getElementById('livebar');
  if (!bar) return;
  const tab = bar.querySelector('.lb-tab'), label = bar.querySelector('.lb-label'), count = bar.querySelector('.lb-count');
  const waitingBadge = bar.querySelector('.lb-waiting');
  const state = bar.querySelector('.lb-state'), feed = bar.querySelector('.lb-feed');
  let sig = '', timer = null, open = false, chosen = '';

  function setOpen(value) {
    open = value;
    bar.classList.toggle('open', open);
    tab.setAttribute('aria-expanded', String(open));
    try { localStorage.setItem('livebar', open ? 'open' : 'closed'); } catch (err) { /* private mode */ }
    if (open) poll();
  }

  function describe(n) {
    return n === 0 ? 'No call in progress' : n === 1 ? 'Call in progress' : n + ' calls in progress';
  }

  async function poll() {
    clearTimeout(timer);
    try {
      const url = '/live/feed?since=' + encodeURIComponent(sig) + '&call=' + encodeURIComponent(chosen);
      const r = await fetch(url, { headers: { Accept: 'application/json' } });
      if (!r.ok || r.redirected) throw new Error('not signed in');
      const j = await r.json();
      bar.classList.remove('offline');
      if (!j.same) {
        sig = j.sig;
        chosen = j.call || '';
        bar.classList.toggle('active', j.active > 0);
        label.textContent = j.active ? describe(j.active) : 'Live call';
        count.textContent = j.active;
        count.hidden = j.active < 2;
        waitingBadge.textContent = (j.waiting || 0) + ' waiting';
        waitingBadge.hidden = !j.waiting;
        state.textContent = describe(j.active);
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
  feed.addEventListener('click', ev => {
    const button = ev.target.closest('[data-call]');
    if (!button) return;
    chosen = button.dataset.call; sig = ''; feed.scrollTop = 0; poll();
  });
  document.querySelectorAll('[data-open-live]').forEach(a => a.addEventListener('click', ev => { ev.preventDefault(); setOpen(true); }));
  let saved = null;
  try { saved = localStorage.getItem('livebar'); } catch (err) { /* private mode */ }
  if (saved === 'open') setOpen(true); else poll();
})();
