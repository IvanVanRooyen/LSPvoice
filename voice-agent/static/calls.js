// Calls page: each day's calls under a heading that shows or hides them. Days you hide stay hidden
// (this browser); on a first visit every day but the newest on the page starts hidden.
(() => {
  const KEY = 'calls-hidden-days';
  let hidden;
  try { hidden = JSON.parse(localStorage.getItem(KEY)); } catch (err) { hidden = null; }
  const heads = [...document.querySelectorAll('tr.day-head')];
  if (!Array.isArray(hidden)) hidden = heads.slice(1).map(h => h.dataset.day);
  const set = new Set(hidden);

  function apply(head) {
    const day = head.dataset.day, closed = set.has(day);
    document.querySelectorAll(`tr.call-row[data-day="${day}"]`).forEach(row => { row.hidden = closed; });
    head.classList.toggle('closed', closed);
    head.querySelector('.day-toggle').setAttribute('aria-expanded', String(!closed));
  }
  heads.forEach(head => {
    apply(head);
    head.querySelector('.day-toggle').addEventListener('click', () => {
      const day = head.dataset.day;
      if (set.has(day)) set.delete(day); else set.add(day);
      try { localStorage.setItem(KEY, JSON.stringify([...set])); } catch (err) { /* private mode */ }
      apply(head);
    });
  });
})();
