"""The one script of the admin web: it fills the stack tiles in as docker answers.

Served from the same origin (script-src 'self'), never inline. Everything it writes goes through
textContent / style properties, never as HTML. Without it the tiles simply stay grey."""

STACKS_JS = r"""'use strict';
(function () {
  var cards = Array.prototype.slice.call(document.querySelectorAll('a.card[data-stack]'));
  var REFRESH_MS = 15000;

  function meter(card, key, info) {
    var m = card.querySelector('.meter[data-k="' + key + '"]');
    if (!m) { return; }
    var spans = m.querySelectorAll('.label span');
    var fill = m.querySelector('.fill');
    var track = m.querySelector('.track');
    var pct = info ? Math.max(0, Math.min(100, info.pct)) : 0;
    spans[1].textContent = info ? info.text : '-';
    fill.style.width = pct.toFixed(1) + '%';
    fill.className = pct >= 85 ? 'fill hot' : 'fill';
    track.setAttribute('aria-valuenow', String(Math.round(pct)));
  }

  function apply(card, d) {
    card.setAttribute('data-state', d.css);
    var badge = card.querySelector('.badge');
    badge.className = 'badge s-' + d.css;
    badge.textContent = d.label;
    meter(card, 'cpu', d.cpu);
    meter(card, 'ram', d.ram);
  }

  function chips() {
    var n = { running: 0, stopped: 0, attention: 0, loading: 0 };
    cards.forEach(function (c) {
      var s = c.getAttribute('data-state');
      if (s === 'running') { n.running++; }
      else if (s === 'stopped') { n.stopped++; }
      else if (s === 'loading') { n.loading++; }
      else { n.attention++; }
    });
    var set = function (id, text) { var e = document.getElementById(id); if (e) { e.textContent = text; } };
    var pending = n.loading > 0;
    set('chip-running', (pending ? '…' : n.running) + ' running');
    set('chip-stopped', (pending ? '…' : n.stopped) + ' stopped');
    set('chip-attention', (pending ? '…' : n.attention) + ' need attention');
    var bad = document.getElementById('chip-attention');
    if (bad) { bad.className = n.attention > 0 ? 'chip bad' : 'chip'; }
  }

  function load(card) {
    var url = '/stacks/' + encodeURIComponent(card.getAttribute('data-stack')) + '/card';
    return fetch(url, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { if (!r.ok) { throw new Error('status ' + r.status); } return r.json(); })
      .then(function (d) { apply(card, d); })
      .catch(function () { apply(card, { label: 'unavailable', css: 'unavailable', cpu: null, ram: null }); })
      .then(chips);
  }

  function loadAll() { cards.forEach(load); }

  loadAll();
  window.setInterval(loadAll, REFRESH_MS);
})();
"""
