/* view-docs.js — stale documentation of an opted-in Target Project.
 *
 * Reads: GET /api/docs/units?project=. Writes: POST /api/docs/refresh {project, units},
 * which creates one parked docs Task; it runs only after the human releases it.
 *
 * The Architecture section: GET /api/projects/<slug>/architecture, the
 * latest Architecture Snapshot the Scheduler recorded, with its status, errors,
 * counts and the model rendered by the panel as Mermaid text. The
 * view asks the sealed structurizr service for nothing — the Mermaid comes from
 * the snapshot's own stored graph.
 *
 * The Code graph section beside it: GET /api/projects/<slug>/codegraph,
 * the latest Code-Graph Snapshot's own facts. The two sections are two models and
 * each says which it is: the architecture model is written by the
 * human, the code graph is computed. Neither is derived from the other, the view
 * asks no service for either, and every value is set as text.
 *
 * The Decision Record section above them: GET /api/projects/<slug>/decisions,
 * the record the builder read at the default branch's head — its commit, its
 * entries with their links, the links that name no file and the files it should
 * link and does not — and the Planner's proposals with their pull requests.
 * Read-only: an entry gets in by the human's merge in the forge.
 *
 * The view draws that same graph: the answer's `diagram` is the panel's own layout,
 * built here as SVG nodes whose every text is a text node, never markup.
 *
 * It draws the code graph the same way: the codegraph answer's `diagram` is the
 * route's layout of the snapshot's stored graph — a stack per source file, a row
 * per declaration, a numbered curve per import or call — and every path and name
 * in it, which a Worker's repository chose, is set with `textContent`.
 *
 * The reader: the unit a person opens, read as the blocks
 * the server computed, under its own headings, with the links between units and the
 * units that link back, and a search box whose results open the unit. The unit is
 * in the address — `#/docs/<slug>/<path>` — so a reload, a pasted link and the
 * browser's back button land on the same unit. Every text is set as text, and the
 * units table is the one it had: its columns, its selection and its Refresh are
 * untouched, and only its path is now a link to the unit it names.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const docs = {
    name: 'docs',
    title: 'Docs',
    subtitle: 'Documentation units of the project. A code Task flags what it made stale; a docs Task makes it fresh.',
    group: 'review',
    icon: 'docs',
    order: 2,

    data: null,
    architecture: null,
    codegraph: null,
    decisions: null,
    filter: 'all',
    selected: new Set(),
    // The reader's own state — the unit the address names, its answer and
    // whatever the search last found. `followingAddress` says why the selected
    // project changed, so an address that names its own project does not close
    // the unit it also names.
    unit: null,
    page: null,
    readerError: null,
    query: '',
    results: null,
    searching: false,
    searchError: null,
    followingAddress: false,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show(rest) {
      this.load(true);
      this.follow(rest);
    },

    /** The address changed while this view is on screen: follow it. */
    route(rest) {
      this.follow(rest);
    },

    project() {
      this.data = null;
      this.architecture = null;
      this.codegraph = null;
      this.decisions = null;
      this.selected = new Set();
      if (!this.followingAddress) {
        // The human changed the project: the unit that was open belongs to the
        // old one, and an address that still names it would lie. replaceState
        // fires no hashchange, so this cannot loop back into route().
        this.unit = null;
        this.page = null;
        this.readerError = null;
        this.results = null;
        if (/^#\/docs\//.test(location.hash)) history.replaceState(null, '', '#/docs');
      }
      this.load(true);
    },

    /* -------------------------------------------------------------- the reader */

    /**
     * Follow the address. The unit is one encoded path segment after the project's
     * slug, so a slash inside it stays a path and not a separator, and the shell's
     * own project selector follows an address that names a different project.
     */
    follow(rest) {
      const parts = rest || [];
      const slug = parts[0] || '';
      const path = parts.length > 1 ? parts.slice(1).join('/') : '';
      if (slug && slug !== TS.app.project()
          && TS.app.projects().some((p) => p.slug === slug)) {
        this.followingAddress = true;
        try { TS.app.selectProject(slug); } finally { this.followingAddress = false; }
      }
      if (!path) {
        this.unit = null;
        this.page = null;
        this.readerError = null;
        this.results = null;
        this.render();
        return;
      }
      this.loadPage(path);
    },

    /** The address of one unit: what every link in the reader points at. */
    href(path) {
      return `#/docs/${encodeURIComponent(TS.app.project() || '')}/${encodeURIComponent(path)}`;
    },

    /** One unit's page, or the sentence saying why it could not be read. */
    async loadPage(path) {
      const slug = TS.app.project();
      const asked = `${slug}\n${path}`;
      this.unit = path;
      this.page = null;
      this.readerError = null;
      this.results = null;
      this.render();
      try {
        const page = await TS.api.docPage(slug, path);
        if (`${TS.app.project()}\n${this.unit}` !== asked) return;   // superseded
        this.page = page;
      } catch (err) {
        if (`${TS.app.project()}\n${this.unit}` !== asked) return;
        this.readerError = err.noRoute
          ? `The reader is not available in this build.` : err.message;
      }
      this.render();
    },

    /** The search over one project, submitted rather than typed at. */
    async searchNow() {
      const slug = TS.app.project();
      const q = (this.query || '').trim();
      if (!slug || !q) {
        this.results = null;
        this.searchError = null;
        this.render();
        return;
      }
      const asked = `${slug}\n${q}`;
      this.searching = true;
      this.searchError = null;
      this.render();
      try {
        const answer = await TS.api.docSearch(slug, q, 20);
        if (`${TS.app.project()}\n${this.query.trim()}` !== asked) return;
        this.results = answer.results || [];
      } catch (err) {
        if (`${TS.app.project()}\n${this.query.trim()}` !== asked) return;
        this.results = null;
        this.searchError = err.noRoute
          ? `The search is not available in this build.` : err.message;
      }
      this.searching = false;
      this.render();
    },

    /** The reader: the search box, then the unit it is showing. */
    readerSection(slug) {
      const body = h('div', { class: 'panel-body' });
      append(body, [this.searchBox(slug)]);

      if (this.readerError) {
        append(body, [TS.ui.notice('warning', null, this.readerError, 'alert')]);
      } else if (this.unit) {
        append(body, [this.unitView(slug)]);
      } else {
        append(body, [TS.ui.empty({
          small: true,
          icon: 'docs',
          title: 'Read a unit',
          text: 'Open one from the list above, follow a link inside another unit, or search this project. What is shown is what the Scheduler recorded: the panel cannot change it.',
        })]);
      }

      return h('div', { class: 'panel doc-reader' },
        h('div', { class: 'panel-head' },
          icon('docs'),
          h('span', { class: 'panel-title', text: 'Reader' }),
          h('span', { class: 'panel-sub', text: this.unit || 'the unit the Scheduler recorded' })),
        body);
    },

    searchBox(slug) {
      const input = h('input', {
        type: 'search',
        class: 'input doc-search-input',
        id: 'doc-search',
        placeholder: 'Search this project’s units',
        'aria-label': 'Search the documentation of this project',
        value: this.query || '',
      });
      input.addEventListener('input', () => { this.query = input.value; });
      input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') { event.preventDefault(); this.searchNow(); }
      });
      this.searchInput = input;
      const form = h('form', {
        class: 'doc-search',
        on: { submit: (event) => { event.preventDefault(); this.searchNow(); } },
      }, input, TS.ui.button('Search', {
        small: true, kind: 'primary', icon: 'search', type: 'submit',
      }));

      const nodes = [form];
      if (this.searching) nodes.push(h('div', { class: 'muted', text: 'Searching…' }));
      if (this.searchError) nodes.push(TS.ui.notice('warning', null, this.searchError, 'alert'));
      if (this.results) nodes.push(this.resultsList(slug));
      return h('div', { class: 'stack-s doc-search-box' }, nodes);
    },

    resultsList(slug) {
      if (!this.results.length) {
        return TS.ui.empty({
          small: true,
          icon: 'search',
          title: 'Nothing found',
          text: `No unit of ${slug} carries “${this.query}”.`,
        });
      }
      return h('div', { class: 'stack-s doc-results' },
        h('div', { class: 'muted', text: fmt.plural(this.results.length, 'unit') }),
        ...this.results.map((result) => h('a', {
          class: 'doc-result',
          href: this.href(result.path),
        },
          h('span', { class: 'doc-result-title', text: result.title }),
          h('span', { class: 'doc-result-meta', text: result.matched === 'title' ? 'title' : 'text' }),
          h('span', { class: 'doc-result-snippet', text: result.snippet }))));
    },

    unitView(slug) {
      const p = this.page;
      if (!p) return h('div', { class: 'muted', text: 'Reading the unit…' });

      const nodes = [h('div', { class: 'row-wrap doc-unit-head' },
        h('span', { class: 'doc-unit-title', text: p.title }),
        p.status === 'stale'
          ? TS.ui.badge('Stale', 'warning')
          : TS.ui.badge('Fresh', 'success'),
        p.truncated ? TS.ui.badge('Cut at the recording limit', 'warning') : null,
        h('span', { class: 'grow' }),
        h('span', { class: 'mono muted', text: p.path }))];

      if (!p.blocks.length) {
        // A unit the Queue holds no text for is unrecorded, not empty.
        nodes.push(TS.ui.notice('neutral', null,
          'The Queue holds no text for this unit yet: the next Task that reads it records what it says, and it can be read here then.',
          'info'));
      } else {
        const links = new Map((p.links || []).map((link) => [link.target, link]));
        const headings = [];
        // The blocks first: drawing them is what collects the headings the table
        // of contents is built from.
        const blocks = this.blockNodes(p.blocks, links, headings);
        nodes.push(h('div', { class: 'doc-layout' },
          this.toc(headings),
          h('div', { class: 'doc-blocks' }, blocks)));
      }

      const notes = [];
      if ((p.backlinks || []).length) {
        notes.push(h('div', { class: 'doc-note' },
          h('span', { class: 'doc-note-title', text: p.backlinks.length === 1
            ? '1 unit links here' : `${p.backlinks.length} units link here` }),
          h('ul', {}, p.backlinks.map((back) => h('li', {},
            h('a', { class: 'doc-link', href: this.href(back.path), text: back.title }))))));
      }
      const inert = (p.links || []).filter((link) => !link.exists);
      if (inert.length) {
        notes.push(h('div', { class: 'doc-note' },
          h('span', { class: 'doc-note-title', text: inert.length === 1
            ? '1 link names no unit here' : `${inert.length} links name no unit here` }),
          h('ul', {}, inert.map((link) => h('li', {},
            h('span', { class: 'doc-link-inert', title: link.target, text: link.target }))))));
      }
      if (notes.length) nodes.push(h('div', { class: 'doc-notes' }, notes));
      return h('div', { class: 'stack-s doc-unit' }, nodes);
    },

    /**
     * One block as DOM. Every text is set as text (ui.js's rule): a heading's text,
     * a paragraph's spans, an item, a code body, a cell — never markup, whatever a
     * Worker wrote into the unit.
     */
    blockNodes(blocks, links, headings) {
      const out = [];
      for (const block of blocks) {
        if (block.kind === 'heading') {
          const level = Math.min(6, 2 + Number(block.level || 1));
          const node = h(`h${level}`, {
            class: 'doc-heading', id: `doc-heading-${block.id}`, text: block.text,
          });
          headings.push({ text: block.text, level: block.level, node });
          out.push(node);
        } else if (block.kind === 'paragraph') {
          out.push(h('p', { class: 'doc-paragraph' }, this.spanNodes(block.spans, links)));
        } else if (block.kind === 'list') {
          out.push(h(block.ordered ? 'ol' : 'ul', { class: 'doc-list' },
            (block.items || []).map((item) => h('li', {}, this.spanNodes(item, links)))));
        } else if (block.kind === 'code') {
          out.push(h('div', { class: 'doc-code' },
            block.language ? h('span', { class: 'doc-code-lang', text: block.language }) : null,
            h('pre', {}, h('code', { text: block.text }))));
        } else if (block.kind === 'quote') {
          out.push(h('blockquote', { class: 'doc-quote' },
            this.blockNodes(block.blocks || [], links, headings)));
        } else if (block.kind === 'table') {
          out.push(h('div', { class: 'table-wrap doc-table' }, h('table', { class: 'table' },
            h('thead', {}, h('tr', {}, (block.head || []).map(
              (cell) => h('th', {}, this.spanNodes(cell, links))))),
            h('tbody', {}, (block.rows || []).map((row) => h('tr', {}, row.map(
              (cell) => h('td', {}, this.spanNodes(cell, links)))))))));
        } else if (block.kind === 'rule') {
          out.push(h('hr', { class: 'doc-rule' }));
        } else {
          out.push(h('p', { class: 'doc-paragraph', text: block.text || '' }));
        }
      }
      return out;
    },

    spanNodes(spans, links) {
      const out = [];
      for (const span of spans || []) {
        if (span.kind === 'code') out.push(h('code', { class: 'doc-inline-code', text: span.text }));
        else if (span.kind === 'strong') out.push(h('strong', { text: span.text }));
        else if (span.kind === 'emphasis') out.push(h('em', { text: span.text }));
        else if (span.kind === 'link') {
          const resolved = links.get(span.target);
          if (resolved && resolved.exists) {
            out.push(h('a', {
              class: 'doc-link', href: this.href(resolved.path), title: resolved.path,
              text: span.text || resolved.title,
            }));
          } else {
            // A target that is not a unit of this project is the text it is: the
            // panel does not send a reader somewhere it cannot vouch for.
            out.push(h('span', { class: 'doc-link-inert', title: span.target, text: span.text }));
          }
        } else {
          out.push(document.createTextNode(String(span.text === undefined ? '' : span.text)));
        }
      }
      return out;
    },

    /**
     * The headings of the unit. They are buttons rather than anchors because a bare
     * `#id` href is read by the panel's own router as a view name and would send
     * the reader to the board; this scrolls the unit instead of navigating.
     */
    toc(headings) {
      const nav = h('nav', { class: 'doc-toc', 'aria-label': 'In this unit' },
        h('span', { class: 'doc-note-title', text: 'In this unit' }));
      if (!headings.length) {
        append(nav, [h('span', { class: 'muted', text: '—' })]);
        return nav;
      }
      append(nav, [h('ul', { class: 'doc-toc-list' }, headings.map((heading) => h('li', {
        class: `doc-toc-item doc-toc-level-${Number(heading.level) || 1}`,
      }, h('button', {
        class: 'doc-toc-link',
        type: 'button',
        on: { click: () => heading.node.scrollIntoView({ block: 'start', behavior: 'smooth' }) },
      }, heading.text))))]);
      return nav;
    },

    async load(skeleton) {
      const slug = TS.app.requireProject(this.host);
      if (!slug) return;
      if (skeleton) replace(this.host, TS.ui.skeletons('row', 6));
      try {
        const [data, architecture, codegraph, decisions] = await Promise.all([
          TS.api.docUnits(slug),
          this.architectureAnswer(slug),
          this.codeGraphAnswer(slug),
          this.decisionsAnswer(slug),
        ]);
        if (TS.app.project() !== slug) return;
        this.data = data;
        this.architecture = architecture;
        this.codegraph = codegraph;
        this.decisions = decisions;
        const known = new Set((data.units || []).map((u) => u.path));
        for (const p of [...this.selected]) if (!known.has(p)) this.selected.delete(p);
        this.render();
      } catch (err) {
        replace(this.host, TS.ui.errorState(err, 'The documentation view', () => this.load(true)));
      }
    },

    /**
     * The Architecture section's own answer, or a sentence saying why it
     * has none. It is a second read on the same tab, so a failure here must not
     * blank the units — the section renders the failure instead.
     */
    async architectureAnswer(slug) {
      try {
        return await TS.api.architecture(slug);
      } catch (err) {
        return { error: err.noRoute ? `Architecture is not available in this build.` : err.message };
      }
    },

    /**
     * The Code graph section's own answer, or a sentence saying why it
     * has none — a third read on the same tab, which must not blank the other two.
     */
    async codeGraphAnswer(slug) {
      try {
        return await TS.api.codegraph(slug);
      } catch (err) {
        return { error: err.noRoute ? `The code graph is not available in this build.` : err.message };
      }
    },

    /**
     * The Decision Record section's own answer, or a sentence saying why it
     * has none — a fourth read on the same tab, which must not blank the others.
     */
    async decisionsAnswer(slug) {
      try {
        return await TS.api.decisions(slug);
      } catch (err) {
        return { error: err.noRoute ? `The Decision Record is not available in this build.` : err.message };
      }
    },

    render() {
      const d = this.data;
      const slug = TS.app.project();
      if (!d) {
        // The units have not arrived yet, and the reader may already have one to
        // draw: the unit a person opened is loaded by its own request, which can
        // answer first. A render that waited for the list would leave that unit
        // blank — and reading `d.enabled` here would throw.
        replace(this.host, this.readerSection(slug));
        return;
      }
      if (!d.enabled) {
        TS.app.setCount('docs', 0);
        replace(this.host, h('div', { class: 'panel' }, h('div', { class: 'panel-body' },
          TS.ui.empty({
            icon: 'docs',
            title: `${slug} does not keep documentation`,
            text: 'Nothing is written into a Target Project’s repository until its project file opts in. Add this to its project file, then restart bootstrap:',
            action: h('pre', { class: 'code yaml-snippet', text: `# config/projects/${slug}.yaml\ndocs:\n  enabled: true\n  directory: docs` }),
          }))),
          this.decisionsSection(slug),
          this.architectureSection(slug),
          this.codeGraphSection(slug));
        return;
      }
      const units = d.units || [];
      const stale = units.filter((u) => u.status === 'stale');
      TS.app.setCount('docs', stale.length, false);

      const shown = units.filter((u) => this.filter === 'all' || u.status === this.filter)
        .sort((a, b) => (a.status === 'stale' ? 0 : 1) - (b.status === 'stale' ? 0 : 1) || a.path.localeCompare(b.path));

      const seg = TS.ui.segmented([
        { value: 'all', label: 'All', count: units.length },
        { value: 'stale', label: 'Stale', count: stale.length },
        { value: 'fresh', label: 'Fresh', count: units.length - stale.length },
      ], this.filter, (v) => { this.filter = v; this.render(); }, { small: true, label: 'Show' });

      const selectStale = TS.ui.button('Select every stale unit', {
        small: true, icon: 'check', disabled: !stale.length,
        onClick: () => { for (const u of stale) this.selected.add(u.path); this.render(); },
      });

      const summary = h('div', { class: 'stat-row' },
        stat('Units', String(units.length)),
        stat('Stale', String(stale.length)),
        stat('Directory', d.directory || 'docs'));

      const bulk = this.selected.size ? h('div', { class: 'bulkbar' },
        icon('check'),
        h('span', { text: `${fmt.plural(this.selected.size, 'unit')} selected` }),
        h('span', { class: 'grow' }),
        TS.ui.button('Clear', { small: true, kind: 'ghost', onClick: () => { this.selected.clear(); this.render(); } }),
        this.refreshBtn = TS.ui.button(`Refresh ${fmt.plural(this.selected.size, 'unit')}`, {
          small: true, kind: 'primary', icon: 'refresh', onClick: () => this.refresh(),
        })) : null;

      const allShownSelected = shown.length > 0 && shown.every((u) => this.selected.has(u.path));
      const headBox = h('input', { type: 'checkbox', 'aria-label': 'Select every unit shown', checked: allShownSelected });
      headBox.addEventListener('change', () => {
        for (const u of shown) {
          if (headBox.checked) this.selected.add(u.path);
          else this.selected.delete(u.path);
        }
        this.render();
      });

      const rows = shown.map((u) => {
        const box = h('input', { type: 'checkbox', 'aria-label': `Select ${u.path}`, checked: this.selected.has(u.path) });
        box.addEventListener('change', () => {
          if (box.checked) this.selected.add(u.path);
          else this.selected.delete(u.path);
          this.render();
        });
        const since = u.stale_since;
        return h('tr', { class: this.selected.has(u.path) ? 'is-selected' : '' },
          h('td', {}, box),
          h('td', {}, h('a', { class: 'unit-path', href: this.href(u.path), text: u.path })),
          h('td', {}, u.status === 'stale' ? TS.ui.badge('Stale', 'warning') : TS.ui.badge('Fresh', 'success')),
          h('td', {}, since
            ? h('div', { class: 'stack-s' },
              h('div', { class: 'row-wrap' }, TS.ui.taskLink(since.id), h('span', { text: since.title }), TS.ui.stateBadge(since.state, true)),
              since.pr_number ? h('div', {}, TS.ui.prLink(since.pr_number, since.pr_url)) : null)
            : h('span', { class: 'muted', text: u.status === 'stale' ? 'no stamp yet' : '—' })),
          h('td', {}, u.stamp ? h('span', { class: 'mono', title: u.stamp, text: u.stamp.slice(0, 12) }) : h('span', { class: 'muted', text: 'none' })),
          h('td', { class: 'num', title: fmt.dateTime(u.updated_at), text: fmt.ago(u.updated_at) }));
      });

      const table = h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {},
          h('th', {}, headBox),
          h('th', { text: 'Unit' }),
          h('th', { text: 'Status' }),
          h('th', { text: 'Made stale by' }),
          h('th', { text: 'Stamp' }),
          h('th', { class: 'num', text: 'Updated' }))),
        h('tbody', {}, rows.length ? rows : h('tr', {}, h('td', { colspan: '6' },
          TS.ui.empty({ icon: 'docs', small: true, title: this.filter === 'stale' ? 'Nothing is stale' : 'No units', text: this.filter === 'all' ? 'A docs Task creates the first unit. Ask the Planner for one.' : null }))))));

      replace(this.host,
        summary,
        TS.ui.notice('neutral', null,
          'A stale flag is written on the Task’s own branch: it reaches the default branch when you merge that pull request, so check the Task’s state. A unit edited by hand keeps its stamp.',
          'info'),
        h('div', { class: 'toolbar' }, seg, h('span', { class: 'toolbar-spacer' }), selectStale),
        bulk,
        table,
        this.readerSection(slug),
        this.decisionsSection(slug),
        this.architectureSection(slug),
        this.codeGraphSection(slug));
    },

    /**
     * The project's Decision Record as the builder read it at the default
     * branch's head: its commit, its entries with their links, the links that
     * name no file and the files it should link and does not — and the
     * Planner's proposals with their pull requests. Read-only: an entry gets in
     * by the human's merge in the forge. Every value is a text node.
     */
    decisionsSection(slug) {
      const r = this.decisions;
      const body = h('div', { class: 'panel-body' });

      if (!r || r.error && !('enabled' in r)) {
        append(body, [TS.ui.notice('neutral', null,
          (r && r.error) || 'The Decision Record has not loaded yet.', 'info')]);
      } else if (!r.enabled) {
        append(body, [TS.ui.empty({
          small: true,
          icon: 'docs',
          title: `${slug} does not keep a Decision Record`,
          text: 'The human keeps one Markdown file of decisions in the project, each entry linking where the decision lives, and the project file opts in through its decisions section.',
        })]);
      } else if (!r.status) {
        append(body, [TS.ui.notice('neutral', null,
          `The builder has not read ${r.path} yet: it does at the next head of the default branch.`, 'info')]);
        if ((r.proposals || []).length) append(body, [this.decisionProposals(r.proposals)]);
      } else {
        append(body, [this.decisionRecord(r)]);
      }

      return h('div', { class: 'panel', 'data-section': 'decisions' },
        h('div', { class: 'panel-head' },
          icon('docs'),
          h('span', { class: 'panel-title', text: 'Decision Record' }),
          h('span', { class: 'panel-sub', text: 'written by the human · read by the builder at the default branch’s head · given to every agent' })),
        body);
    },

    decisionRecord(r) {
      const cell = (label, value) => h('div', { class: 'stat' },
        h('span', { class: 'stat-label', text: label }),
        h('span', { class: 'stat-value' }, TS.ui.noValue(label.toLowerCase(), value)));
      const status = TS.ui.badge(r.status.charAt(0).toUpperCase() + r.status.slice(1),
        r.status === 'valid' ? 'success' : 'warning');
      const entries = r.entries || [];
      const broken = r.broken || [];
      const unlinked = r.unlinked || [];

      const nodes = [h('div', { class: 'stat-row' },
        cell('Path', h('span', { class: 'mono', text: r.path })),
        cell('Status', status),
        cell('Commit', r.commit ? h('span', { class: 'mono', title: r.commit, text: r.commit.slice(0, 12) }) : null),
        cell('Entries', entries.length),
        cell('Broken links', broken.length),
        cell('Missing links', unlinked.length),
        cell('Recorded', r.recorded_at ? h('span', { title: fmt.dateTime(r.recorded_at), text: fmt.ago(r.recorded_at) }) : null))];

      if (r.status === 'absent') {
        nodes.push(TS.ui.notice('warning', 'No such file',
          `The commit holds no ${r.path}. Every agent is told so.`));
      } else if (r.status === 'invalid') {
        nodes.push(TS.ui.notice('warning', 'The record could not be read', r.error || 'invalid'));
      }
      if (broken.length) {
        nodes.push(TS.ui.notice('warning', 'Links that name no file at this commit', broken.join(', ')));
      }
      if (unlinked.length) {
        nodes.push(TS.ui.notice('warning', 'Switched on for this project and not linked from the record', unlinked.join(', ')));
      }

      if (entries.length) {
        const rows = entries.map((entry) => h('tr', { class: 'decision-entry' },
          h('td', { class: 'mono', text: entry.id || '—' }),
          h('td', { text: entry.title || '(text above the first entry)' }),
          h('td', {}, entry.links.length
            ? h('div', { class: 'row-wrap' }, entry.links.map((link) => (link.broken
              ? h('span', { class: 'decision-link is-broken', title: 'names no file at this commit' },
                TS.ui.badge('Broken', 'warning'), h('span', { class: 'mono', text: link.path }))
              : h('span', { class: 'decision-link mono', text: link.path }))))
            : h('span', { class: 'muted', text: 'no link' }))));
        nodes.push(h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
          h('thead', {}, h('tr', {},
            h('th', { text: 'Id' }), h('th', { text: 'Entry' }), h('th', { text: 'Links' }))),
          h('tbody', {}, rows))));
      }
      if (r.text) {
        nodes.push(h('details', { class: 'stack-s' },
          h('summary', { text: `The text every agent is given (${fmt.plural(r.bytes || 0, 'byte')})` }),
          TS.ui.codeBlock(r.text)));
      }
      if ((r.proposals || []).length) nodes.push(this.decisionProposals(r.proposals));
      return h('div', { class: 'stack' }, nodes);
    },

    /** The Planner's proposals, newest first: each a pull request the human merges or closes. */
    decisionProposals(proposals) {
      const rows = proposals.map((p) => h('tr', { class: 'decision-proposal' },
        h('td', { class: 'num', text: String(p.id) }),
        h('td', { text: p.title }),
        h('td', { class: 'mono', text: p.link }),
        h('td', {}, p.state === 'opened'
          ? TS.ui.badge('Pull request open', 'success')
          : (p.state === 'refused' ? TS.ui.badge('Refused', 'warning') : TS.ui.badge('Waiting for the builder', 'neutral'))),
        h('td', {}, p.pr_number
          ? TS.ui.prLink(p.pr_number, p.pr_url)
          : h('span', { class: 'muted', text: p.refused || '—' }))));
      return h('div', { class: 'stack-s' },
        h('span', { class: 'muted', text: 'Proposed by the Planner — an entry counts once you merge its pull request in the forge; close it to decline.' }),
        h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'num', text: '#' }), h('th', { text: 'Entry' }), h('th', { text: 'Links' }),
            h('th', { text: 'State' }), h('th', { text: 'Pull request' }))),
          h('tbody', {}, rows))));
    },

    /**
     * The latest Architecture Snapshot of an opted-in project, and the
     * model rendered by the panel as Mermaid text.
     *
     * The Mermaid comes from the snapshot's own stored graph — this view asks
     * the sealed structurizr service for nothing, and the answer holds no DSL.
     * Every value the answer omits reads as the shared placeholder,
     * never as the word null, and every value is rendered as text, never HTML.
     */
    architectureSection(slug) {
      const a = this.architecture;
      const body = h('div', { class: 'panel-body' });

      if (!a || a.error) {
        append(body, [TS.ui.notice('neutral', null,
          (a && a.error) || 'The architecture snapshot has not loaded yet.', 'info')]);
      } else if (!a.enabled) {
        append(body, [TS.ui.empty({
          small: true,
          icon: 'layers',
          title: `${slug} does not keep an architecture model`,
          text: 'The human writes one Structurizr DSL workspace in the project, and the project file opts in through its architecture section.',
        })]);
      } else {
        append(body, [this.architectureSnapshot(a)]);
      }

      return h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          icon('layers'),
          h('span', { class: 'panel-title', text: 'Architecture' }),
          // Which model this is — the human's intent.
          h('span', { class: 'panel-sub', text: 'the architecture model — written by the human · the latest snapshot the Scheduler recorded' })),
        body);
    },

    /**
     * The latest Code-Graph Snapshot of the project, beside the model
     * above and labelled as what it is — computed, never written.
     *
     * The answer is the snapshot's own row: a status, a commit, the reason a
     * tree was refused, and two counts. Nothing is drawn from a service and
     * nothing is derived from the architecture model; where the two disagree,
     * that is information and not a verdict. Every value is rendered as text.
     */
    codeGraphSection(slug) {
      const g = this.codegraph;
      const body = h('div', { class: 'panel-body' });

      if (!g || g.error) {
        append(body, [TS.ui.notice('neutral', null,
          (g && g.error) || 'The code-graph snapshot has not loaded yet.', 'info')]);
      } else if (!g.status) {
        append(body, [TS.ui.empty({
          small: true,
          icon: 'pr',
          title: `${slug} has no code-graph snapshot yet`,
          text: 'The Scheduler records one when it claims a Task of the project: the files, their top-level declarations, and which imports or calls which. Nobody writes it.',
        })]);
      } else {
        append(body, [this.codeGraphSnapshot(g)]);
      }

      return h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          icon('pr'),
          h('span', { class: 'panel-title', text: 'Code graph' }),
          h('span', { class: 'panel-sub', text: 'the code graph — computed from the code · the latest snapshot the Scheduler recorded' })),
        body);
    },

    codeGraphSnapshot(g) {
      const cell = (label, value) => h('div', { class: 'stat' },
        h('span', { class: 'stat-label', text: label }),
        h('span', { class: 'stat-value' }, TS.ui.noValue(label.toLowerCase(), value)));
      const status = TS.ui.badge(g.status.charAt(0).toUpperCase() + g.status.slice(1),
        g.status === 'valid' ? 'success' : (g.status === 'absent' ? 'neutral' : 'warning'));

      const nodes = [h('div', { class: 'stat-row' },
        cell('Status', status),
        cell('Commit', g.commit ? h('span', { class: 'mono', title: g.commit, text: g.commit.slice(0, 12) }) : null),
        cell('Elements', g.elements),
        cell('Relationships', g.relationships),
        cell('Recorded', g.created_at ? h('span', { title: fmt.dateTime(g.created_at), text: fmt.ago(g.created_at) }) : null))];

      if (g.errors) {
        nodes.push(TS.ui.notice('warning', 'The tree was not read', g.errors));
      }
      if (g.status === 'absent') {
        nodes.push(TS.ui.notice('neutral', null,
          'The commit holds no source file the extraction reads, so there is no graph.', 'info'));
      } else if (g.status === 'valid') {
        nodes.push(TS.ui.notice('neutral', null,
          'An element is a source file or one of its top-level declarations; a relationship is an import or a call. It is computed from the Task’s starting commit and decides nothing; the architecture model above is what the human wrote, and neither is derived from the other.',
          'info'));
      }

      if (g.diagram) {
        // The same snapshot, drawn by the panel from the route's layout.
        // The list above is untouched; every path and name below is a text node.
        nodes.push(h('div', { class: 'stack-s' },
          h('span', { class: 'muted', text: `The graph, drawn — ${fmt.plural(g.diagram.nodes.length, 'element')}, ${fmt.plural(g.diagram.edges.length, 'relationship')} between them` }),
          this.codeGraphDiagram(g.diagram)));
      }
      return h('div', { class: 'stack' }, nodes);
    },

    /**
     * One Code-Graph Snapshot's graph as SVG, from the answer's own layout.
     *
     * A box per source file carrying its path, a row under it per declaration
     * carrying its kind and name, and per relationship a curve and the numbered
     * marker a reader matches against the legend below. The layout is the
     * route's (`code_diagram()`), so this draws and decides nothing and asks
     * nobody for anything. Every path and name is whatever a repository holds:
     * each is set with `textContent`, classes are chosen here and never read
     * from the answer, and no answer byte becomes markup.
     */
    codeGraphDiagram(d) {
      const byKey = new Map((d.nodes || []).map((n) => [String(n.key), n]));
      const said = (n) => (n.kind === 'file' ? n.path : `${n.path} · ${n.kind} ${n.name}`);
      const svg = svgEl('svg', {
        viewBox: `0 0 ${Number(d.width) || 0} ${Number(d.height) || 0}`,
        class: 'arch-diagram',
        role: 'img',
        'aria-label': 'The code graph, drawn from the latest snapshot',
      });
      const defs = svgEl('defs');
      const marker = svgEl('marker', {
        id: 'code-arrow', viewBox: '0 0 10 10', refX: 9, refY: 5,
        markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse',
      });
      marker.appendChild(svgEl('path', { d: 'M 0 0 L 10 5 L 0 10 z', class: 'arch-arrow-head' }));
      defs.appendChild(marker);
      svg.appendChild(defs);

      for (const edge of d.edges || []) {
        svg.appendChild(svgEl('path', {
          d: edge.path, class: 'arch-edge', 'marker-end': 'url(#code-arrow)',
        }));
      }

      for (const node of d.nodes || []) {
        const isFile = node.kind === 'file';
        const group = svgEl('g');
        const tip = svgEl('title');
        tip.textContent = said(node);
        group.appendChild(tip);
        group.appendChild(svgEl('rect', {
          x: node.x, y: node.y, width: node.w, height: node.h, rx: isFile ? 8 : 5,
          class: isFile ? 'arch-node arch-node-softwareSystem' : 'arch-node',
        }));
        const label = svgEl('text', {
          x: node.x + 12,
          y: node.y + node.h / 2 + (isFile ? 5 : 4),
          class: isFile ? 'arch-node-name' : 'arch-node-detail',
        });
        label.textContent = isFile
          ? elide(node.path, 36, true)
          : elide(`${node.kind} ${node.name}`, 46, false);
        group.appendChild(label);
        svg.appendChild(group);
      }

      // The numbers go on last, so a box never hides the marker of its own edge.
      for (const edge of d.edges || []) {
        svg.appendChild(svgEl('circle', {
          cx: edge.label_x, cy: edge.label_y, r: 11, class: 'arch-edge-bg',
        }));
        const number = svgEl('text', {
          x: edge.label_x, y: edge.label_y + 4, class: 'arch-edge-number',
        });
        number.textContent = String(edge.number);
        svg.appendChild(number);
      }

      const legend = h('ol', { class: 'arch-legend' });
      for (const edge of d.edges || []) {
        const from = byKey.get(String(edge.from));
        const to = byKey.get(String(edge.to));
        const site = edge.via_file
          ? `${edge.via_file}${edge.via_location ? ` line ${edge.via_location}` : ''}`
          : '';
        const text = [edge.relation, site ? `· ${site}` : '',
          edge.confidence ? `(${String(edge.confidence).toLowerCase()})` : '']
          .filter(Boolean).join(' ');
        append(legend, [h('li', {},
          h('span', { class: 'arch-legend-number', text: String(edge.number) }),
          h('span', { class: 'arch-legend-route', text: `${from ? said(from) : edge.from} → ${to ? said(to) : edge.to}` }),
          h('span', { class: 'arch-legend-text', text: text || '—' }))]);
      }

      return h('figure', { class: 'arch-figure' }, svg, legend);
    },

    architectureSnapshot(a) {
      const cell = (label, value) => h('div', { class: 'stat' },
        h('span', { class: 'stat-label', text: label }),
        h('span', { class: 'stat-value' }, TS.ui.noValue(label.toLowerCase(), value)));
      const status = a.status
        ? TS.ui.badge(a.status.charAt(0).toUpperCase() + a.status.slice(1),
          a.status === 'valid' ? 'success' : 'warning')
        : null;

      const nodes = [h('div', { class: 'stat-row' },
        cell('Status', status),
        cell('Commit', a.commit ? h('span', { class: 'mono', title: a.commit, text: a.commit.slice(0, 12) }) : null),
        cell('Elements', a.elements),
        cell('Relationships', a.relationships),
        cell('Recorded', a.created_at ? h('span', { title: fmt.dateTime(a.created_at), text: fmt.ago(a.created_at) }) : null))];

      if (a.errors) {
        nodes.push(TS.ui.notice('warning', 'The model was not valid', a.errors));
      }
      if (!a.mermaid) {
        // A status the parser refused is a plain note, never a 500 and
        // never a blank panel.
        nodes.push(TS.ui.notice('neutral', null,
          `No Mermaid export: the snapshot is ${a.status || 'missing'}, not valid.`, 'info'));
      }

      if (a.mermaid) {
        nodes.push(h('div', { class: 'stack-s' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'muted', text: 'Mermaid — read-only' }),
            h('span', { class: 'grow' }),
            TS.ui.button('Copy', { small: true, icon: 'copy', onClick: () => TS.ui.copyText(a.mermaid) })),
          TS.ui.codeBlock(a.mermaid)));
      }

      if (a.diagram) {
        // The same graph, drawn by the panel from its own layout. Every
        // name, detail and description below is a text node (ui.js's rule).
        nodes.push(h('div', { class: 'stack-s' },
          h('span', { class: 'muted', text: `The model, drawn — ${fmt.plural(a.diagram.nodes.length, 'element')}, ${fmt.plural(a.diagram.edges.length, 'relationship')}` }),
          this.architectureDiagram(a.diagram)));
      }
      return h('div', { class: 'stack' }, nodes);
    },

    /**
     * One snapshot's graph as SVG, from the answer's own layout.
     *
     * Four things per node — its box, its name (wrapped), and its detail line —
     * and two per edge: the curve, and the numbered marker a reader matches
     * against the legend below. The layout is the route's (`diagram()`), so this
     * draws and decides nothing; the SVG namespace is what makes it a picture
     * rather than a string, and no answer byte ever becomes markup.
     */
    architectureDiagram(d) {
      const names = new Map((d.nodes || []).map((n) => [String(n.id), n.name]));
      const svg = svgEl('svg', {
        viewBox: `0 0 ${d.width} ${d.height}`,
        class: 'arch-diagram',
        role: 'img',
        'aria-label': 'The architecture model, drawn from the latest snapshot',
      });
      const defs = svgEl('defs');
      const marker = svgEl('marker', {
        id: 'arch-arrow', viewBox: '0 0 10 10', refX: 9, refY: 5,
        markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse',
      });
      marker.appendChild(svgEl('path', { d: 'M 0 0 L 10 5 L 0 10 z', class: 'arch-arrow-head' }));
      defs.appendChild(marker);
      svg.appendChild(defs);

      for (const edge of d.edges || []) {
        svg.appendChild(svgEl('path', {
          d: edge.path, class: 'arch-edge', 'marker-end': 'url(#arch-arrow)',
        }));
        svg.appendChild(svgEl('circle', {
          cx: edge.label_x, cy: edge.label_y, r: 11, class: 'arch-edge-bg',
        }));
        const number = svgEl('text', {
          x: edge.label_x, y: edge.label_y + 4, class: 'arch-edge-number',
        });
        number.textContent = String(edge.number);
        svg.appendChild(number);
      }

      for (const node of d.nodes || []) {
        svg.appendChild(svgEl('rect', {
          x: node.x, y: node.y, width: node.w, height: node.h, rx: 8,
          class: `arch-node arch-node-${node.kind}`,
        }));
        wrapName(node.name, 32, 2).forEach((line, index) => {
          const name = svgEl('text', {
            x: node.x + 14, y: node.y + 22 + index * 17, class: 'arch-node-name',
          });
          name.textContent = line;
          svg.appendChild(name);
        });
        const detail = svgEl('text', {
          x: node.x + 14, y: node.y + node.h - 8, class: 'arch-node-detail',
        });
        detail.textContent = node.detail;
        svg.appendChild(detail);
      }

      const legend = h('ol', { class: 'arch-legend' });
      for (const edge of d.edges || []) {
        const from = names.get(String(edge.from)) || edge.from;
        const to = names.get(String(edge.to)) || edge.to;
        const said = [edge.description, edge.technology ? `(${edge.technology})` : '']
          .filter(Boolean).join(' ');
        append(legend, [h('li', {},
          h('span', { class: 'arch-legend-number', text: String(edge.number) }),
          h('span', { class: 'arch-legend-route', text: `${from} → ${to}` }),
          h('span', { class: 'arch-legend-text', text: said || '—' }))]);
      }

      return h('figure', { class: 'arch-figure' }, svg, legend);
    },

    async refresh() {
      const paths = [...this.selected];
      const slug = TS.app.project();
      const ok = await TS.ui.confirm({
        title: `Create a docs Task for ${fmt.plural(paths.length, 'unit')}?`,
        icon: 'docs',
        body: h('div', { class: 'stack-s' },
          h('p', { text: 'A docs Worker rewrites each unit’s body from the code it covers; the Scheduler writes the stamp. It cannot change code.' }),
          h('div', { class: 'row-wrap' }, paths.map((p) => TS.ui.chip(p, 'mono'))),
          h('p', {}, h('b', { text: 'The Task is parked.' }), ' It runs only after you release it on the Board.')),
        confirm: { label: 'Create parked docs Task' },
      });
      if (!ok) return;
      try {
        const res = await TS.api.refreshDocs(slug, paths);
        this.selected.clear();
        TS.ui.toast('success', `Docs Task #${res.task} created and parked.`, {
          link: { href: `#/board/task/${res.task}`, text: 'Open it', task: res.task },
        });
        TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { id: res.task, action: 'create' } }));
      } catch (err) {
        TS.ui.toast('error', err.noRoute ? `Refresh is not available in this build.` : err.message);
      }
      this.load();
    },
  };

  function stat(label, value) {
    return h('div', { class: 'stat' }, h('span', { class: 'stat-label', text: label }), h('span', { class: 'stat-value', text: value }));
  }

  /**
   * One SVG element, from the SVG namespace.
   *
   * `h()` builds HTML, and an `<svg>` made that way is inert: a diagram is drawn
   * in its own namespace. Attributes only — every text this view puts in the
   * picture goes through `textContent`, so nothing an answer says becomes markup.
   */
  function svgEl(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attrs || {})) {
      node.setAttribute(name, String(value));
    }
    return node;
  }

  /**
   * One line of at most `width` characters. A path keeps its end — the
   * file's own name — and loses its start; anything else keeps its start.
   */
  function elide(text, width, keepEnd) {
    const whole = String(text === null || text === undefined ? '' : text);
    if (whole.length <= width) return whole;
    return keepEnd ? `…${whole.slice(whole.length - (width - 1))}` : `${whole.slice(0, width - 1)}…`;
  }

  /** A name as at most `lines` lines of `width` characters, the last elided. */
  function wrapName(text, width, lines) {
    const whole = String(text === null || text === undefined ? '' : text);
    const words = whole.split(/\s+/).filter(Boolean);
    const out = [];
    let current = '';
    for (const word of words) {
      const candidate = current ? `${current} ${word}` : word;
      if (candidate.length <= width || !current) current = candidate;
      else { out.push(current); current = word; }
      if (out.length === lines) break;
    }
    if (current && out.length < lines) out.push(current);
    if (!out.length) return [whole];
    if (out.join(' ') !== whole) {
      const kept = out.slice(0, lines);
      kept[kept.length - 1] = kept[kept.length - 1].slice(0, width - 1).replace(/\s+$/, '') + '…';
      return kept;
    }
    return out;
  }

  TS.app.registerView(docs);
})();
