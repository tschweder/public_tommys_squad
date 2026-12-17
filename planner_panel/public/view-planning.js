/* view-planning.js — the Planning tab is the panel's own chat over TPH.
 *
 * Sessions, the conversation streamed as it is written, a tool call as a
 * collapsible card, the Planner's questions as buttons to click, assistant
 * text drawn as plain Markdown elements (never HTML — every text node is set
 * through h()'s `text`), and a project picker that scopes a new session. Every
 * request goes through the panel's own `/tph/` proxy and session (api.js); TPH
 * itself has no login of its own.
 *
 * TPH is the Planner's runtime, so the
 * view has one surface and it is this chat.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt, extLink } = TS.ui;
  /* -------------------------------------------------------------- Markdown */

  // Inline marks, leftmost first: `code`, **strong**, *emphasis* and
  // _emphasis_. An asterisk or underscore with a space inside it is not a mark
  // ("2 * 3 * 4"), and an underscore inside a word is part of a name
  // (some_var_name), so its match carries the character before it.
  const INLINE = /(`[^`\n]+`)|(\*\*[^*\s](?:[^\n]*?[^*\s])??\*\*)|(\*[^*\s](?:[^*\n]*[^*\s])?\*)|(^|[^\w`])(_[^_\s](?:[^_\n]*[^_\s])?_)(?![\w`])/g;

  const INLINE_LIMIT = 8192;

  /**
   * One line of the Planner's prose as text nodes and inline elements: inline
   * code, strong and emphasis. Code is matched first where it starts first, so
   * its content is never parsed; what strong and emphasis enclose is rendered
   * by this same function, on a strictly shorter string. Every character
   * reaches the DOM as a text node or through h()'s `text` — never as markup —
   * and a mark that is not closed stays the characters it is. No links: a
   * reply's URL is text a person reads, not a place the panel sends them.
   */
  function inlineNodes(text) {
    const source = String(text === null || text === undefined ? '' : text);
    // Bounded: a run of prose longer than this is shown as the text it is.
    if (source.length > INLINE_LIMIT) return [source];
    const out = [];
    let last = 0;
    for (const m of source.matchAll(INLINE)) {
      const lead = m[4] || '';
      const start = m.index + lead.length;
      if (start > last) out.push(source.slice(last, start));
      if (m[1]) out.push(h('code', { class: 'doc-inline-code', text: m[1].slice(1, -1) }));
      else if (m[2]) out.push(h('strong', {}, inlineNodes(m[2].slice(2, -2))));
      else out.push(h('em', {}, inlineNodes((m[3] || m[5]).slice(1, -1))));
      last = m.index + m[0].length;
    }
    if (last < source.length) out.push(source.slice(last));
    return out;
  }

  /**
   * A bounded, plain-elements rendering of the Planner's own Markdown text:
   * headings, fenced code, lists and paragraphs, with inline code, strong and
   * emphasis inside the prose (inlineNodes). Every piece of text reaches
   * the DOM as a text node or through h()'s `text` option (textContent), so a
   * "<script>" the model wrote is a string a person reads, never a tag a
   * browser parses.
   * Anything this small subset does not cover is a paragraph of its own text.
   */
  function markdownNodes(text) {
    const lines = String(text === null || text === undefined ? '' : text).split('\n');
    const out = [];
    let i = 0;
    const isHeading = (line) => /^(#{1,6})\s+(.*)$/.exec(line);
    const isFence = (line) => /^```(\S*)\s*$/.exec(line);
    const isBullet = (line) => /^\s*[-*]\s+(.*)$/.exec(line);
    const isOrdered = (line) => /^\s*\d+[.)]\s+(.*)$/.exec(line);
    while (i < lines.length) {
      const line = lines[i];
      const heading = isHeading(line);
      const fence = isFence(line);
      const bullet = isBullet(line);
      const ordered = isOrdered(line);
      if (heading) {
        const level = Math.min(6, heading[1].length);
        out.push(h(`h${level}`, { class: 'planning-md-heading' }, inlineNodes(heading[2])));
        i++;
      } else if (fence) {
        const lang = fence[1];
        const body = [];
        i++;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) {
          body.push(lines[i]);
          i++;
        }
        if (i < lines.length) i++; // the closing fence
        out.push(h('div', { class: 'planning-md-code' },
          lang ? h('span', { class: 'planning-md-code-lang', text: lang }) : null,
          h('pre', {}, h('code', { text: body.join('\n') }))));
      } else if (bullet || ordered) {
        const ordered_ = !!ordered;
        const items = [];
        while (i < lines.length) {
          const m = ordered_ ? isOrdered(lines[i]) : isBullet(lines[i]);
          if (!m) break;
          items.push(m[1]);
          i++;
        }
        out.push(h(ordered_ ? 'ol' : 'ul', { class: 'planning-md-list' },
          items.map((item) => h('li', {}, inlineNodes(item)))));
      } else if (line.trim() === '') {
        i++;
      } else {
        const para = [line];
        i++;
        while (i < lines.length && lines[i].trim() !== ''
               && !isHeading(lines[i]) && !isFence(lines[i])
               && !isBullet(lines[i]) && !isOrdered(lines[i])) {
          para.push(lines[i]);
          i++;
        }
        out.push(h('p', { class: 'planning-md-paragraph' }, inlineNodes(para.join(' '))));
      }
    }
    return out;
  }

  /* -------------------------------------------------------------- the transcript */

  function messageBubble(kind, text) {
    return h('div', { class: `planning-msg planning-msg-${kind}` },
      h('div', { class: 'planning-msg-body', text: text || '' }));
  }

  function assistantBubble(text) {
    return h('div', { class: 'planning-msg planning-msg-assistant' },
      h('div', { class: 'planning-msg-body' }, markdownNodes(text)));
  }

  function noteBubble(kind, text) {
    return h('div', { class: `planning-msg planning-msg-${kind}` },
      icon('info'), h('span', { text: text || '' }));
  }

  /** A message the system wrote and the owner did not type — the first message
   * of a re-plan turn (`agentctl/replan.py`): its event is a `user` one marked
   * `by: "system"`, drawn as a card that says who wrote it, the text as text. */
  function systemCard(payload) {
    const label = payload.action === 're-plan' && payload.task
      ? `Written by the system for your re-plan of Task #${payload.task} \u2014 you did not type it`
      : 'Written by the system \u2014 you did not type it';
    return h('div', { class: 'planning-card planning-card-system' },
      h('div', { class: 'planning-card-label' }, icon('info'), label),
      h('pre', { class: 'code planning-system-text', text: payload.content || '' }));
  }

  /** A pasted attachment: a chip naming it, never the paste itself —
   * the Planner reads the text with `read_attachment(id, offset)`, so the
   * conversation shows a reference and the whole paste stays one event. */
  function attachmentChip(payload) {
    const label = `${payload.id || 'attachment'} · ${payload.chars || 0} characters`;
    return h('div', { class: 'planning-msg planning-msg-attachment' },
      TS.ui.chip(label, 'mono',
        { title: 'The Planner reads this with read_attachment(id, offset)' }));
  }

  /** The two research tools: `web_search` asks one to four queries and
   * `web_read` reads one URL, and both are read by a person later — so the
   * queries and the URLs are shown as text, a URL as a link that opens in a
   * new tab. The link comes from `TS.ui.extLink`, the panel's one external-link
   * helper, so it carries `target="_blank"` and `rel="noopener noreferrer"`
   * like every other link out of the panel. */
  const RESEARCH_TOOLS = new Set(['web_search', 'web_read']);
  /** The tool a Planner ends its turn with: its message is the answer, so it
   * is drawn as the Planner's own bubble and not as a tool card
   * (`agentctl/tph/loop.py`, `REPLY`). */
  const REPLY_TOOL = 'reply';

  function researchArgs(args, subject) {
    const a = args || {};
    if (subject === 'web_search') {
      const queries = Array.isArray(a.queries) ? a.queries : [a.queries];
      for (const query of queries) {
        if (typeof query === 'string' && query.trim()) {
          return h('div', { class: 'planning-card-query' }, icon('search'),
            h('span', { text: query }));
        }
      }
      return h('div', { class: 'muted', text: '(no query)' });
    }
    if (typeof a.url !== 'string' || !a.url.trim()) return h('span', { class: 'muted', text: '(no URL)' });
    return h('div', { class: 'planning-card-url' }, extLink(a.url.trim(), a.url.trim()));
  }

  /** A tool call: a collapsed card named by the tool; opening it shows the
   * arguments and the result, both as text. */
  function toolCard(name, args, result) {
    const resultEl = h('pre', { class: 'code planning-tool-result', text: 'Running…' });
    if (result !== undefined && result !== null) resultEl.textContent = String(result);
    const details = h('details', { class: 'planning-card planning-card-tool' },
      h('summary', { class: 'planning-card-summary' },
        icon('builder'), h('span', { text: name || '(tool)' })),
      h('div', { class: 'planning-card-body' },
        h('div', { class: 'planning-card-sub', text: 'Arguments' }),
        RESEARCH_TOOLS.has(name)
          ? researchArgs(args, name)
          : h('pre', { class: 'code', text: JSON.stringify(args || {}, null, 2) }),
        h('div', { class: 'planning-card-sub', text: 'Result' }),
        resultEl));
    return {
      node: details,
      setResult(text) {
        resultEl.textContent = text || '';
      },
    };
  }

  /** A question: every option as a button, the recommended one first (the
   * Planner's own order), and beneath them a free-text field so the human can
   * answer in their own words when none of the options fits.
   *
   * Clicking an option only *chooses* it — and a choice stays changeable,
   * because the human is thinking through ten questions and a misclick is not
   * an answer. Typing in the text field is a choice too: it is that question's
   * answer, and it clears the option marks (and vice versa — choosing an option
   * clears the text) so a question always has exactly one answer. A typed
   * answer counts only when it has non-whitespace text: a field someone focused
   * and left empty is not an answer. Nothing is posted until the card's own
   * Submit button is pressed, and Submit says how many questions are still
   * unanswered. The card is not locked by a choice, so a re-render (a stream
   * event, a sign-in after the panel's in-memory session ended) cannot leave it
   * half-answered. */
  function questionCard(payload, onAnswer, choices, carried) {
    const questions = (payload.arguments && payload.arguments.questions) || [];
    const chosen = {};
    // Free text per question id, kept apart from `chosen` so choosing an option
    // afterwards does not silently reopen what was typed: one answer per
    // question, whichever kind it is.
    const typed = {};
    const allButtons = [];
    const buttonsOf = new Map();  // question id -> its own option buttons
    // The free-text field per question id, so a choice elsewhere can clear it.
    const fieldsOf = new Map();
    let answered = false;
    let markAnswered = () => {};

    /** What answers a question right now, or undefined: its typed text when it
     * has any non-whitespace, otherwise the option that was chosen. */
    function answerFor(q) {
      const text = (typed[q.id] || '').trim();
      return text || chosen[q.id];
    }

    /** The answer exactly as TPH receives it: one ``question: label`` line per
     * question, in the Planner's own order — the model reads this text. */
    function answerText() {
      return questions
        .map((q) => `${q.question}: ${answerFor(q)}`)
        .join('\n');
    }

    const unansweredNote = h('span', { class: 'planning-question-unanswered muted' });
    // No `title` on this button: a title becomes the button's accessible name,
    // and the panel's own `open_view` finds a sidebar entry by a name regex —
    // a Submit button titled "Choose an answer for every question first" would
    // match the "Choose" prefix of no view but would shadow one that did.
    // What blocks Submit is said beside it, in `unansweredNote`.
    const submit = h('button', {
      class: 'btn btn-sm btn-primary planning-question-submit',
      type: 'button', text: 'Submit answers',
    });
    submit.disabled = true;

    function refresh() {
      const missing = questions.filter((q) => answerFor(q) === undefined);
      submit.disabled = missing.length > 0 || answered;
      unansweredNote.textContent = missing.length
        ? `${missing.length} of ${questions.length} unanswered` : '';
      unansweredNote.hidden = !missing.length;
    }

    const blocks = questions.map((q) => {
      const mine = [];
      buttonsOf.set(q.id, mine);
      const options = (q.options || []).map((opt) => {
        const btn = h('button', {
          class: 'btn btn-sm planning-question-option',
          type: 'button', title: opt.description || null,
          text: opt.label,
          // Read by a screen reader: which option of this question is chosen.
          'aria-pressed': 'false',
        });
        // The button carries the value it stands for, so one function paints
        // whichever is chosen — on a click, and on a rebuild from the carried
        // choices (a click compares to `opt` by reference, so two options with
        // the same label must still mark only the one that was pressed).
        btn.dataset.value = opt.label;
        function paintChosen() {
          for (const b of mine) {
            const on = b.dataset.value === chosen[q.id];
            b.classList.toggle('is-chosen', on);
            b.setAttribute('aria-pressed', on ? 'true' : 'false');
          }
        }
        btn.addEventListener('click', () => {
          if (answered) return;
          // One answer per question: the click replaces whatever was chosen
          // before, and every button of this question stays live so it can be
          // changed again until Submit. Choosing an option is an answer, so it
          // takes the place of anything typed for this question.
          chosen[q.id] = opt.label;
          delete typed[q.id];
          if (carried) delete carried[q.id];
          if (choices) choices[q.id] = opt.label;
          const field = fieldsOf.get(q.id);
          if (field) field.value = '';
          paintChosen();
          refresh();
        });
        mine.push(btn);
        allButtons.push(btn);
        return btn;
      });
      // The free-text answer: the option that never fits. Its value is the
      // question's answer when it has text; the option buttons are the other
      // kind of answer, and choosing one empties this field.
      const field = h('input', {
        class: 'input input-s planning-question-text-answer',
        type: 'text',
        placeholder: options.length ? 'Or type your own answer\u2026' : 'Your answer\u2026',
        'aria-label': `Your own answer: ${q.question}`,
        autocomplete: 'off',
      });
      fieldsOf.set(q.id, field);
      function paintChosen() {
        for (const b of mine) {
          const on = b.dataset.value === chosen[q.id] && !(typed[q.id] || '').trim();
          b.classList.toggle('is-chosen', on);
          b.setAttribute('aria-pressed', on ? 'true' : 'false');
        }
      }
      function paintField() {
        const text = typed[q.id] || '';
        if (field.value !== text) field.value = text;
        field.classList.toggle('is-chosen', Boolean(text.trim()));
      }
      const setTyped = (text) => {
        if (answered) return;
        typed[q.id] = text;
        if (carried) {
          if (text.trim()) carried[q.id] = text;
          else delete carried[q.id];
        }
        // A typed answer replaces a chosen option, exactly as an option
        // replaces typed text: one answer per question.
        if (text.trim()) delete chosen[q.id];
        paintChosen();
        paintField();
        refresh();
      };
      field.addEventListener('input', () => setTyped(field.value));

      if (choices && choices[q.id] !== undefined) chosen[q.id] = choices[q.id];
      if (carried && typeof carried[q.id] === 'string') typed[q.id] = carried[q.id];
      paintChosen();
      paintField();

      return h('div', { class: 'planning-question-item' },
        q.header ? h('div', { class: 'planning-question-header', text: q.header }) : null,
        h('div', { class: 'planning-question-text', text: q.question }),
        options.length ? h('div', { class: 'planning-question-options' }, options) : null,
        h('div', { class: 'planning-question-own' }, field));
    });

    const answeredNote = h('div', { class: 'planning-question-answered muted', hidden: true });
    const node = h('div', { class: 'planning-card planning-card-question' },
      h('div', { class: 'planning-card-label' }, icon('info'), 'Question'),
      ...blocks,
      unansweredNote,
      h('div', { class: 'planning-question-actions' }, submit),
      answeredNote);

    submit.addEventListener('click', () => {
      if (answered || submit.disabled) return;
      const content = answerText();
      // The card shows what was submitted the moment it posts, not only when
      // the `answer` event comes back — the same note the transcript's replay
      // sets, so a reload looks identical to the click.
      markAnswered(content);
      onAnswer(payload.id, content);
    });

    markAnswered = (content) => {
      answered = true;
      // Only now are the choices final: after this card has posted, changing
      // them would disagree with the answer TPH already recorded.
      for (const b of allButtons) b.disabled = true;
      submit.disabled = true;
      unansweredNote.hidden = true;
      answeredNote.hidden = false;
      answeredNote.textContent = `Answered: ${content}`;
    };
    refresh();
    return { node, setAnswered: markAnswered, answerText };
  }

  /** The whole transcript, from the session's own events in order — a tool
   * call and its result, and a question and its answer, each one card.
   *
   * ``choices`` is the view's own map of what the human has chosen on cards
   * not yet submitted, keyed by question-call id and then question id. The
   * transcript is rebuilt on every stream event, so without it a single event
   * from the Planner would wipe answers the human was still working through —
   * the "it resets itself" this map exists to stop. */
  function transcriptNodes(events, onAnswer, choices, typed) {
    const nodes = [];
    const byId = new Map();
    // The `reply` calls whose message was handed to the owner: only their
    // result says so, and only they are drawn as the Planner's answer.
    const delivered = new Set((events || [])
      .filter((ev) => ev.kind === 'tool_result' && ev.payload && ev.payload.delivered === true)
      .map((ev) => ev.payload.id));
    for (const ev of events || []) {
      const p = ev.payload || {};
      if (ev.kind === 'user' && p.by === 'system') {
        nodes.push(systemCard(p));
      } else if (ev.kind === 'user') {
        nodes.push(messageBubble('user', p.content));
      } else if (ev.kind === 'assistant') {
        if (p.content) nodes.push(assistantBubble(p.content));
      } else if (ev.kind === 'notice' || ev.kind === 'error') {
        nodes.push(noteBubble(ev.kind, p.content));
      } else if (ev.kind === 'attachment') {
        nodes.push(attachmentChip(p));
      } else if (ev.kind === 'tool_call' && p.name === REPLY_TOOL
                 && delivered.has(p.id)
                 && p.arguments && typeof p.arguments.message === 'string') {
        // Its result only says the message was handed over: nothing to show.
        nodes.push(assistantBubble(p.arguments.message));
        byId.set(p.id, { setResult() {} });
      } else if (ev.kind === 'tool_call') {
        const card = toolCard(p.name, p.arguments, p.content);
        byId.set(p.id, card);
        nodes.push(card.node);
      } else if (ev.kind === 'tool_result') {
        const card = byId.get(p.id);
        if (card) card.setResult(p.content);
        else nodes.push(noteBubble('notice', p.content));
      } else if (ev.kind === 'question') {
        if (choices && !choices[p.id]) choices[p.id] = {};
        if (typed && !typed[p.id]) typed[p.id] = {};
        const card = questionCard(p, onAnswer, choices && choices[p.id],
                                  typed && typed[p.id]);
        byId.set(p.id, card);
        nodes.push(card.node);
      } else if (ev.kind === 'answer') {
        const card = byId.get(p.id);
        if (card) card.setAnswered(p.content);
      } else if (ev.kind === 'compaction') {
        nodes.push(noteBubble('notice',
          `Earlier messages were summarised (through event ${p.through_seq || '?'}).`));
      }
    }
    return nodes;
  }

  /* -------------------------------------------------------------- the Filed rail */

  /**
   * The Tasks this session filed (`tasks.planner_session`), newest first, each
   * with its title, its paths, its Acceptance Command and three controls:
   * Approve or Release, Edit and Cancel. The list is the route's own
   * (`GET /api/planning/sessions/<id>/tasks`); this view renders it and
   * calls `TS.app.taskAction` for Approve, Release and Cancel, so the rail
   * moves a Task through exactly the human's own function the Board's cards do.
   */
  const RAIL_ACTIONS = ['approve', 'release', 'edit', 'cancel'];
  const RAIL_LOOK = {
    approve: { label: 'Approve', icon: 'shield', kind: 'primary' },
    release: { label: 'Release', icon: 'send', kind: 'primary' },
    edit: { label: 'Edit', icon: 'edit', kind: 'ghost' },
    cancel: { label: 'Cancel', icon: 'ban', kind: 'danger' },
  };

  function pathsLine(label, entries) {
    const paths = (entries || []).flatMap((entry) => entry.paths || []);
    if (!paths.length) return null;
    return h('div', { class: 'planning-rail-line' },
      h('span', { class: 'planning-rail-key', text: label }),
      ...paths.map((path) => TS.ui.chip(path, 'mono')));
  }

  /** What a Replacement ends when it is released: one line, or nothing. */
  function replacesLine(task) {
    const r = task.replaces;
    if (!r) return null;
    return h('div', { class: 'planning-rail-line planning-rail-replaces' },
      h('span', { class: 'planning-rail-key', text: 'Replaces' }),
      TS.ui.taskLink(r.id), h('span', { text: r.title }), TS.ui.stateBadge(r.state, true));
  }

  /** The drafts of a plan: parked, and not approved as they stand now. */
  function planDrafts(filed) {
    return (filed || []).filter((task) =>
      task.state === 'parked' && task.spec && !task.spec.approved);
  }

  /** The Tasks one release would queue: parked and approved. */
  function planReleasable(filed) {
    return (filed || []).filter((task) =>
      task.state === 'parked' && task.spec && task.spec.approved);
  }

  /**
   * How many of the plan's Tasks can run side by side: the widest layer of its
   * Blocking Relations among the Tasks that have not run yet. Said to the owner,
   * who sets the project's concurrency limit; nothing here changes it.
   */
  function planWidth(filed) {
    const open = (filed || []).filter((task) => task.state === 'parked' || task.state === 'queued');
    const byId = new Map(open.map((task) => [task.id, task]));
    const depth = new Map();
    const depthOf = (task, seen) => {
      if (depth.has(task.id)) return depth.get(task.id);
      if (seen.has(task.id)) return 1;
      seen.add(task.id);
      const above = (task.blockers || []).filter((id) => byId.has(id))
        .map((id) => depthOf(byId.get(id), seen));
      const value = 1 + Math.max(0, ...above);
      depth.set(task.id, value);
      return value;
    };
    const layers = new Map();
    for (const task of open) {
      const level = depthOf(task, new Set());
      layers.set(level, (layers.get(level) || 0) + 1);
    }
    return Math.max(0, ...layers.values());
  }

  /** One draft as the plan's approval shows it: everything the hash covers
   * that the owner reads — title, type, body, paths, Acceptance Command — and,
   * for a Task of type `change`, what that type allows, in words. */
  function draftSheet(task) {
    return h('section', { class: 'planning-plan-draft', 'aria-label': `Task ${task.id}` },
      h('p', {}, h('span', { class: 'id', text: `#${task.id}` }), ' ',
        h('b', { text: task.title }), ' ', TS.ui.chip(task.type || 'feature'),
        (task.blockers || []).length
          ? h('span', { class: 'muted', text: ` after ${task.blockers.map((id) => `#${id}`).join(', ')}` })
          : null),
      TS.ui.changeNotice(task.type),
      task.body ? h('pre', { class: 'code', text: task.body }) : null,
      replacesLine(task),
      task.replaces ? h('p', { class: 'muted', text: `Its release ends #${task.replaces.id} \u2014 cancelled, or stopped while it runs \u2014 and the Tasks waiting on #${task.replaces.id} wait on #${task.id} instead. A Task with a pull request refuses it.` }) : null,
      pathsLine('Tests', task.test_paths),
      pathsLine('Implementation', task.impl_paths),
      h('div', { class: 'planning-rail-line' },
        h('span', { class: 'planning-rail-key', text: 'Acceptance' }),
        h('code', { class: 'mono planning-rail-command', text: task.acceptance || '\u2014' })),
      task.review ? h('p', { class: 'muted', text: 'The reviewer runs before the Reporter.' }) : null,
      task.crosscheck ? h('p', { class: 'muted', text: 'The cross-check runs after the implementation is green.' }) : null,
      h('p', { class: 'muted mono', text: `sha256 ${task.spec.sha256}` }));
  }

  /**
   * The plan's one approval. The rail is read again first, so the dialog shows
   * what the queue holds now, and the approval names every draft with the hash
   * of exactly that text: a specification that moved in between, an open
   * question of the Planner or a `protected` Task refuses all of it.
   */
  async function approvePlan(session) {
    let drafts;
    try {
      drafts = planDrafts((await TS.api.planningTasks(session)).tasks);
    } catch (err) {
      TS.ui.toast('error', err.message);
      return;
    }
    if (!drafts.length) {
      TS.ui.toast('error', 'No Task of this plan is a parked draft.');
      return;
    }
    drafts.sort((a, b) => a.id - b.id);
    const ok = await TS.ui.confirm({
      title: `Approve ${drafts.length} specification${drafts.length > 1 ? 's' : ''}?`,
      icon: 'shield',
      body: h('div', { class: 'stack-s planning-plan-sheet' },
        h('p', { class: 'muted', text: 'One approval for the whole plan. Read each specification: the approval names every one with the hash of the text shown here.' }),
        ...drafts.map(draftSheet)),
      confirm: { label: `Approve ${drafts.length === 1 ? 'this specification' : `these ${drafts.length} specifications`}` },
      cancel: 'Not yet',
    });
    if (!ok) return;
    const specs = {};
    for (const task of drafts) specs[String(task.id)] = task.spec.sha256;
    try {
      const answer = await TS.api.planApprove(session, specs);
      TS.ui.toast('success', `${answer.approved.length} specification${answer.approved.length > 1 ? 's' : ''} approved \u2014 the plan can be released now.`);
    } catch (err) {
      const problems = (err.data && err.data.problems) || [err.message];
      TS.ui.toast('error', problems.join(' \u00b7 '));
    }
    TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { action: 'approve' } }));
  }

  /**
   * The owner's go: one action that approves every draft of the plan and
   * releases every parked Task of it, all or nothing. As with the approval, the
   * rail is read again first, the dialog shows every draft the go will approve,
   * and the go names each with the hash of exactly that text. It merges
   * nothing: each pull request waits for the owner, who reads and merges it.
   */
  async function goPlan(session) {
    let filed;
    try {
      filed = (await TS.api.planningTasks(session)).tasks;
    } catch (err) {
      TS.ui.toast('error', err.message);
      return;
    }
    const drafts = planDrafts(filed).sort((a, b) => a.id - b.id);
    const parked = (filed || []).filter((task) => task.state === 'parked');
    if (!parked.length) {
      TS.ui.toast('error', 'No Task of this plan is parked.');
      return;
    }
    // Said as it happens: how many specifications are approved now (the drafts
    // the sheet shows) and how many Tasks are released (every parked one,
    // those approved earlier included).
    const d = drafts.length;
    const n = parked.length;
    const earlier = n - d;
    const specsWord = (k) => `${k} specification${k === 1 ? '' : 's'}`;
    const tasksWord = (k) => `${k} Task${k === 1 ? '' : 's'}`;
    const replacing = parked.filter((task) => task.replaces);
    const ok = await TS.ui.confirm({
      title: d ? `Approve ${specsWord(d)} and release ${tasksWord(n)}?` : `Release ${tasksWord(n)}?`,
      icon: 'send',
      body: h('div', { class: 'stack-s planning-plan-sheet' },
        h('p', { class: 'muted', text: d
          ? `One action for the whole plan: the ${specsWord(d)} below ${d === 1 ? 'is' : 'are'} approved with the hash of the text shown here, and every parked Task of the plan is released \u2014 ${tasksWord(n)}${earlier ? `, ${earlier} of them approved earlier` : ''}. If one part is refused, nothing is approved or released.`
          : `Every specification of this plan is approved already: the go releases its ${tasksWord(n)} and approves nothing.` }),
        h('p', { class: 'muted', text: 'Nothing is merged. Each Task ends in its own pull request, which waits for you to read and merge it; a Task that waits on another starts when that one is merged.' }),
        replacing.length ? h('p', { class: 'muted', text: `${tasksWord(replacing.length)} of the plan replace${replacing.length === 1 ? 's' : ''} another: the go ends ${replacing.map((task) => `#${task.replaces.id}`).join(', ')} \u2014 cancelled, or stopped while running \u2014 and moves the Tasks waiting on ${replacing.length === 1 ? 'it' : 'them'} to the replacement.` }) : null,
        ...drafts.map(draftSheet)),
      confirm: { label: d ? `Approve ${d} and release ${n}` : `Release ${tasksWord(n)}` },
      cancel: 'Not yet',
    });
    if (!ok) return;
    const specs = {};
    for (const task of drafts) specs[String(task.id)] = task.spec.sha256;
    try {
      const answer = await TS.api.planGo(session, specs);
      const a = answer.approved.length;
      const r = answer.released.length;
      TS.ui.toast('success', `${a ? `${specsWord(a)} approved and ` : ''}${tasksWord(r)} released \u2014 each pull request waits for your merge.`);
      const ended = (answer.replaced || []);
      if (ended.length) {
        TS.ui.toast('info', `Replaced: ${ended.map((e) => `#${e.replaced} ${e.outcome === 'stopped' ? 'stops at its next Worker boundary' : e.outcome === 'cancelled' ? 'cancelled' : 'had ended'}`).join(', ')}; the Tasks that waited on ${ended.length === 1 ? 'it' : 'them'} wait on the replacement.`);
      }
    } catch (err) {
      const problems = (err.data && err.data.problems) || [err.message];
      TS.ui.toast('error', problems.join(' \u00b7 '));
    }
    TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { action: 'release' } }));
  }

  /** The plan's one release: every approved parked Task of the session. */
  async function releasePlan(session) {
    try {
      const answer = await TS.api.planRelease(session);
      TS.ui.toast('success', `${answer.released.length} Task${answer.released.length > 1 ? 's' : ''} released \u2014 queued now.`);
    } catch (err) {
      TS.ui.toast('error', err.message);
    }
    TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { action: 'release' } }));
  }

  /** The Tasks a plan's cancel ends, and the ones it leaves to the owner. */
  const PLAN_CANCELLED = ['parked', 'queued', 'failed'];
  const PLAN_STOPPED = ['claimed', 'building'];
  const PLAN_LEFT = ['reviewing', 'needs_rebase'];

  function planOpen(filed) {
    return (filed || []).filter((task) =>
      PLAN_CANCELLED.includes(task.state) || PLAN_STOPPED.includes(task.state));
  }

  /**
   * The owner's end of a plan: one action that cancels every parked, queued or
   * failed Task of it and stops every running one. A Task with a pull request
   * is named and left: it is the owner's to merge or close. The rail is read
   * again first, so the dialog lists what the queue holds now.
   */
  async function cancelPlan(session) {
    let filed;
    try {
      filed = (await TS.api.planningTasks(session)).tasks || [];
    } catch (err) {
      TS.ui.toast('error', err.message);
      return;
    }
    const ids = (states) => filed.filter((task) => states.includes(task.state))
      .sort((a, b) => a.id - b.id).map((task) => `#${task.id}`).join(', ');
    const cancelled = ids(PLAN_CANCELLED);
    const stopped = ids(PLAN_STOPPED);
    const left = ids(PLAN_LEFT);
    if (!cancelled && !stopped) {
      TS.ui.toast('error', 'No Task of this plan runs or waits: there is nothing to end.');
      return;
    }
    // A template literal: a single-quoted `title:` line is what names a view's
    // own heading, and the browser pass reads the first one in the file.
    const ok = await TS.ui.confirm({
      title: `Cancel this plan?`,
      icon: 'ban',
      tone: 'danger',
      body: h('div', { class: 'stack-s' },
        cancelled ? h('p', { text: `Cancelled: ${cancelled}.` }) : null,
        stopped ? h('p', { text: `Stopped at the next Worker boundary: ${stopped}.` }) : null,
        left ? h('p', { class: 'muted', text: `Left to you, with a pull request: ${left}.` }) : null,
        h('p', { class: 'muted', text: 'Done Tasks stay done. Nothing is merged and no pull request is closed.' })),
      confirm: { label: 'Cancel plan', tone: 'danger-solid' },
      cancel: 'Keep it',
    });
    if (!ok) return;
    try {
      const answer = await TS.api.planCancel(session);
      const c = answer.cancelled.length;
      const st = answer.stopped.length;
      TS.ui.toast('success', `Plan cancelled: ${c} Task${c === 1 ? '' : 's'} cancelled, ${st} stopping.${answer.left.length ? ` Left to you: ${answer.left.map((e) => `#${e.task}`).join(', ')}.` : ''}`);
    } catch (err) {
      TS.ui.toast('error', err.message);
    }
    TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { action: 'cancel' } }));
  }

  /**
   * The controls one filed Task offers. As on the Board's card, a parked draft
   * is approved and an approved specification is released, never both: the
   * queue refuses to release a draft, so the rail does not offer it. A Task
   * that is no longer parked is neither approved nor released from here.
   */
  function railActions(task) {
    const parked = task.state === 'parked';
    const approved = !!(task.spec && task.spec.approved);
    return RAIL_ACTIONS.filter((action) =>
      action === 'approve' ? parked && !approved
        : action === 'release' ? parked && approved : true);
  }

  function filedCard(task, { onChanged }) {
    const foot = h('div', { class: 'planning-rail-foot' });
    for (const action of railActions(task)) {
      const look = RAIL_LOOK[action];
      const btn = TS.ui.button(look.label, {
        small: true, kind: look.kind, icon: look.icon,
        onClick: async () => {
          if (action === 'edit') {
            await TS.taskEditor.open(task.id, { onSaved: onChanged });
            return;
          }
          await TS.ui.busy(btn, () => TS.app.taskAction(task, action));
          onChanged();
        },
      });
      foot.appendChild(btn);
    }
    return h('article', {
      class: `planning-rail-card is-${task.state}`,
      'aria-label': `Task ${task.id}: ${task.title}`,
    },
      h('div', { class: 'planning-rail-top' },
        h('span', { class: 'id', text: `#${task.id}` }),
        TS.ui.stateBadge(task.state),
        task.state === 'parked' && task.spec
          ? TS.ui.chip(task.spec.approved ? 'approved' : 'draft') : null,
        h('span', { class: 'planning-rail-title', text: task.title })),
      replacesLine(task),
      pathsLine('Tests', task.test_paths),
      pathsLine('Implementation', task.impl_paths),
      h('div', { class: 'planning-rail-line' },
        h('span', { class: 'planning-rail-key', text: 'Acceptance' }),
        task.acceptance
          ? h('code', { class: 'mono planning-rail-command', text: task.acceptance })
          : h('span', { class: 'muted', text: '\u2014' })),
      task.review ? h('div', { class: 'planning-rail-line' },
        h('span', { class: 'planning-rail-key', text: 'Review' }),
        h('span', { text: 'the reviewer runs before the Reporter' })) : null,
      foot);
  }

  /* ----------------------------------------------------------- Tool Groups */

  // The Tool Groups the owner switches on for one session, in plain words;
  // a group with no entry here is shown by its own name.
  const GROUP_LABELS = {
    research: 'Web research',
    proposals: 'Proposals of skills, Workers and settings',
  };
  const groupLabel = (group) => GROUP_LABELS[group] || group;

  /* -------------------------------------------------------------- the view */

  const planning = {
    name: 'planning',
    title: 'Planning',
    subtitle: 'Talk to the Planner. It creates parked Tasks; only you release them.',
    group: 'work',
    icon: 'planning',
    order: 2,

    init(section) {
      this.sessions = null;
      this.sessionsError = null;
      this.sessionId = null;
      this.events = null;
      this.eventsError = null;
      this.stream = null;
      this.filed = null;
      this.filedError = null;
      // The open session's Tool Groups, as TPH's `GET /sessions/<id>/groups`
      // answers them, or `{ error }` when they could not be read.
      this.groups = null;
      this.groupsBusy = false;
      this.groupsPending = null;
      // What the human has chosen on the current session's question cards and
      // not yet submitted (the transcript is rebuilt on every event, so this
      // is what keeps the choices across a rebuild). Keyed by question-call
      // id and then question id; reset only when a different session opens.
      this.choices = {};
      // The same, for free-text answers: question-call id, then question id,
      // then the text. Kept apart from `choices` because an option and text
      // are two kinds of the one answer, and the card clears the other.
      this.typed = {};

      this.sidebar = h('div', { class: 'planning-sidebar' });
      this.conversation = h('div', { class: 'planning-conversation' });
      this.rail = h('aside', { class: 'planning-rail', 'aria-label': 'Tasks this session filed' });
      this.chatHost = h('div', { class: 'planning-chat' },
        this.sidebar, this.conversation, this.rail);

      const note = h('div', { class: 'planning-note' },
        icon('info'),
        h('span', { class: 'grow' },
          'The Planner files parked Tasks and skill proposals through its board tools. Nothing runs until you release it on the ',
          h('a', { href: '#/board', text: 'Board' }), '.'));

      replace(section, note, this.chatHost);
    },

    show(rest) {
      if (TS.preview) {
        replace(this.conversation, TS.ui.empty({
          icon: 'planning',
          title: 'The Planner chat appears here',
          text: 'The panel\u2019s own chat over TPH. A preview with mock data has no TPH to show.',
        }));
        return;
      }
      this.loadSessions();
      this.follow(rest);
    },

    hide() {
      this.closeStream();
    },

    route(rest) {
      this.follow(rest);
    },

    /** The session the address names — reload and a pasted link land here too. */
    follow(rest) {
      const id = (rest && rest[0]) || null;
      if (id !== this.sessionId || (id && !this.stream)) this.openSession(id);
    },

    closeStream() {
      if (this.retryTimer) {
        clearTimeout(this.retryTimer);
        this.retryTimer = null;
      }
      if (this.stream) {
        this.stream.close();
        this.stream = null;
      }
    },

    /* ---------------------------------------------------------- sessions */

    async loadSessions() {
      this.sessionsError = null;
      this.renderSidebar();
      try {
        const answer = await TS.api.tphSessions();
        this.sessions = answer.sessions || [];
      } catch (err) {
        this.sessions = [];
        this.sessionsError = err;
      }
      this.renderSidebar();
    },

    async newSessionDialog() {
      const projects = TS.app.projects();
      if (!projects.length) {
        TS.ui.toast('warning', 'No projects yet.');
        return;
      }
      const select = h('select', { class: 'select', 'aria-label': 'Project' },
        projects.map((p) => h('option', { value: p.slug, text: p.slug })));
      select.value = TS.app.project() || projects[0].slug;
      const values = await TS.ui.dialog({
        title: 'New planning session',
        icon: 'planning',
        body: h('div', { class: 'field' },
          h('label', { class: 'field-label', text: 'Project' }), select),
        fields: [{ name: 'title', label: 'Title', placeholder: 'What should this session be about?' }],
        confirm: { label: 'Start session' },
      });
      if (!values) return;
      try {
        const res = await TS.api.tphCreateSession(select.value, values.title || 'New session');
        await this.loadSessions();
        TS.app.go(`#/planning/${encodeURIComponent(res.id)}`);
      } catch (err) {
        TS.ui.toast('error', err.message);
      }
    },

    /** Stop the Planner's running turn: it ends at its next step with a
     * notice in the conversation. A session with no turn running answers 409,
     * which is said as it is. */
    async stopTurn() {
      if (!this.sessionId) return;
      try {
        await TS.api.tphStop(this.sessionId);
        TS.ui.toast('success', 'The Planner stops after its current step.');
      } catch (err) {
        TS.ui.toast('error', err.message);
      }
    },

    async archiveSession() {
      if (!this.sessionId) return;
      const id = this.sessionId;
      try {
        await TS.api.tphArchive(id);
        TS.ui.toast('success', 'Session archived.');
      } catch (err) {
        TS.ui.toast('error', err.message);
        return;
      }
      await this.loadSessions();
      if (this.sessionId === id) {
        this.closeStream();
        this.sessionId = null;
        TS.app.go('#/planning');
      }
    },

    /* ---------------------------------------------------- the Tool Groups */

    async loadGroups(id) {
      let answer;
      try {
        answer = await TS.api.tphGroups(id);
      } catch (err) {
        answer = { error: err };
      }
      if (this.sessionId !== id) return;
      this.groups = answer;
      this.renderGroups();
    },

    /** The owner switches one group on or off: TPH takes the whole list. */
    async switchGroup(name, on) {
      const id = this.sessionId;
      const state = this.groups;
      if (!id || !state || state.error || this.groupsBusy) return;
      const current = new Set(state.on || []);
      if (on) current.add(name); else current.delete(name);
      const wanted = (state.switchable || []).filter((group) => current.has(group));
      this.groupsBusy = true;
      // Drawn as asked while TPH answers, so the box the owner clicked does
      // not flip back before the state is read again.
      this.groupsPending = wanted;
      this.renderGroups();
      try {
        await TS.api.tphSetGroups(id, wanted);
        TS.ui.toast('success', wanted.length
          ? `Tools for this session: ${wanted.map(groupLabel).join(' and ')} switched on.`
          : 'Tools for this session: only the default set.');
      } catch (err) {
        TS.ui.toast('error', err.message);
      }
      this.groupsBusy = false;
      this.groupsPending = null;
      if (this.sessionId === id) await this.loadGroups(id);
    },

    renderGroups() {
      const host = this.groupsEl;
      if (!host) return;
      const state = this.groups;
      if (!state) {
        replace(host);
        host.hidden = true;
        return;
      }
      if (state.error) {
        host.hidden = false;
        replace(host, h('span', {
          class: 'muted', text: `The tools of this session could not be read: ${state.error.message}`,
        }));
        return;
      }
      const switchable = state.switchable || [];
      const on = new Set((this.groupsBusy && this.groupsPending) || state.on || []);
      const boxes = switchable.map((group) => h('label', {
        class: 'check planning-group', dataset: { group },
      },
        h('input', {
          type: 'checkbox', checked: on.has(group), disabled: this.groupsBusy,
          dataset: { group },
          on: { change: (ev) => this.switchGroup(group, ev.target.checked) },
        }),
        groupLabel(group)));
      const architecture = state.architecture ? h('span', {
        class: 'muted planning-groups-architecture',
        text: 'The project’s Architecture Model tools are on: the project has the model enabled.',
      }) : null;
      host.hidden = !boxes.length && !architecture;
      replace(host,
        boxes.length ? h('span', { class: 'planning-groups-label', text: 'Tools:' }) : null,
        boxes, architecture);
    },

    sessionListNodes() {
      const visible = (this.sessions || []).filter((s) => !s.archived_at);
      if (!visible.length) {
        return TS.ui.empty({
          icon: 'planning', small: true, title: 'No sessions yet',
          text: 'Start one to talk to the Planner.',
        });
      }
      return h('div', { class: 'planning-session-list' }, visible.map((s) => {
        const item = h('button', {
          class: 'planning-session-item' + (s.id === this.sessionId ? ' is-active' : ''),
          type: 'button',
        },
          h('span', { class: 'planning-session-title', text: s.title || '(untitled)' }),
          h('span', { class: 'planning-session-meta' },
            h('span', { class: 'planning-session-project', text: s.project }),
            h('span', { class: 'planning-session-time', text: fmt.ago(s.created_at) })));
        item.addEventListener('click', () => { TS.app.go(`#/planning/${encodeURIComponent(s.id)}`); });
        return item;
      }));
    },

    renderSidebar() {
      const newBtn = TS.ui.button('New session', {
        kind: 'primary', icon: 'plus', onClick: () => this.newSessionDialog(),
      });
      const body = this.sessionsError
        ? TS.ui.errorState(this.sessionsError, 'The sessions', () => this.loadSessions())
        : this.sessions === null
          ? TS.ui.skeletons('row', 4)
          : this.sessionListNodes();
      replace(this.sidebar, h('div', { class: 'planning-sidebar-head' }, newBtn), body);
    },

    /* ---------------------------------------------------------- one session */

    async openSession(id) {
      this.closeStream();
      if (id !== this.sessionId) { this.choices = {}; this.typed = {}; }
      this.sessionId = id;
      this.events = null;
      this.eventsError = null;
      this.filed = null;
      this.filedError = null;
      this.groups = null;
      this.groupsBusy = false;
      this.groupsPending = null;
      this.renderConversation();
      this.renderSidebar();
      this.renderRail();
      if (!id) return;

      // The rail is the panel's own route and the conversation is TPH's; the
      // two are read separately so a session the panel knows and TPH does not
      // still shows what it filed.
      this.loadFiled(id);
      this.loadGroups(id);

      let answer;
      try {
        answer = await TS.api.tphEvents(id);
      } catch (err) {
        if (this.sessionId !== id) return;
        this.eventsError = err;
        this.renderConversation();
        return;
      }
      if (this.sessionId !== id) return;
      this.events = answer.events || [];
      this.renderMessages();
      this.followEvents(id);
    },

    /** The session's stream, re-opened from the last event this view holds.
     *
     * TPH's stream ends by itself at ``STREAM_MAX_S`` and the proxy can drop
     * it, so a long-idle tab used to stop hearing the Planner entirely — an
     * answer the human had just submitted never came back, and the only way
     * on was a reload. Each close re-opens it ``after`` the last seq, with the
     * same backoff a browser applies to an EventSource, and the carried
     * choices are untouched because they live on the view, not the DOM. */
    followEvents(id) {
      this.closeStream();
      let retries = 0;
      let opened = false;
      const open = () => {
        if (this.sessionId !== id) return;
        // One stream per session: the stream this open() replaces is closed
        // before the next one is made, so a retry or a re-render cannot leave
        // two EventSources reading the same session.
        this.closeStream();
        const events = this.events || [];
        const lastSeq = events.length ? events[events.length - 1].seq : 0;
        opened = false;
        const stream = TS.api.tphStream(id, lastSeq, {
          onEvent: (ev) => {
            if (this.sessionId !== id) return;
            if (!this.events.some((e) => e.seq === ev.seq)) this.events.push(ev);
            this.renderMessages();
            // A `create_task` call files a Task: the rail is the panel's own
            // read of what this session filed, so it re-reads when the
            // Planner's tool has run rather than guessing from the event.
            if (ev.kind === 'tool_result') this.loadFiled(id);
          },
          onState: (state) => {
            if (this.sessionId !== id) return;
            if (state === 'live') {
              // Only an opened stream resets the backoff; one that never opens
              // (the proxy is down) keeps backing off instead of spinning.
              opened = true;
              retries = 0;
              return;
            }
            // api.js reports "connecting" synchronously, inside
            // TS.api.tphStream, before this open() has even stored its handle:
            // it is the state a stream is *made* in, not a failure. A retry
            // armed from it would open a second stream every two seconds and
            // tear the healthy one down.
            if (state === 'connecting') return;
            // "down" (and the panel's own refusals) mean this stream is
            // finished: TPH ended it at its own ceiling, the proxy dropped it,
            // or the panel's session is gone. Only this stream is closed here,
            // never through `closeStream` — that would also cancel the retry
            // being scheduled just below.
            stream.close();
            if (!opened) retries += 1;
            const wait = Math.min(30_000, 1000 * 2 ** Math.min(retries, 5));
            this.retryTimer = setTimeout(open, wait);
          },
        });
        this.stream = stream;
      };
      open();
    },

    /* ---------------------------------------------------------- the rail */

    async loadFiled(id) {
      try {
        const answer = await TS.api.planningTasks(id);
        if (this.sessionId !== id) return;
        this.filed = answer.tasks || [];
        this.filedError = null;
      } catch (err) {
        if (this.sessionId !== id) return;
        this.filed = [];
        this.filedError = err;
      }
      this.renderRail();
    },

    renderRail() {
      if (!this.rail) return;
      if (!this.sessionId) {
        replace(this.rail, h('div', { class: 'planning-rail-head' },
          h('span', { class: 'planning-rail-heading', text: 'Filed' })),
          h('p', { class: 'muted planning-rail-empty',
                   text: 'Open a session to see the Tasks it filed.' }));
        return;
      }
      const head = h('div', { class: 'planning-rail-head' },
        h('span', { class: 'planning-rail-heading', text: 'Filed' }),
        this.filed ? h('span', { class: 'planning-rail-count',
                                 text: String(this.filed.length) }) : null,
        TS.ui.button('Refresh', {
          small: true, kind: 'ghost', icon: 'refresh',
          onClick: () => this.loadFiled(this.sessionId),
        }));
      // The plan's actions, offered only when they can work. Go — approve and
      // release in one action — whenever a Task of the plan is parked; beside
      // it the two single steps: an approval while a draft is parked, a release
      // once none is left.
      const drafts = planDrafts(this.filed);
      const releasable = planReleasable(this.filed);
      const session = this.sessionId;
      const reload = () => this.loadFiled(session);
      let planBar = null;
      // The plan's end: offered while a Task of it runs or waits.
      const open = planOpen(this.filed);
      const cancelBtn = open.length ? TS.ui.button(`Cancel plan (${open.length})`, {
        small: true, kind: 'danger', icon: 'ban',
        onClick: async () => { await TS.ui.busy(cancelBtn, () => cancelPlan(session)); reload(); },
      }) : null;
      if (drafts.length || releasable.length) {
        const parked = drafts.length + releasable.length;
        const goBtn = TS.ui.button(`Go (${parked})`, {
          small: true, kind: 'primary', icon: 'send',
          onClick: async () => { await TS.ui.busy(goBtn, () => goPlan(session)); reload(); },
        });
        const approveBtn = drafts.length ? TS.ui.button(`Approve all (${drafts.length})`, {
          small: true, kind: 'ghost', icon: 'shield',
          onClick: async () => { await TS.ui.busy(approveBtn, () => approvePlan(session)); reload(); },
        }) : null;
        const releaseBtn = !drafts.length ? TS.ui.button(`Release all (${releasable.length})`, {
          small: true, kind: 'ghost', icon: 'send',
          onClick: async () => { await TS.ui.busy(releaseBtn, () => releasePlan(session)); reload(); },
        }) : null;
        const width = planWidth(this.filed);
        planBar = h('div', { class: 'planning-rail-plan' },
          h('span', { class: 'planning-rail-key', text: 'Plan' }), goBtn, approveBtn, releaseBtn,
          cancelBtn,
          width > 1 ? h('span', { class: 'muted planning-rail-width',
            text: `Up to ${width} of these Tasks do not wait on each other \u2014 the project's concurrency limit decides how many run at once.` }) : null);
      } else if (cancelBtn) {
        planBar = h('div', { class: 'planning-rail-plan' },
          h('span', { class: 'planning-rail-key', text: 'Plan' }), cancelBtn);
      }
      let body;
      if (this.filedError) {
        body = TS.ui.errorState(this.filedError, 'The filed Tasks',
                                () => this.loadFiled(this.sessionId));
      } else if (this.filed === null) {
        body = TS.ui.skeletons('row', 3);
      } else if (!this.filed.length) {
        body = TS.ui.empty({
          icon: 'board', small: true, title: 'Nothing filed yet',
          text: 'When the Planner files a Task, it appears here \u2014 parked, until you release it.',
        });
      } else {
        body = h('div', { class: 'planning-rail-list' },
          this.filed.map((task) => filedCard(task, {
            onChanged: () => this.loadFiled(this.sessionId),
          })));
      }
      replace(this.rail, head, planBar, body);
    },

    async sendMessage() {
      const text = (this.composeInput.value || '').trim();
      if (!text || !this.sessionId) return;
      try {
        await TS.api.tphSendMessage(this.sessionId, text);
        // The text stays in the box until TPH has the message: a refusal (a
        // turn already running is a 409) or a queued request must not leave
        // the human with an empty field and no bubble. Text typed
        // while the request was in flight is not thrown away either.
        if (this.composeInput.value.trim() === text) this.composeInput.value = '';
      } catch (err) {
        TS.ui.toast('error', err.message);
      }
    },

    async answerQuestion(id, content) {
      if (!this.sessionId) return;
      try {
        await TS.api.tphAnswer(this.sessionId, id, content);
        // Submitted: the answer is TPH's event now. The card has already
        // marked itself answered, and the read that follows (the stream's own
        // event, or the reload's replay) rebuilds it from the `answer` row.
        this.renderMessages();
      } catch (err) {
        // A refused answer — a turn already running answers 409 — leaves the
        // card as it was: the choices stay carried and are still changeable.
        TS.ui.toast('error', err.message);
        this.renderMessages();
      }
    },

    /** The head and the compose box, rebuilt once per session; the messages
     * area is a stable node (`this.messagesEl`) so a new event never steals
     * the compose box's focus. */
    renderConversation() {
      if (!this.sessionId) {
        // Nothing to file: the rail says so beside the empty conversation.
        this.renderRail();
        replace(this.conversation, TS.ui.empty({
          icon: 'planning', title: 'No session open',
          text: 'Pick one from the list, or start a new one.',
        }));
        return;
      }
      if (this.eventsError) {
        replace(this.conversation, TS.ui.errorState(
          this.eventsError, 'The session', () => this.openSession(this.sessionId)));
        return;
      }
      const session = (this.sessions || []).find((s) => s.id === this.sessionId);
      const head = h('div', { class: 'planning-conv-head' },
        h('span', { class: 'planning-conv-title', text: (session && session.title) || 'Session' }),
        h('span', { class: 'grow' }),
        TS.ui.button('Stop', {
          small: true, kind: 'ghost',
          title: 'Stop the Planner\'s running turn after its current step',
          onClick: () => this.stopTurn(),
        }),
        TS.ui.button('Archive', {
          small: true, kind: 'ghost', icon: 'x',
          onClick: () => this.archiveSession(),
        }));
      this.groupsEl = h('div', {
        class: 'planning-groups', id: 'planning-groups',
        role: 'group', 'aria-label': 'Tools for this session',
      });
      this.renderGroups();
      this.messagesEl = h('div', { class: 'planning-messages' },
        this.events === null ? TS.ui.skeletons('row', 3) : null);
      this.composeInput = h('input', {
        class: 'input', type: 'text', placeholder: 'Message the Planner\u2026',
        'aria-label': 'Message the Planner',
      });
      const compose = h('form', { class: 'planning-compose' },
        this.composeInput, TS.ui.button('Send', { kind: 'primary', icon: 'send', type: 'submit' }));
      compose.addEventListener('submit', (e) => { e.preventDefault(); this.sendMessage(); });
      replace(this.conversation, head, this.groupsEl, this.messagesEl, compose);
    },

    renderMessages() {
      if (!this.messagesEl) return;
      replace(this.messagesEl,
        transcriptNodes(this.events, (id, content) => this.answerQuestion(id, content),
                        this.choices, this.typed));
      this.messagesEl.scrollTop = this.messagesEl.scrollHeight;
    },
  };

  // The research card, reachable by a test that checks the link it
  // draws without a Planner turn behind it — the same function the transcript
  // calls for a tool call.
  TS.planningCard = (name, args, result) => toolCard(name, args, result).node;
  // The question card, likewise reachable by a test that presses its buttons
  // without a scripted Planner turn behind them. It returns the card itself —
  // `.node`, `.setAnswered(...)` and `.answerText()` — the same object the
  // transcript holds, so a test can re-render the way the transcript does;
  // ``onAnswer`` receives ``(callId, content)`` exactly as the transcript's
  // callback does, and ``choices`` is the map a re-render carries.
  TS.planningQuestionCard = (payload, onAnswer, choices, typed) =>
    questionCard(payload, onAnswer, choices, typed);
  // The transcript itself, from a list of session events, so a test can show
  // which `reply` is drawn as the Planner's answer without a turn behind it.
  TS.planningTranscript = (events) => transcriptNodes(events, () => {}, {}, {});
  TS.app.registerView(planning);
})();
