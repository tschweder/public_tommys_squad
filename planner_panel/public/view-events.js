/* view-events.js — live events. One stream for the whole system: the server
 * replays the newest 200 matching events, then sends each new one as it is written.
 *
 * Reads: GET /api/events/stream?project=&task=&epoch= (text/event-stream).
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, clear, replace, append, fmt, noValue } = TS.ui;

  const MAX_ROWS = 1000;

  /** One event row, shared with the Debug view. */
  function eventRow(ev, opts = {}) {
    const fields = ev.fields || {};
    const summary = h('span', { class: 'log-fields' });
    for (const [k, v] of Object.entries(fields).slice(0, 6)) {
      // A field's value as a person reads it: absent means the word itself is
      // never spoken, present means the value is — including 0 and false, which
      // are values and not missing ones.
      //
      // typeof null === 'object', so a null value used to be JSON.stringify'd
      // into the five characters "null" and read out of the log a person opens to
      // find out what a build did. It is checked before the stringify, not after:
      // JSON.stringify(null) is the string "null", which is present.
      //
      // String() for everything that is present, because append() drops `false`
      // the way it drops null: a field set to false would render as nothing, and
      // "no value" would be a lie about it. 0 and "" survive it as themselves.
      const shown = v === null || v === undefined
        ? null : (typeof v === 'object' ? JSON.stringify(v) : String(v));
      append(summary, [h('span', { class: 'k', text: `${k}=` }), noValue(k, shown), '  ']);
    }
    const corr = [
      ev.task ? `#${ev.task}` : null,
      ev.epoch ? `e${ev.epoch}` : null,
      ev.attempt ? `a${ev.attempt}` : null,
    ].filter(Boolean).join(' ') || ev.project || '—';
    if (opts.hideCorr && ev.attempt) summary.prepend(h('span', { class: 'k', text: `a${ev.attempt}  ` }));
    const row = h('div', { class: 'log-row' + (opts.hideCorr ? ' no-corr' : ''), tabindex: '0', dataset: { component: ev.component, kind: ev.kind } },
      h('span', { class: 'log-time', title: fmt.dateTime(ev.ts), text: fmt.clock(ev.ts) }),
      TS.ui.comp(ev.component),
      h('span', { class: 'log-kind', text: ev.kind }),
      opts.hideCorr ? null : h('span', { class: 'log-corr', title: ev.project || '', text: corr }),
      summary);
    let detail = null;
    const toggle = () => {
      if (detail) {
        detail.remove();
        detail = null;
        row.classList.remove('is-open');
        return;
      }
      row.classList.add('is-open');
      const blobs = [];
      if (fields.blob_path && opts.onBlob) {
        blobs.push(h('button', { class: 'blob-link', type: 'button', on: { click: () => opts.onBlob(fields.blob_path, fields.blob_bytes) } },
          icon('file', 'icon-s'), `${fields.blob_path.split('/').pop()} · ${fmt.bytes(fields.blob_bytes)}`));
      }
      detail = h('div', { class: 'log-detail stack-s' },
        h('div', { class: 'row-wrap' },
          h('span', { class: 'mono muted', text: `#${ev.id} · ${fmt.iso(ev.ts)}` }),
          ev.task ? TS.ui.taskLink(ev.task, `Task #${ev.task}`) : null,
          blobs),
        TS.ui.codeBlock(JSON.stringify(fields, null, 2)));
      row.after(detail);
    };
    row.addEventListener('click', toggle);
    row.addEventListener('keydown', (e) => { if (e.key === 'Enter') toggle(); });
    return row;
  }

  function streamState(el, state) {
    const map = {
      connecting: ['Connecting…', ''],
      live: ['Live', 'is-live'],
      paused: ['Paused', 'is-paused'],
      down: ['Disconnected — retrying', 'is-down'],
      unauthorized: ['Signed out', 'is-down'],
      missing: ['Not available in this build', 'is-down'],
    };
    const [text, cls] = map[state] || [state, ''];
    el.className = 'stream-state ' + cls;
    replace(el, h('span', { class: 'dot' }), text);
  }

  const events = {
    name: 'events',
    title: 'Events',
    subtitle: 'Everything every component reports, as it happens. The same events feed the history and the debug log.',
    group: 'insight',
    icon: 'events',
    order: 3,

    scope: 'project',
    paused: false,
    follow: true,
    stream: null,
    buffer: [],

    init(section) {
      this.state = h('span', { class: 'stream-state' });
      const scope = TS.ui.segmented([
        { value: 'project', label: 'This project' },
        { value: 'all', label: 'All' },
      ], this.scope, (v) => { this.scope = v; this.connect(); }, { small: true, label: 'Scope' });
      this.task = h('input', { class: 'input input-s', type: 'number', min: '1', placeholder: 'Task', 'aria-label': 'Task id', style: { width: '92px' } });
      this.epoch = h('input', { class: 'input input-s', type: 'number', min: '1', placeholder: 'Epoch', 'aria-label': 'Execution epoch', style: { width: '84px' } });
      const reconnect = TS.ui.debounce(() => this.connect(), 400);
      this.task.addEventListener('input', reconnect);
      this.epoch.addEventListener('input', reconnect);
      this.component = h('select', { class: 'select select-s', 'aria-label': 'Component' }, h('option', { value: '', text: 'Every component' }));
      this.component.addEventListener('change', () => this.applyFilter());
      this.kind = h('input', { class: 'input input-s', type: 'search', placeholder: 'Kind contains…', 'aria-label': 'Kind filter', style: { width: '150px' } });
      this.kind.addEventListener('input', TS.ui.debounce(() => this.applyFilter(), 120));
      this.pauseBtn = TS.ui.button('Pause', { small: true, icon: 'pause', onClick: () => this.togglePause() });
      const clearBtn = TS.ui.button('Clear', { small: true, kind: 'ghost', onClick: () => { clear(this.log); this.divided = true; } });
      const follow = h('input', { type: 'checkbox', checked: true });
      follow.addEventListener('change', () => { this.follow = follow.checked; });
      this.log = h('div', { class: 'log', role: 'log', 'aria-live': 'off' });
      this.host = h('div', {});
      append(section, [
        h('div', { class: 'toolbar' },
          this.state, scope, this.task, this.epoch, this.component, this.kind,
          h('span', { class: 'toolbar-spacer' }),
          h('label', { class: 'check' }, follow, 'Follow'),
          this.pauseBtn, clearBtn),
        this.host,
        this.log,
      ]);
    },

    show() {
      this.connect();
    },

    hide() {
      if (this.stream) this.stream.close();
      this.stream = null;
    },

    project() {
      if (this.scope === 'project') this.connect();
    },

    params() {
      return {
        project: this.scope === 'project' ? TS.app.project() : null,
        task: this.task.value || null,
        epoch: this.epoch.value || null,
      };
    },

    connect() {
      this.hide();
      clear(this.log);
      replace(this.host);
      this.divided = false;
      this.connectedAt = Date.now();
      this.paused = false;
      this.buffer = [];
      this.updatePauseButton();
      this.stream = TS.api.stream(this.params(), {
        onEvent: (ev) => this.onEvent(ev),
        onState: (state) => {
          streamState(this.state, this.paused && state === 'live' ? 'paused' : state);
          if (state === 'missing') {
            replace(this.host, TS.ui.missing('The live event stream'));
            this.log.hidden = true;
          } else {
            this.log.hidden = false;
          }
        },
      });
    },

    onEvent(ev) {
      if (this.paused) {
        this.buffer.push(ev);
        this.updatePauseButton();
        return;
      }
      this.addRow(ev);
    },

    addRow(ev) {
      if (!this.divided) {
        const t = new Date(ev.ts).getTime();
        if (t >= this.connectedAt - 2000) {
          this.divided = true;
          this.log.appendChild(h('div', { class: 'log-divider' }, icon('radio', 'icon-s'), 'Live from here'));
        }
      }
      this.noteComponent(ev.component);
      const row = eventRow(ev, { onBlob: (path) => TS.app.go(`#/debug/${ev.task}/${ev.epoch}`) });
      row.hidden = !this.matches(ev.component, ev.kind);
      const nearBottom = this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < 60;
      this.log.appendChild(row);
      while (this.log.childElementCount > MAX_ROWS) this.log.firstElementChild.remove();
      if (this.follow && nearBottom) this.log.scrollTop = this.log.scrollHeight;
    },

    noteComponent(name) {
      if (!name || [...this.component.options].some((o) => o.value === name)) return;
      this.component.appendChild(h('option', { value: name, text: name }));
    },

    matches(component, kind) {
      const c = this.component.value;
      const k = this.kind.value.trim().toLowerCase();
      return (!c || component === c) && (!k || String(kind).toLowerCase().includes(k));
    },

    applyFilter() {
      for (const row of this.log.querySelectorAll('.log-row')) {
        row.hidden = !this.matches(row.dataset.component, row.dataset.kind);
        const next = row.nextElementSibling;
        if (next && next.classList.contains('log-detail')) next.hidden = row.hidden;
      }
    },

    togglePause() {
      this.paused = !this.paused;
      this.updatePauseButton();
      streamState(this.state, this.paused ? 'paused' : 'live');
      if (!this.paused) {
        const pending = this.buffer;
        this.buffer = [];
        for (const ev of pending) this.addRow(ev);
      }
    },

    updatePauseButton() {
      replace(this.pauseBtn, icon(this.paused ? 'play' : 'pause'), this.paused ? `Resume${this.buffer.length ? ` (${this.buffer.length})` : ''}` : 'Pause');
    },
  };

  TS.eventRow = eventRow;
  TS.streamState = streamState;
  TS.app.registerView(events);
})();
