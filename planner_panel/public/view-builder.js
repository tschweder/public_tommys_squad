/* view-builder.js — builder control per project.
 *
 * Reads: GET /api/builder (the shell polls it every 5 s for the top-bar pill; this view
 * renders the same answer). Writes: POST /api/builder/<slug>/control {"desired"}.
 * A pause takes effect at the next Worker boundary; a running Worker is never killed.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const DESIRED = [
    { value: 'running', label: 'Running', icon: 'play', title: 'Claim and run Tasks' },
    { value: 'paused', label: 'Paused', icon: 'pause', title: 'Finish the running Worker, then wait' },
    { value: 'stopped', label: 'Stopped', icon: 'stop', title: 'Like paused; the loop exits once idle' },
    { value: 'draining', label: 'Draining', icon: 'pause', title: 'Claim nothing more; running Tasks finish. A deploy sets this.' },
  ];

  const builder = {
    name: 'builder',
    title: 'Builder',
    subtitle: 'Start, pause and stop the builder per project. A pause lands at the next Worker boundary.',
    group: 'work',
    icon: 'builder',
    order: 3,

    init(section) {
      this.host = h('div', {});
      append(section, [
        TS.ui.notice('neutral', null,
          'The panel writes the desired state into PostgreSQL and the builder reads it before every claim and every Worker. Nothing here kills a running Worker.',
          'info'),
        this.host,
      ]);
      TS.bus.addEventListener('builder', () => {
        if (!this.section.hidden) this.render();
      });
    },

    show() {
      replace(this.host, h('div', { class: 'builder-grid' }, TS.ui.skeletons('card', 2)));
      TS.app.refreshBuilder();
    },

    project() {
      this.render();
    },

    render() {
      const st = TS.app.state;
      if (st.builderError) {
        replace(this.host, TS.ui.errorState(st.builderError, 'Builder control', () => TS.app.refreshBuilder()));
        return;
      }
      const projects = (st.builder && st.builder.projects) || [];
      if (!projects.length) {
        replace(this.host, TS.ui.empty({ icon: 'builder', title: 'No projects', text: 'The builder runs one loop per project in config/projects/.' }));
        return;
      }
      const selected = TS.app.project();
      const sorted = projects.slice().sort((a, b) => (b.slug === selected) - (a.slug === selected) || a.slug.localeCompare(b.slug));
      replace(this.host, h('div', { class: 'builder-grid' }, sorted.map((p) => projectCard(p))));
    },
  };

  function statusOf(p) {
    if (p.down) return { key: 'down', label: 'Down', tone: 'danger' };
    const s = p.state || p.desired;
    return {
      running: { key: 'running', label: 'Running', tone: 'success' },
      paused: { key: 'paused', label: 'Paused', tone: 'warning' },
      stopped: { key: 'stopped', label: 'Stopped', tone: 'neutral' },
      draining: { key: 'draining', label: 'Draining', tone: 'warning' },
    }[s] || { key: s, label: s || 'Unknown', tone: 'neutral' };
  }

  function projectCard(p) {
    const status = statusOf(p);
    const inflight = p.in_flight || [];
    const seg = TS.ui.segmented(DESIRED, p.desired, (value) => change(p, value, seg), { label: `Desired state of ${p.slug}` });

    const transitioning = !p.down && p.state && p.desired && p.state !== p.desired;
    const card = h('div', { class: 'panel builder-card' + (p.down ? ' is-down' : '') },
      h('div', { class: 'panel-head' },
        icon('folder'),
        h('span', { class: 'panel-title', text: p.slug }),
        p.slug === TS.app.project() ? TS.ui.chip('selected', 'chip-accent') : null,
        h('span', { class: 'grow' }),
        TS.ui.badge(status.label, status.tone, status.key === 'running' ? 'pulse' : '')),
      h('div', { class: 'panel-body stack' },
        p.down ? TS.ui.notice('danger', 'The builder is down',
          p.heartbeat_at
            ? `No heartbeat for ${fmt.duration(p.heartbeat_age_s)}. Check the builder service (docker compose ps builder).`
            : 'It has never sent a heartbeat for this project. Is the builder service running?') : null,
        h('div', { class: 'builder-controls' },
          seg,
          transitioning ? h('span', { class: 'builder-hint' }, icon('clock', 'icon-s'), ` ${p.desired === 'running' ? 'Starting' : 'Pausing'} — the running Worker finishes first.`) : null),
        h('div', { class: 'stat-row' },
          stat('Heartbeat', p.heartbeat_at ? fmt.ago(p.heartbeat_at) : 'never', p.heartbeat_at ? fmt.dateTime(p.heartbeat_at) : null),
          stat('Queue', fmt.plural(p.queue_depth || 0, 'Task')),
          stat('In flight', String(inflight.length)),
          stat('Builder', p.builder_id || '—'))),
      inflight.length
        ? TS.ui.table({
          compact: true,
          columns: [
            { key: 'task', label: 'Task', render: (r) => TS.ui.taskLink(r.task) },
            { key: 'epoch', label: 'Execution', render: (r) => `e${r.epoch}` },
            { key: 'stage', label: 'Stage' },
            { key: 'worker', label: 'Worker', num: true },
            { key: 'attempt', label: 'Attempt', num: true },
            { key: 'started_at', label: 'Running for', num: true, render: (r) => fmt.since(r.started_at) },
          ],
          rows: inflight,
        }).el
        : h('div', { class: 'panel-foot muted' }, icon('check', 'icon-s'), 'Nothing in flight'));
    return card;
  }

  function stat(label, value, title) {
    return h('div', { class: 'stat', title: title || null },
      h('span', { class: 'stat-label', text: label }),
      h('span', { class: 'stat-value', text: value }));
  }

  async function change(p, value, seg) {
    if (value === p.desired) return;
    if (value === 'stopped') {
      const ok = await TS.ui.confirm({
        title: `Stop the builder for ${p.slug}?`,
        icon: 'stop',
        tone: 'warning',
        body: 'It claims nothing more, lets a running Worker finish, and its loop exits once idle. Start it again from here.',
        confirm: { label: 'Stop' },
      });
      if (!ok) {
        seg.setValue(p.desired);
        return;
      }
    }
    try {
      await TS.api.control(p.slug, value);
      TS.ui.toast('success', `${p.slug}: desired state is now ${value}.`);
    } catch (err) {
      seg.setValue(p.desired);
      TS.ui.toast('error', err.noRoute ? `Builder control is not available in this build.` : err.message);
    }
    TS.app.refreshBuilder();
  }

  TS.app.registerView(builder);
})();
