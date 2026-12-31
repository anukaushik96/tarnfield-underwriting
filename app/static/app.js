// Small jobs: show where a figure came from, open the correction box, and keep the agents moving.
const $ = (q, el = document) => el.querySelector(q), $$ = (q, el = document) => [...el.querySelectorAll(q)];

$$('time').forEach(t => { t.textContent = new Date(t.dateTime).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }); });

// ---------- tabs ----------
function openTab(id) {
  $$('[role=tab]').forEach(t => {
    const on = t.getAttribute('aria-controls') === id;
    t.setAttribute('aria-selected', on);
    $('#' + t.getAttribute('aria-controls')).hidden = !on;
  });
  sessionStorage.setItem('tab', id);
}
if ($('[role=tab]')) {
  $$('[role=tab]').forEach(t => t.onclick = () => openTab(t.getAttribute('aria-controls')));
  const last = sessionStorage.getItem('tab'), same = sessionStorage.getItem('path') === location.pathname;
  if (same && last && $('#' + last)) openTab(last);
  sessionStorage.setItem('path', location.pathname);
}

// ---------- documents and highlights ----------
const spots = JSON.parse($('#spots')?.textContent || '{}');
function openPage(id) {
  $$('.page').forEach(p => p.hidden = p.id !== 'page-' + id);
  $$('[data-page]').forEach(b => b.setAttribute('aria-pressed', b.dataset.page == id));
  $$('.hit').forEach(h => h.tagName === 'I' ? h.hidden = true : h.classList.remove('hit'));
  if ($('.spot')) $('.spot').textContent = '';
}
function showFact(id) {
  const s = spots[id];
  if (!s) return;
  openPage(s.page);
  const page = $('#page-' + s.page), sheet = $('.sheet', page);
  let mark;
  if (s.box && $('img', page)) {
    let [top, left, bottom, right] = s.box.map(v => v / 10);
    if (s.matched !== 'text') { top -= 1; bottom += 1; right += 1; }   // on a picture the agent's aim is close, not exact
    mark = $('i', sheet);
    mark.hidden = false;
    mark.className = 'hit';
    Object.assign(mark.style, { top: top - .5 + '%', left: left - .7 + '%', width: right - left + 1.4 + '%', height: bottom - top + 1 + '%' });
  } else if (s.place) {
    mark = $(`[data-ref="${CSS.escape(s.place)}"]`, page);
    mark?.classList.add('hit');
  }
  const how = { text: "Found in the file's own text.", image: 'Read from a picture, so the box shows roughly where. Check it by eye.', missing: "Code couldn't find these words on the page. Check it by eye." }[s.matched] || '';
  $('.spot').textContent = `${s.source}. ${s.quote ? '“' + s.quote + '”. ' : ''}${how}`;
  if (innerWidth < 1100) $('.docs').scrollIntoView({ behavior: 'smooth' });
  const img = $('img', page), center = () => {
    const y = scrollY;
    mark?.scrollIntoView({ block: 'center', inline: 'center' });
    if (innerWidth >= 1100) scrollTo(0, y);      // only the document moves, not the whole page
  };
  if (img && !img.complete) img.onload = center; else center();
}
$$('[data-page]').forEach(b => b.onclick = () => openPage(b.dataset.page));
$$('[data-fact]').forEach(b => b.onclick = () => {
  $$('[data-fact][aria-pressed=true]').forEach(x => x.removeAttribute('aria-pressed'));
  b.setAttribute('aria-pressed', true);
  showFact(b.dataset.fact);
});
if ($('[data-page]')) openPage($('[data-page]').dataset.page);

// ---------- corrections ----------
const box = $('#edit');
$$('[data-edit]').forEach(b => b.onclick = () => {
  const f = $('form', box);
  f.field.value = b.dataset.field;
  f.building.value = b.dataset.building;
  f.value.value = b.dataset.value;
  $('#edit-title').textContent = b.dataset.label + (b.dataset.building ? ' at ' + b.dataset.building : '');
  box.showModal();
});
$('.close', box || document)?.addEventListener('click', () => box.close());
$$('[data-submit]').forEach(s => s.onchange = () => s.form.submit());
$('[data-print]')?.addEventListener('click', () => print());
$$('form').forEach(f => f.addEventListener('submit', () => setTimeout(() => $$('button', f).forEach(b => b.disabled = true))));

// ---------- keeping the agents moving ----------
// Each request runs one step. The server makes sure that two browsers never run the same step.
const waiting = JSON.parse(document.body.dataset.working), live = document.body.dataset.live;
const pause = ms => new Promise(r => setTimeout(r, ms));
async function drive(id) {
  let step = null;
  for (;;) {
    let s;
    try {
      const r = await fetch(`/submissions/${id}/run`, { method: 'POST' });
      if (!r.ok) return;
      s = await r.json();
    } catch { await pause(5000); continue; }
    const moved = s.status !== 'working' || !s.busy || (step && s.step !== step);
    step = s.step;
    if (moved && (live === 'all' || live === id)) { while (box?.open) await pause(500); location.reload(); await pause(10000); }
    if (s.status !== 'working') return;
    if (s.busy) await pause(3000);
  }
}
async function worker() { while (waiting.length) await drive(waiting.shift()); }
if (waiting.includes(live)) waiting.unshift(...waiting.splice(waiting.indexOf(live), 1));
worker(); worker();
