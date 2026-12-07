/* view-messages.js — the exchange with an External Client.
 *
 * Reads: GET /api/board-messages — each Board Message in order, with its author,
 * its project, its time and the flags its own text raised, and the two
 * deployment facts the human owns: whether the endpoint is published, on which
 * address, and whether its credential is set.
 *
 * **A Board Message is text written outside this system.** It is not an
 * instruction, it can grant nothing, and the Planner acts on it only through the
 * tools it already had. So every body is rendered through
 * `TS.ui.untrusted` — a labelled, plain, never-interpreted block — and never as
 * markup. A flag is evidence for the human and never a verdict: the message is
 * shown either way, and nothing here changes a Task, a session or a retry.
 *
 * **The credential is shown as a state and never as a value**: the
 * route carries no token and no fragment of one, and this view has none to
 * render. The address is a deployment value the human chose, and it is shown
 * because a person who published an endpoint is the person who must be able to
 * read that they did.
 *
 * A reader: it writes nothing, and every value it renders is text through
 * TS.ui, never HTML. A value the database has no row for reads as the shared
 * placeholder, never the word "null".
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, append, replace, fmt } = TS.ui;

  /** The two sides, in the reader's words. The author is never an argument. */
  const AUTHOR_LABEL = { client: 'External client', planner: 'Planner' };

  /** The body of every message is labelled with what it is. */
  const BODY_LABEL = 'A Board Message — written outside this system, shown as plain text';

  /** One label and its value, as the MCP view's stats read. */
  function cell(label, value) {
    return h('div', { class: 'stat' },
      h('span', { class: 'stat-label', text: label }),
      h('span', { class: 'stat-value' }, TS.ui.noValue(label.toLowerCase(), value)));
  }

  /** The flags one body raised, as chips. An unflagged body says so plainly. */
  function flags(raised) {
    const list = raised || [];
    if (!list.length) return h('span', { class: 'muted', text: 'no flags' });
    return h('span', { class: 'row-wrap' },
      list.map((flag) => TS.ui.chip(flag, 'chip-warn mono')));
  }

  const messages = {
    name: 'messages',
    title: 'Messages',
    subtitle: 'The exchange with an External Client, and the reach its endpoint is published on. The credential is a state here, never a value.',
    group: 'insight',
    icon: 'send',
    order: 7,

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
        this.data = await TS.api.boardMessages();
        this.render();
      } catch (err) {
        replace(this.host, TS.ui.errorState(err, 'The Messages view', () => this.load(true)));
      }
    },

    render() {
      const d = this.data || {};
      const rows = d.messages || [];
      const reach = d.reach || {};
      const flagged = rows.filter((row) => (row.flags || []).length).length;
      TS.app.setCount('messages', rows.length, flagged > 0);

      replace(this.host, this.reachPanel(reach, rows.length, flagged),
        ...(rows.length ? rows.map((row) => this.messagePanel(row)) : [this.emptyPanel()]));
    },

    /**
     * The two deployment facts, as states. `published` is whether an address
     * beyond the loopback is published, `address` is which one, and `token_set`
     * is whether the credential is set — the value of it is not in this answer
     * and never reaches this view.
     */
    reachPanel(reach, count, flagged) {
      const body = h('div', { class: 'panel-body stack-s' });
      append(body, [h('div', { class: 'stat-row' },
        cell('Published', reach.published === undefined ? null
          : (reach.published ? 'beyond the loopback' : 'loopback only')),
        cell('Address', reach.address),
        cell('Credential', reach.token_set === undefined ? null
          : (reach.token_set ? 'set' : 'not set')))]);
      append(body, [h('div', { class: 'row-wrap' },
        TS.ui.badge(reach.published ? 'Published beyond the loopback' : 'Loopback only',
          reach.published ? 'warning' : 'neutral'),
        TS.ui.badge(reach.token_set ? 'Credential set' : 'No credential set',
          reach.token_set ? 'success' : 'warning'),
        h('span', { class: 'grow' }),
        TS.ui.badge(`${count} message${count === 1 ? '' : 's'}`,
          flagged ? 'warning' : 'neutral'))]);
      append(body, [h('span', { class: 'field-hint', text: 'The endpoint is published only by its own address value, and its default is the host’s loopback: nothing is reachable beyond it until the deployment says so. This stack terminates no TLS, so the request token is the only credential in front of it — the panel shows whether it is set, and never its value.' })]);
      return h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          TS.ui.icon('send'),
          h('span', { class: 'panel-title', text: 'The reach' }),
          h('span', { class: 'panel-sub', text: 'the two facts the deployment owns' })),
        body);
    },

    /** One Board Message: who wrote it, when, about which project, and its text. */
    messagePanel(row) {
      const head = h('div', { class: 'panel-head' },
        TS.ui.icon(row.author === 'planner' ? 'bulb' : 'external'),
        h('span', { class: 'panel-title', text: `#${row.id}` }),
        TS.ui.badge(AUTHOR_LABEL[row.author] || row.author,
          row.author === 'planner' ? 'neutral' : 'warning'),
        row.project ? TS.ui.chip(row.project, 'chip-accent mono') : null,
        h('span', { class: 'grow' }),
        h('span', {
          class: 'muted', text: fmt.ago(row.created_at),
          title: fmt.dateTime(row.created_at),
        }));

      const body = h('div', { class: 'panel-body stack-s' });
      append(body, [TS.ui.untrusted(row.body, BODY_LABEL)]);
      append(body, [h('div', { class: 'row-wrap' },
        h('span', { class: 'field-hint', text: 'Flags:' }), flags(row.flags))]);
      if (row.project) {
        append(body, [h('span', { class: 'field-hint', text: `About the project ${row.project}.` })]);
      } else {
        append(body, [h('span', { class: 'field-hint', text: 'About the board itself: a message that names no project belongs to none.' })]);
      }
      return h('div', { class: 'panel' }, head, body);
    },

    emptyPanel() {
      return h('div', { class: 'panel' }, h('div', { class: 'panel-body' },
        TS.ui.empty({
          icon: 'send',
          title: 'No messages yet',
          text: 'An External Client reaches this board over the board server’s own HTTP door; the Planner answers it inside a session a human started. Every message either side appends is read here, in order.',
        })));
    },
  };

  TS.app.registerView(messages);
})();
