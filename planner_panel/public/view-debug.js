/* view-debug.js — the debug view: Task executions from the events table, one
 * execution's events in order, its blobs (full transcripts and command output), and the
 * same execution followed live. The sink contains Target Project source; it is served
 * only to a signed-in session.
 *
 * Reads: GET /api/debug/executions, GET /api/debug/executions/<task>/<epoch>,
 *        GET /api/debug/blob?path=, and the event stream with task and epoch.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, clear, replace, append, fmt } = TS.ui;

  const debug = {
    name: 'debug',
    title: 'Debug',
    subtitle: 'Every Task execution, its events in order, its blobs, and the run followed live.',
    group: 'insight',
    icon: 'debug',
    order: 4,

    scope: 'project',
    list: null,
    selected: null,
    stream: null,

    init(section) {
      const scope = TS.ui.segmented([
        { value: 'project', label: 'This project' },
        { value: 'all', label: 'All projects' },
      ], this.scope, (v) => { this.scope = v; this.renderList(); }, { small: true, label: 'Scope' });
      this.filter = h('input', { class: 'input input-s', type: 'search', placeholder: 'Task #', 'aria-label': 'Filter by Task', style: { width: '120px' } });
      this.filter.addEventListener('input', TS.ui.debounce(() => this.renderList(), 120));
      this.listHost = h('div', {});
      this.healthHost = h('div', {});
      this.detail = h('div', { class: 'stack' });
      append(section, [
        this.healthHost,
        TS.ui.notice('neutral', null,
          'Events are always recorded. Full payloads — transcripts, diffs, command output — are written to blobs only while AGENTCTL_DEBUG is on; they are kept 14 days and 5 GiB by default, and contain Target Project source.',
          'lock'),
        h('div', { class: 'toolbar' }, scope, this.filter, h('span', { class: 'toolbar-spacer' }),
          TS.ui.button('Refresh', { small: true, icon: 'refresh', onClick: () => this.load() })),
        h('div', { class: 'split split-wide' }, this.listHost, this.detail),
      ]);
    },

    show(parts) {
      this.load();
      this.route(parts);
    },

    route(parts) {
      if (parts && parts[0] && parts[1]) this.open(Number(parts[0]), Number(parts[1]));
      else if (!this.selected) this.renderPlaceholder();
    },

    hide() {
      this.stopFollow();
    },

    project() {
      if (this.scope === 'project') this.renderList();
    },

    async load() {
      if (!this.list) replace(this.listHost, TS.ui.skeletons('row', 8));
      this.loadHealth();
      try {
        const data = await TS.api.debugExecutions();
        this.list = data.executions || [];
        this.renderList();
      } catch (err) {
        replace(this.listHost, TS.ui.errorState(err, 'The debug view', () => this.load()));
      }
    },

    // The narrow first-party health board: every claim the four
    // services hold, and the names reported not covered (research and the four
    // third-party services). It reads the queue; the services themselves claim.
    async loadHealth() {
      if (!this.health) replace(this.healthHost, TS.ui.skeletons('row', 4));
      try {
        this.health = await TS.api.health();
        this.renderHealth();
      } catch (err) {
        replace(this.healthHost, TS.ui.errorState(err, 'The health board', () => this.loadHealth()));
      }
    },

    renderHealth() {
      if (!this.health) return;
      const claims = this.health.claims || [];
      const notCovered = this.health.not_covered || [];
      const table = TS.ui.table({
        compact: true,
        columns: [
          { key: 'name', label: 'Service', render: (x) => h('span', { class: 'mono', text: x.name }) },
          { key: 'instance', label: 'Instance', render: (x) => h('span', { class: 'mono muted cell-clip', title: x.instance, text: x.instance }) },
          { key: 'state', label: 'State', render: (x) => TS.ui.stateBadge(x.state, true) },
          { key: 'lease', label: 'Lease', num: true, render: (x) => h('span', { text: `${x.lease}s` }) },
        ],
        rows: claims,
        rowKey: (x) => x.name,
        empty: TS.ui.empty({ icon: 'debug', title: 'No claims', text: 'A service claims its name when it starts.', small: true }),
      });
      const covered = new Set(claims.map((x) => x.name));
      const absent = notCovered.filter((name) => !covered.has(name));
      replace(this.healthHost, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          icon('debug'),
          h('span', { class: 'panel-title' }, 'Health board'),
          h('span', { class: 'panel-sub', text: 'First-party claims, renewed every 5 s under a 30 s lease' })),
        h('div', { class: 'panel-body' },
          table.el,
          h('p', { class: 'muted', text: absent.length
            ? `Not covered: ${absent.join(', ')}. These are reported here rather than as missing claims.`
            : 'Every named service claims.' }))));
    },

    renderList() {
      if (!this.list) return;
      const slug = TS.app.project();
      const f = this.filter.value.replace('#', '').trim();
      const rows = this.list
        .filter((x) => this.scope === 'all' || !slug || x.project === slug)
        .filter((x) => !f || String(x.task).startsWith(f))
        .sort((a, b) => String(b.last_ts).localeCompare(String(a.last_ts)));
      const key = (x) => `${x.task}/${x.epoch}`;
      const tbl = TS.ui.table({
        compact: true,
        columns: [
          { key: 'task', label: 'Task', render: (x) => h('span', { class: 'row' }, h('span', { class: 'id', text: `#${x.task}` }), h('span', { class: 'muted', text: `e${x.epoch}` })) },
          { key: 'state', label: 'State', render: (x) => TS.ui.stateBadge(x.state, true) },
          { key: 'events', label: 'Events', num: true },
          { key: 'components', label: 'Components', className: 'cell-fill', render: (x) => h('span', { class: 'cell-sub cell-clip', title: (x.components || []).join(', '), text: (x.components || []).join(', ') }) },
          { key: 'last_ts', label: 'Last event', num: true, render: (x) => h('span', { title: fmt.dateTime(x.last_ts), text: fmt.ago(x.last_ts) }) },
          { key: 'sink', label: 'Blobs', render: (x) => x.sink ? h('span', { class: 'outcome-pass', title: 'A sink directory exists' }, icon('check', 'icon-s')) : h('span', { class: 'muted', text: '—' }) },
        ],
        rows,
        rowKey: key,
        selected: this.selected ? key(this.selected) : undefined,
        onRow: (x) => TS.app.go(`#/debug/${x.task}/${x.epoch}`),
        empty: TS.ui.empty({ icon: 'debug', title: 'No executions', text: 'An execution appears when a Task is claimed.', small: true }),
      });
      replace(this.listHost, tbl.el);
    },

    renderPlaceholder() {
      replace(this.detail, h('div', { class: 'panel' }, h('div', { class: 'panel-body' },
        TS.ui.empty({ icon: 'debug', title: 'Pick an execution', text: 'Its events arrive in order; blobs open beside them, and you can follow a running execution live.' }))));
    },

    async open(task, epoch) {
      this.stopFollow();
      this.selected = { task, epoch };
      this.renderList();
      this.lastId = 0;
      this.blobHost = h('div', {});
      this.log = h('div', { class: 'log', role: 'log' });
      this.followBox = h('input', { type: 'checkbox' });
      this.followBox.addEventListener('change', () => (this.followBox.checked ? this.startFollow() : this.stopFollow()));
      this.followState = h('span', { class: 'stream-state' });
      const info = (this.list || []).find((x) => x.task === task && x.epoch === epoch);
      replace(this.detail,
        h('div', { class: 'panel' },
          h('div', { class: 'panel-head' },
            icon('debug'),
            h('span', { class: 'panel-title' }, `Task #${task} · execution e${epoch}`),
            info ? TS.ui.stateBadge(info.state, true) : null,
            h('div', { class: 'panel-actions' },
              h('a', { class: 'btn btn-ghost btn-sm task-link', href: `#/board/task/${task}`, dataset: { task: String(task) } }, icon('board'), 'Task'),
              this.followState,
              h('label', { class: 'check' }, this.followBox, 'Follow live'))),
          h('div', { class: 'panel-body flush' }, this.log)),
        this.blobHost);
      replace(this.log, h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 6)));
      try {
        let data = await TS.api.debugEvents(task, epoch);
        let events = data.events || [];
        // The route answers one page and says where the next starts: read them
        // all, so a long execution is never shown cut off.
        while (data.next) {
          data = await TS.api.debugEvents(task, epoch, data.next);
          events = events.concat(data.events || []);
        }
        if (!this.selected || this.selected.task !== task || this.selected.epoch !== epoch) return;
        clear(this.log);
        if (events.some((e) => e.kind === 'debug.cap_reached')) {
          this.log.appendChild(h('div', { class: 'panel-body' }, TS.ui.notice('warning', 'Blob cap reached',
            'This execution reached AGENTCTL_DEBUG_MAX_EXEC_BYTES; later blobs were not written. Events are complete.')));
        }
        for (const ev of events) this.append(ev);
        if (!events.length) this.log.appendChild(TS.ui.empty({ icon: 'events', title: 'No events', small: true }));
        if (info && ['claimed', 'building'].includes(info.state)) {
          this.followBox.checked = true;
          this.startFollow();
        }
      } catch (err) {
        replace(this.log, h('div', { class: 'panel-body' }, TS.ui.errorState(err, 'This execution', () => this.open(task, epoch))));
      }
    },

    append(ev) {
      if (ev.id && ev.id <= this.lastId) return;
      this.lastId = Math.max(this.lastId, ev.id || 0);
      this.log.appendChild(TS.eventRow(ev, { hideCorr: true, onBlob: (path, bytes) => this.openBlob(path, bytes) }));
    },

    startFollow() {
      if (!this.selected) return;
      this.stopFollow();
      const { task, epoch } = this.selected;
      this.stream = TS.api.stream({ task, epoch }, {
        onEvent: (ev) => {
          const atEnd = this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < 60;
          this.append(ev);
          if (atEnd) this.log.scrollTop = this.log.scrollHeight;
        },
        onState: (state) => TS.streamState(this.followState, state),
      });
    },

    stopFollow() {
      if (this.stream) this.stream.close();
      this.stream = null;
      if (this.followState) replace(this.followState);
    },

    async openBlob(path, bytes) {
      replace(this.blobHost, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' }, icon('file'), h('span', { class: 'panel-title mono', text: path.split('/').pop() }),
          h('span', { class: 'panel-sub', text: fmt.bytes(bytes) })),
        h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 4))));
      try {
        const text = await TS.api.blob(path);
        replace(this.blobHost, h('div', { class: 'panel' },
          h('div', { class: 'panel-head' },
            icon('file'),
            h('span', { class: 'panel-title mono', text: path.split('/').pop() }),
            h('span', { class: 'panel-sub', text: `${fmt.bytes(bytes)} · read-only` }),
            h('div', { class: 'panel-actions' },
              TS.ui.button('Copy', { small: true, icon: 'copy', onClick: () => TS.ui.copyText(text) }),
              h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close the blob', on: { click: () => clear(this.blobHost) } }, icon('x')))),
          h('div', { class: 'panel-body' },
            h('div', { class: 'stack-s' },
              h('span', { class: 'mono muted', text: path }),
              TS.ui.untrusted(text, 'Recorded run output — may contain model text and project source; shown as plain text')))));
        this.blobHost.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } catch (err) {
        replace(this.blobHost, TS.ui.errorState(err, 'The blob', () => this.openBlob(path, bytes)));
      }
    },
  };

  TS.app.registerView(debug);
})();
