/* view-home.js — the home page: every project, on one screen.
 *
 * Every other view answers for one project or one kind of thing. This one
 * answers what a person asks first: is there anything I have to do, and is
 * anything wrong? Four blocks, across all projects:
 *
 *   Needs you   pull requests to merge, failed Tasks, Tasks that cannot start,
 *               Tasks that would collide at the merge, proposals to decide
 *   Running     what the builders carry now, and a builder that is silent
 *   Cost        today, the last seven days, per project, the dearest Tasks
 *   System      health, the last deploy, the CI's word on the default branch
 *
 * It reads one route and offers the actions the other views already have: a
 * Task opens in the Task view, a failed one can be requeued or cancelled here.
 * The pull requests to merge come as the route orders them — a blocker's before
 * the ones that wait on it — each marked with what its reader reads first, in
 * the words its body opens with. The list offers no merge: the owner merges
 * each pull request, after reading it, in Forgejo.
 * A block with nothing to say says so in one line, so an empty page reads as
 * "nothing is waiting" rather than as nothing having loaded.
 *
 * Reads: GET /api/home (the shell polls it; this view draws the same answer).
 * Writes: the Task actions, through the shell's own taskAction.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const HEALTH_TONES = { ready: 'success', starting: 'info', paused: 'warning', error: 'danger' };
  const DEPLOY_TONES = {
    succeeded: 'success', failed: 'danger', rollback_failed: 'danger',
    rolled_back: 'warning', cancelled: 'warning', running: 'info', queued: 'info',
  };
  const CI_TONES = { success: 'success', failure: 'danger', pending: 'info', 'not tested': 'neutral' };

  const home = {
    name: 'home',
    title: 'Home',
    subtitle: 'What needs you, what runs, what it costs and whether the system is well — across every project.',
    group: 'work',
    icon: 'sparkle',
    order: 0,

    init(section) {
      this.host = h('div', { class: 'stack-l' });
      append(section, [this.host]);
      TS.bus.addEventListener('home', (ev) => {
        if (TS.app.current && TS.app.current() !== 'home') return;
        if (ev.detail) render(this.host, ev.detail);
      });
      TS.bus.addEventListener('task-changed', () => TS.app.refreshHome());
    },

    show() {
      const known = TS.app.state.home;
      if (known) render(this.host, known);
      else replace(this.host, TS.ui.skeletons('row', 6));
      TS.app.refreshHome().then((data) => {
        if (!data && TS.app.state.homeError) {
          replace(this.host, TS.ui.errorState(TS.app.state.homeError, 'The home page', () => this.show()));
        }
      });
    },
  };

  TS.app.registerView(home);

  /* ------------------------------------------------------------------ pieces */

  function panel(title, sub, body, extra) {
    return h('div', { class: 'panel' },
      h('div', { class: 'panel-head' },
        h('div', { class: 'grow' },
          h('div', { class: 'panel-title', text: title }),
          sub ? h('div', { class: 'panel-sub', text: sub }) : null),
        extra || null),
      h('div', { class: 'panel-body stack' }, body));
  }

  function group(title, listed, row, nothing) {
    const items = listed.items || [];
    if (!items.length) return h('div', { class: 'muted', text: nothing });
    const more = listed.count - items.length;
    return h('div', { class: 'stack-s' },
      h('div', { class: 'field-label', text: `${title} (${listed.count})` }),
      ...items.map(row),
      more > 0 ? h('div', { class: 'muted', text: `… and ${more} more` }) : null);
  }

  function taskRow(item, ...rest) {
    return h('div', { class: 'list-item' },
      h('div', { class: 'list-item-top' },
        TS.ui.taskLink(item.task),
        h('span', { class: 'list-item-title', text: item.title }),
        TS.ui.chip(item.project)),
      ...rest);
  }

  function actions(item) {
    const task = { id: item.task, title: item.title };
    const act = (action) => async () => { await TS.app.taskAction(task, action); TS.app.refreshHome(); };
    return h('div', { class: 'row' },
      TS.ui.button('Requeue', { small: true, icon: 'requeue', onClick: act('requeue') }),
      TS.ui.button('Cancel', { small: true, icon: 'ban', onClick: act('cancel') }),
      h('span', { class: 'muted', text: 'Open the Task for why it failed.' }));
  }

  function needsYou(needs) {
    const approvals = needs.approvals || { total: 0 };
    const quiet = !needs.to_merge.count && !needs.failed.count && !needs.blocked.count
      && !needs.conflicts.count && !approvals.total;
    if (quiet) {
      return panel('Needs you', null, [h('div', { class: 'row' }, icon('circle-check'),
        h('span', { text: 'Nothing is waiting for you.' }))]);
    }
    return panel('Needs you', 'Across every project. A Task opens in its own view.', [
      group('To merge', needs.to_merge, (item) => taskRow(item,
        item.read_first
          ? h('div', { class: 'row' }, icon('alert'),
              h('span', { text: `Read first: ${item.read_first.text}` }))
          : null,
        h('div', { class: 'list-item-meta' },
          TS.ui.prLink(item.pr_number, item.pr_url), ' · waiting ', fmt.ago(item.since),
          (item.waits_on || []).length
            ? [' · merge after ', ...item.waits_on.map((id, i) => [i ? ', ' : '', 'Task ', TS.ui.taskLink(id)])]
            : null)),
        'No pull request is waiting for a merge.'),
      group('Failed', needs.failed, (item) => taskRow(item,
        item.reason ? h('div', { class: 'list-item-meta', text: item.reason }) : null,
        actions(item)),
        'No Task has failed.'),
      group('Cannot start', needs.blocked, (item) => taskRow(item,
        h('div', { class: 'list-item-meta' },
          item.never ? 'Will never start: ' : 'Blocked by ',
          item.blockers.map((b, i) => [i ? ', ' : '', TS.ui.taskLink(b.task), ` ${b.title} (${b.state})`]))),
        'No Task is waiting on another.'),
      group('Would collide', needs.conflicts, (item) => h('div', { class: 'list-item' },
        h('div', { class: 'list-item-top' }, icon('alert'),
          TS.ui.taskLink(item.tasks[0]), h('span', { text: ' and ' }), TS.ui.taskLink(item.tasks[1]),
          TS.ui.chip(item.project)),
        h('div', { class: 'list-item-meta' },
          'Both change ', h('span', { class: 'mono', text: item.path }),
          ' and nothing orders them: the second pull request to merge will conflict.')),
        'No two open Tasks change the same file.'),
      approvals.total
        ? h('div', { class: 'row-wrap' },
            h('span', { class: 'field-label', text: `Proposals to decide (${approvals.total})` }),
            approvals.skills ? h('a', { href: '#/skills/proposals', text: `${approvals.skills} skill` }) : null,
            approvals.workers ? h('a', { href: '#/workers', text: `${approvals.workers} worker` }) : null,
            approvals.settings ? h('a', { href: '#/settings', text: `${approvals.settings} setting` }) : null)
        : h('div', { class: 'muted', text: 'No proposal is waiting for a decision.' }),
    ]);
  }

  function running(run) {
    const down = run.builders_down || [];
    const body = [];
    if (down.length) {
      body.push(TS.ui.notice('danger', 'A builder is not answering',
        h('span', {}, down.join(', '), ' — ', h('a', { href: '#/builder', text: 'open Builder' }))));
    }
    if (!run.tasks.length) {
      body.push(h('div', { class: 'muted', text: run.queued
        ? `Nothing runs. ${fmt.plural(run.queued, 'Task')} queued.`
        : 'Nothing runs and nothing is queued.' }));
    } else {
      body.push(...run.tasks.map((item) => taskRow(item,
        h('div', { class: 'list-item-meta' },
          `${item.stage || 'starting'}`, item.attempt ? ` · attempt ${item.attempt}` : '',
          item.started_at ? [' · since ', fmt.ago(item.started_at)] : ''))));
      if (run.queued) body.push(h('div', { class: 'muted', text: `${fmt.plural(run.queued, 'Task')} queued behind.` }));
    }
    return panel('Running', null, body);
  }

  function money(amounts) {
    const entries = Object.entries(amounts || {});
    if (!entries.length) return '—';
    return entries.map(([currency, amount]) => fmt.money(currency, amount)).join(' + ');
  }

  function costs(cost) {
    const body = [TS.ui.kv([
      ['Today', money(cost.today)],
      [`Last ${cost.week_days} days`, money(cost.week)],
    ])];
    if (cost.prices_unreadable) {
      body.push(TS.ui.notice('warning', null, 'config/prices.yaml cannot be read, so nothing is priced.'));
    } else if (cost.unpriced_tokens) {
      body.push(h('div', { class: 'muted', text:
        `${fmt.num(cost.unpriced_tokens)} tokens this week have no price in config/prices.yaml and are not in these sums.` }));
    }
    if (cost.projects.length) {
      body.push(h('div', { class: 'stack-s' },
        h('div', { class: 'field-label', text: 'By project, this week' }),
        ...cost.projects.map((p) => h('div', { class: 'row' },
          TS.ui.chip(p.project), h('span', { class: 'grow' }),
          h('span', { class: 'mono', text: money(p.cost) })))));
    }
    if (cost.top_tasks.length) {
      body.push(h('div', { class: 'stack-s' },
        h('div', { class: 'field-label', text: 'Dearest Tasks, this week' }),
        ...cost.top_tasks.map((t) => h('div', { class: 'row' },
          TS.ui.taskLink(t.task), h('span', { class: 'grow', text: t.title }),
          h('span', { class: 'mono', text: money(t.cost) })))));
    }
    return panel('Cost', null, body, h('a', { href: '#/metrics', text: 'Metrics' }));
  }

  function system(sys) {
    const deploy = sys.deploy;
    const ci = sys.ci;
    return panel('System', null, [
      h('div', { class: 'row-wrap' },
        ...(sys.health.length
          ? sys.health.map((c) => TS.ui.badge(`${c.name}: ${c.state}`, HEALTH_TONES[c.state] || 'neutral'))
          : [h('span', { class: 'muted', text: 'No service has reported its health yet.' })])),
      TS.ui.kv([
        ['Last deploy', deploy
          ? h('span', { class: 'row-wrap' },
              TS.ui.badge(deploy.state.replace('_', ' '), DEPLOY_TONES[deploy.state] || 'neutral'),
              h('span', { text: `${deploy.target} ← ` }),
              h('span', { class: 'mono', text: (deploy.commit || deploy.ref || '').slice(0, 12) }),
              h('span', { class: 'muted', text: deploy.finished_at ? fmt.ago(deploy.finished_at) : '' }),
              h('a', { href: '#/deploy', text: 'Deploy' }))
          : h('span', { class: 'muted', text: 'None recorded.' })],
        ['CI of the default branch', ci
          ? h('span', { class: 'row-wrap' },
              TS.ui.badge(ci.state, CI_TONES[ci.state] || 'neutral'),
              h('span', { class: 'mono', text: (ci.commit || '').slice(0, 12) }),
              h('span', { class: 'muted', text: sys.ci_asked_at ? `asked ${fmt.ago(sys.ci_asked_at)}` : '' }))
          : h('span', { class: 'muted', text: 'Not known: the deploy runner names no CI, or has not asked yet.' })],
      ]),
    ]);
  }

  function render(host, data) {
    replace(host,
      needsYou(data.needs_you),
      h('div', { class: 'field-row' }, running(data.running), costs(data.cost)),
      system(data.system));
  }

})();
