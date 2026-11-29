// Follows a background job: polls its status and log until it finishes. The job id is the
// script tag's data-job attribute (templates/pages/job.html).
const job = document.currentScript.dataset.job;
async function poll(){
  const r = await fetch('/jobs/' + job + '/status'); const j = await r.json();
  document.getElementById('log').textContent = j.lines.join('\n');
  document.getElementById('state').textContent = j.done ? ('Finished' + (j.code ? ' (some checks failed or the budget stopped it)' : '')) : 'Running…';
  if (j.done) { document.getElementById('links').innerHTML = j.link ? '<a class="btn" href="' + j.link + '">Open results</a>' : ''; }
  else setTimeout(poll, 1500);
}
poll();
