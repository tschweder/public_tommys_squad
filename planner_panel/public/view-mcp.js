/* view-mcp.js — the MCP servers the Planner has.
 *
 * Reads: GET /api/mcp — the two tool servers the Planner has (TPH, the
 * Planner's harness, calls the board's tools in-process and the sealed
 * Structurizr service over HTTP), and
 * per opted-in project the Architecture Snapshot statuses the builder recorded.
 *
 * The sealed structurizr service is not the panel's to reach: it publishes no
 * port, joins only the internal `tomsquad-arch` network, and the
 * model is rendered from the snapshot rather than by asking the service.
 * So this view shows what the system
 * already knows — the measured pin, the tools the running image listed,
 * the pre-screen's own constants — and a snapshot's `unavailable` status, which
 * is how the system says the builder could not reach the service at that claim.
 *
 * A reader: it writes nothing, and every value it renders is text through
 * TS.ui, never HTML. A value the queue has no row for reads as the shared
 * placeholder, never the word "null".
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, append, replace, fmt } = TS.ui;

  //: The five Architecture Snapshot statuses the builder records, in the reader's
  //: words. `unavailable` is the one this view exists to make visible.
  const STATUS_LABEL = { valid: 'Valid', invalid: 'Invalid', refused: 'Refused',
                         absent: 'Absent', unavailable: 'Unavailable' };

  const SEAL_LABEL = { network: 'Network', internal: 'Internal only',
                       reachable_by: 'Reachable by', published_ports: 'Published ports',
                       volumes: 'Volumes', credentials: 'Credentials',
                       read_only: 'Read-only root' };

  /** Yes or no, in the reader's words — never a bare boolean. */
  function yesNo(value) {
    return value ? 'yes' : 'no';
  }

  /** One label and its value, as the Docs view's Architecture stats read. */
  function cell(label, value) {
    return h('div', { class: 'stat' },
      h('span', { class: 'stat-label', text: label }),
      h('span', { class: 'stat-value' }, TS.ui.noValue(label.toLowerCase(), value)));
  }

  /** One label and its values, as chips. An empty list is a sentence, not a gap. */
  function chips(label, values) {
    const list = values || [];
    return h('div', { class: 'row-wrap' },
      h('span', { class: 'field-hint', text: `${label}:` }),
      list.length
        ? list.map((value) => TS.ui.chip(value, 'mono'))
        : h('span', { class: 'muted', text: 'none' }));
  }

  /** The status badge a snapshot's own status earns. */
  function statusBadge(status) {
    if (!status) return null;
    return TS.ui.badge(STATUS_LABEL[status] || status,
      status === 'valid' ? 'success' : 'warning');
  }

  const mcp = {
    name: 'mcp',
    title: 'MCP',
    subtitle: 'The MCP servers the Planner has. The panel describes them; it never probes the sealed one.',
    group: 'insight',
    icon: 'link',
    order: 6,

    data: null,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() {
      this.load(true);
    },

    async load(skeleton) {
      if (skeleton) replace(this.host, TS.ui.skeletons('card', 2));
      try {
        this.data = await TS.api.mcp();
        this.render();
      } catch (err) {
        replace(this.host, TS.ui.errorState(err, 'The MCP view', () => this.load(true)));
      }
    },

    render() {
      const d = this.data || {};
      const servers = d.servers || [];
      const projects = d.projects || [];
      TS.app.setCount('mcp', 0, false);
      replace(this.host, this.summary(servers, projects),
        ...servers.map((server) => this.serverPanel(server)),
        this.projectsPanel(projects));
    },

    /** The one line a reader needs before the detail. */
    summary(servers, projects) {
      const structurizr = servers.find((s) => s.name === 'structurizr');
      const unreachable = projects.reduce((total, entry) =>
        total + ((entry.snapshots && entry.snapshots.by_status
          && entry.snapshots.by_status.unavailable) || 0), 0);
      const bits = [
        `${servers.length} server${servers.length === 1 ? '' : 's'} the Planner can call`,
        `${projects.length} opted-in project${projects.length === 1 ? '' : 's'}`,
        unreachable
          ? `${unreachable} snapshot${unreachable === 1 ? '' : 's'} could not reach the service`
          : 'the service was reachable at every snapshot',
      ];
      return h('div', { class: 'panel' },
        h('div', { class: 'panel-body stack-s' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'summary-line', text: bits.join(' · ') }),
            h('span', { class: 'grow' }),
            TS.ui.badge(structurizr ? 'sealed' : 'no sealed server',
              structurizr && structurizr.seal && structurizr.seal.internal
                ? 'neutral' : 'warning')),
          h('span', { class: 'field-hint', text: 'The panel describes these servers from the Queue’s own records and the pinned measurements; it never asks the sealed service anything, because that service is reachable only from the builder and TPH, the Planner’s harness.' })));
    },

    /** One server: what it is, how it is started, what it may do. */
    serverPanel(server) {
      const body = h('div', { class: 'panel-body stack-s' });
      const pairs = [
        ['Transport', h('span', { class: 'mono', text: server.transport })],
        ['Command', h('span', { class: 'mono', text: server.command })],
        ['Connects as', server.connects_as
          ? h('span', { class: 'mono', text: server.connects_as }) : null],
      ];
      if (server.endpoint) {
        pairs.push(['Endpoint (internal)', h('span', { class: 'mono', text: server.endpoint })]);
      }
      if (server.image) {
        pairs.push(['Pinned image', h('span', { class: 'mono', text: server.image })]);
      }
      if (server.flags && server.flags.length) {
        pairs.push(['Flags', h('span', { class: 'mono', text: server.flags.join(' ') })]);
      }
      append(body, [TS.ui.kv(pairs)]);

      append(body, [chips('Tools', server.tools)]);
      if (server.writes && server.writes.length) {
        append(body, [chips('Tools that write', server.writes)]);
      }
      if (server.refused_directives && server.refused_directives.length) {
        append(body, [chips('Refused by name', server.refused_directives)]);
      }
      if (server.limits && Object.keys(server.limits).length) {
        const limits = server.limits;
        append(body, [h('div', { class: 'stat-row' },
          cell('DSL cap (bytes)', limits.dsl_bytes),
          cell('Depth', limits.depth),
          cell('Timeout (s)', limits.timeout_s))]);
      }
      if (server.seal && Object.keys(server.seal).length) {
        append(body, [h('div', { class: 'field-hint', text: 'The seal' }),
          TS.ui.kv(Object.entries(SEAL_LABEL).map(([key, label]) => {
            const value = server.seal[key];
            if (value === undefined) return [label, null];
            if (Array.isArray(value)) {
              return [label, h('span', { class: 'mono', text: value.join(', ') })];
            }
            if (typeof value === 'boolean') {
              return [label, h('span', { text: yesNo(value) })];
            }
            return [label, h('span', { class: 'mono', text: String(value) })];
          }))]);
      }
      if (server.note) {
        append(body, [TS.ui.notice('neutral', null, server.note, 'info')]);
      }

      return h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          TS.ui.icon(server.name === 'structurizr' ? 'lock' : 'board'),
          h('span', { class: 'panel-title', text: server.title })),
        body);
    },

    /** Per opted-in project, the snapshots the builder recorded. */
    projectsPanel(projects) {
      const body = h('div', { class: 'panel-body stack-s' });
      append(body, [h('span', { class: 'field-hint', text: 'One row per project that has opted into the Architecture Model. “Unavailable” is the builder saying it could not reach the service at that claim — a snapshot that failed to being taken is a fact, not a gap.' })]);

      if (!projects.length) {
        append(body, [TS.ui.empty({
          small: true,
          icon: 'layers',
          title: 'No project keeps an architecture model',
          text: 'A project opts in through its project file’s architecture section, and the human writes one Structurizr DSL workspace in the project itself.',
        })]);
      } else {
        append(body, [TS.ui.table({
          columns: [
            { key: 'slug', label: 'Project', render: (r) => TS.ui.chip(r.slug, 'chip-accent mono') },
            { key: 'snapshots', label: 'Snapshots', render: (r) => {
              const s = r.snapshots || {};
              const parts = Object.entries(s.by_status || {})
                .map(([status, count]) => `${STATUS_LABEL[status] || status} · ${count}`);
              return h('span', { class: 'mono', text: parts.length ? parts.join('  ') : 'none yet' });
            } },
            { key: 'latest', label: 'Latest', render: (r) => (r.latest
              ? statusBadge(r.latest.status)
              : TS.ui.noValue('snapshot', null)) },
            { key: 'commit', label: 'Commit', render: (r) => (r.latest && r.latest.commit
              ? h('span', { class: 'mono', title: r.latest.commit, text: r.latest.commit.slice(0, 12) })
              : TS.ui.noValue('commit', null)) },
            { key: 'elements', label: 'Elements', render: (r) => (r.latest
              ? TS.ui.noValue('elements', r.latest.elements)
              : TS.ui.noValue('elements', null)) },
            { key: 'recorded', label: 'Recorded', render: (r) => (r.latest && r.latest.created_at
              ? h('span', { class: 'muted', title: fmt.dateTime(r.latest.created_at), text: fmt.ago(r.latest.created_at) })
              : TS.ui.noValue('recorded', null)) },
          ],
          rows: projects,
          empty: TS.ui.empty({ icon: 'layers', title: 'No snapshots yet', small: true }),
        }).el]);
      }

      return h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          TS.ui.icon('layers'),
          h('span', { class: 'panel-title', text: 'Architecture snapshots' }),
          h('span', { class: 'panel-sub', text: 'what the builder recorded at each claim' })),
        body);
    },
  };

  TS.app.registerView(mcp);
})();
