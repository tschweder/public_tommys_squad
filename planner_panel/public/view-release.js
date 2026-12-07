/* view-release.js — the release in force, its smoke, and one rollback control.
 *
 * The release exists as the human's command (`agentctl release plan|apply|status|
 * rollback`) and as rows in three append-only stores. A person needs a surface for
 * it: a served route with no surface is a defect rather than a gap.
 *
 * **The panel shows and asks; it never deploys.** The one control files a request
 * the builder answers, and the rollback itself stays `agentctl release rollback`.
 * A control the state does not allow is absent, not disabled, and
 * a release with no smoke reads `not smoked` and never `deployed`.
 *
 * Reads: GET /api/release.
 * Writes: POST /api/release/rollback.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, replace, empty, append } = TS.ui;

  /* The view itself, in the shape `TS.app.registerView` reads: a name and a
   * title the sidebar draws, the group it belongs to and its order inside it.
   * app.js keys a view on `def.name`, and the shell's contract for a view is
   * the one every other view file follows. */
  const release = {
    name: 'release',
    title: 'Release',
    subtitle: 'The release in force, its smoke, and the one control that asks for a rollback.',
    group: 'settings',
    icon: 'layers',
    order: 3,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() {
      render(this.host);
    },
  };

  TS.app.registerView(release);


  /* The four words, plus the two the store can hold, each with its own tone. The
   * vocabulary is the release module's and is only rendered here — never computed: the route
   * answers the state, and this file does not know how one is reached. */
  const TONES = {
    'deployed': 'ok',
    'progressing': 'wait',
    'degraded': 'bad',
    'timeout': 'bad',
    'skipped': 'muted',
    'not smoked': 'muted',
  };

  function stateChip(state) {
    return h('span', { class: 'chip chip-' + (TONES[state] || 'muted'),
                       text: state });
  }

  function manifestRows(release) {
    if (!release) return [];
    const images = Object.keys(release.images || {}).sort();
    return [
      ['Revision', h('span', { class: 'mono', text: release.revision })],
      ['Schema version', h('span', { class: 'mono', text: String(release.schema_version) })],
      ['Config hash', h('span', { class: 'mono', text: release.config_sha256 })],
      ['Recorded', h('span', { class: 'mono',
                               text: release.created_at || TS.ui.noValue('time', null) })],
      ['Images', images.length
        ? h('div', { class: 'stack' }, ...images.map((name) =>
            h('span', { class: 'mono',
                        text: name + '=' + release.images[name] })))
        : TS.ui.noValue('images', null)],
    ];
  }

  function manifestBlock(title, release) {
    if (!release) {
      return h('div', { class: 'section' },
        h('div', { class: 'section-title', text: title }),
        h('div', { class: 'muted', text: 'no release recorded' }));
    }
    return h('div', { class: 'section' },
      h('div', { class: 'section-title' }, title,
        h('span', { class: 'mono muted', text: ' #' + release.id })),
      h('dl', { class: 'key-values' }, ...manifestRows(release).flatMap(
        ([label, value]) => [
          h('dt', { text: label }),
          h('dd', {}, value),
        ])));
  }

  function smokeBlock(smoke) {
    if (!smoke) {
      return h('div', { class: 'section' },
        h('div', { class: 'section-title', text: 'Smoke' }),
        h('div', { class: 'muted', text: 'no release to smoke yet' }));
    }
    const rows = [['State', stateChip(smoke.state)]];
    if (smoke.task_id != null) {
      /* A link to the Task, so a person opens the pull request from the surface
       * they are already on. The link text is the id: never a markup
       * string, and never the word null. */
      rows.push(['Task', h('a', { href: '#task/' + smoke.task_id,
                                  text: 'Task ' + smoke.task_id })]);
    }
    if (smoke.reason) {
      rows.push(['Why', h('span', { text: smoke.reason })]);
    }
    return h('div', { class: 'section' },
      h('div', { class: 'section-title', text: 'Smoke' }),
      h('dl', { class: 'key-values' }, ...rows.flatMap(([label, value]) => [
        h('dt', { text: label }),
        h('dd', {}, value),
      ])));
  }

  /* The rollback control, or nothing at all. `can_rollback` is the route's own
   * answer — false when there is no release before this one — and a control the
   * state does not allow is absent, not disabled. */
  function rollbackControl(state, refresh) {
    if (!state.can_rollback || !state.previous) {
      return null;
    }
    const target = state.previous;
    return h('div', { class: 'section' },
      h('div', { class: 'section-title', text: 'Roll back' }),
      h('button', {
        class: 'button',
        text: 'Roll back to #' + target.id + ' (' + target.revision.slice(0, 12) + ')',
        onclick: async (event) => {
          const button = event.target;
          button.disabled = true;
          try {
            const answer = await TS.api.rollback(target.id);
            TS.ui.toast({
              kind: answer && answer.ok ? 'ok' : 'bad',
              text: answer && answer.ok
                ? 'Rollback requested — the builder answers it, then run ' +
                  '`agentctl release rollback ' + target.id + '`'
                : (answer && answer.error) || 'the request was refused',
            });
          } catch (error) {
            TS.ui.toast({ kind: 'bad', text: String(error.message || error) });
          } finally {
            button.disabled = false;
            refresh();
          }
        },
      }),
      h('div', { class: 'muted text-s', text:
        'The panel files the request; the rollback itself is your command.' }));
  }

  async function render(container) {
    let state;
    async function refresh() {
      try {
        state = await TS.api.release();
      } catch (error) {
        replace(container, empty({
          title: 'The release could not be read',
          text: String(error.message || error),
        }));
        return;
      }
      if (!state || !state.current) {
        replace(container, empty({
          icon: 'layers',
          title: 'No release yet',
          text: 'A release is recorded by `agentctl release apply`. Until then ' +
                'the stack runs whatever the images on disk are.',
        }));
        return;
      }
      const control = rollbackControl(state, refresh);
      replace(container,
        manifestBlock('Release in force', state.current),
        smokeBlock(state.smoke),
        manifestBlock('The one before it', state.previous),
        control);
    }
    await refresh();
  }

})();
