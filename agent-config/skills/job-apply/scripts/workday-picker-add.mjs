// Workday CXS (myworkdayjobs.com) searchable pickers: Skills + education Field of Study.
//
// USAGE
// 1. INSTALL ONCE PER PAGE LOAD: this file is one big () => {} body, so hand the
//    whole file to eval:  eval "$(cat <skill>/scripts/workday-picker-add.mjs)"
//    Re-run after every page reload/navigation — the helpers live in page context.
// 2. PER ITEM, call a one-liner via eval:
//        skill:   eval "() => window.__wdAddSkill('Exact Taxonomy Name')"
//        FoS:     eval "() => window.__wdAddFos('Exact Taxonomy Name', 'Education N')"  // N = row heading
//        chips:   eval "() => window.__wdChips()"
// 3. Each call returns a status object:
//        ok             added + verified
//        auto-committed single search match committed itself (input cleared)
//        already-present
//        not-in-results + rendered[]  -> pick the exact taxonomy name from
//                       rendered and retry that one entry (never auto-pick a near-match)
//        verify-failed / no-row / no-input / no-dropdown -> investigate
//
// VALIDATED MECHANICS (hard-won — do not "simplify"):
// - Search fires only on a synthetic Enter keydown+keyup after the value is set via
//   the native value setter + `input` event. Typing alone or a bare setter does NOT search.
// - The search endpoint is SLOW (5-8s). Wait on window.__wdSearchDone (network hook),
//   never on fixed sleeps.
// - The options list is VIRTUALIZED (~12 rendered); the helper scrolls until the exact
//   option is in the DOM.
// - Commit = synthetic pointer sequence (pointerdown/mousedown/pointerup/mouseup/click)
//   on the option's INNER input[type=checkbox] (skills) or input[type=radio] (FoS).
//   Clicking the <li> option element does NOT register — must target the inner input.
//   No real CDP click is needed.
// - Single match: the picker auto-commits and clears the input (no dropdown needed).
// - Multi match: dropdown stays open after commit; the next call's set-value+Enter
//   replaces it (stale results are fine — the hook flag is reset before each search).
// - Taxonomy names differ from profile phrasing ("C++ Programming Language",
//   "Microsoft Windows", "Structured Query Language (SQL)") and ranking varies between
//   runs — always match the exact full name; probe unfamiliar skills with a single call.
//
// Chip removal (rare): JS-focus the exact-text chip element in the skills listbox
// (last ul[role=listbox]), then `press Delete`; verify absence.

() => {
  // --- network hook (idempotent; survives repeated installs) ---
  if (!window.__wdHookInstalled) {
    window.__wdSearchDone = true;
    const origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url, ...rest) {
      if (typeof url === 'string' && (url.includes('skillsearch') || url.includes('fieldsOfStudy'))) {
        window.__wdSearchDone = false;
        this.addEventListener('load', () => { window.__wdSearchDone = true; });
      }
      return origOpen.apply(this, [method, url, ...rest]);
    };
    const origFetch = window.fetch;
    window.fetch = function(input, init) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      if (url.includes('skillsearch') || url.includes('fieldsOfStudy')) {
        window.__wdSearchDone = false;
        return origFetch.apply(this, [input, init]).then(res => { window.__wdSearchDone = true; return res; });
      }
      return origFetch.apply(this, [input, init]);
    };
    window.__wdHookInstalled = true;
  }

  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const pointerClick = el => {
    const r = el.getBoundingClientRect();
    const opts = { bubbles: true, cancelable: true, pointerId: 1, isPrimary: true, button: 0, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2 };
    ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(t =>
      el.dispatchEvent(t.startsWith('pointer') ? new PointerEvent(t, opts) : new MouseEvent(t, opts)));
  };
  const findDropdown = () =>
    Array.from(document.querySelectorAll('[role=listbox]'))
      .filter(l => /Options Expanded/i.test(l.getAttribute('aria-label') || '') && l.offsetParent !== null);

  // Generic add to a Workday searchable picker.
  // opts.inputId    — element id of the search input (skills default: 'skills--skills')
  // opts.rowHeading — h5 heading of a row-scoped field (e.g. 'Education 4'); search input
  //                   is the row's 3rd input ([0] name/school, [1] hidden id, [2] search)
  window.__wdAdd = async function(target, opts) {
    opts = opts || {};
    let inp = null, row = null;
    if (opts.rowHeading) {
      const h = Array.from(document.querySelectorAll('h5')).find(x => new RegExp(opts.rowHeading).test(x.textContent));
      if (!h) return { status: 'no-row', rowHeading: opts.rowHeading };
      row = h;
      for (let i = 0; i < 10; i++) { row = row.parentElement; if (!row) break; if (row.querySelectorAll('input').length >= 4) break; }
      inp = Array.from(row.querySelectorAll('input'))[2];
      if (!inp) return { status: 'no-input', rowHeading: opts.rowHeading };
    } else {
      inp = document.getElementById(opts.inputId || 'skills--skills');
      if (!inp) {
        const lab = Array.from(document.querySelectorAll('label')).find(l => /Type to Add Skills/i.test(l.textContent));
        if (lab) inp = document.getElementById(lab.getAttribute('for'));
      }
      if (!inp) return { status: 'no-input' };
    }

    // already present?
    const chipsIn = el => el ? Array.from(el.querySelectorAll('[role=option]')).map(o => o.textContent.trim()) : [];
    if (row) {
      if (chipsIn(row.querySelector('[role=listbox]')).includes(target)) return { status: 'already-present' };
    } else {
      const uls = Array.from(document.querySelectorAll('ul[role=listbox]'));
      if (chipsIn(uls[uls.length - 1]).includes(target)) return { status: 'already-present' };
    }

    inp.focus(); await sleep(150);
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(inp, target);
    inp.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(200);
    window.__wdSearchDone = false;
    inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
    await sleep(100);
    inp.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
    for (let i = 0; i < 30; i++) { if (window.__wdSearchDone) break; await sleep(1000); }
    await sleep(1500);

    let targetOpt = null, dd = null;
    for (let i = 0; i < 8; i++) {
      const dds = findDropdown();
      if (!dds.length) {
        if (inp.value === '') return { status: 'auto-committed' };
        await sleep(600); continue;
      }
      dd = dds[dds.length - 1];
      targetOpt = Array.from(dd.querySelectorAll('[role=option]')).find(o => o.textContent.replace(/ not checked| checked/g, '').trim() === target);
      if (targetOpt) break;
      dd.scrollTop = dd.scrollHeight; await sleep(700);
    }
    if (!targetOpt) {
      const dds = findDropdown();
      const dd2 = dds[dds.length - 1];
      return { status: 'not-in-results', rendered: dd2 ? Array.from(dd2.querySelectorAll('[role=option]')).map(o => o.textContent.trim()).slice(0, 12) : [] };
    }
    targetOpt.scrollIntoView({ block: 'center' }); await sleep(300);
    const inner = targetOpt.querySelector('input[type=checkbox]') || targetOpt.querySelector('input[type=radio]') || targetOpt;
    pointerClick(inner);
    await sleep(900);

    if (row) {
      const cleared = Array.from(row.querySelectorAll('input'))[2].value === '';
      const chip = chipsIn(row.querySelector('[role=listbox]')).includes(target);
      return { status: (cleared || chip) ? 'ok' : 'verify-failed' };
    }
    const uls = Array.from(document.querySelectorAll('ul[role=listbox]'));
    const chips = chipsIn(uls[uls.length - 1]);
    return { status: chips.includes(target) ? 'ok' : 'verify-failed', chipCount: chips.length, chips };
  };

  window.__wdAddSkill = target => window.__wdAdd(target, { inputId: 'skills--skills' });
  window.__wdAddFos = (target, rowHeading) => window.__wdAdd(target, { rowHeading });
  window.__wdChips = () => {
    const uls = Array.from(document.querySelectorAll('ul[role=listbox]'));
    const skills = uls[uls.length - 1];
    return skills ? Array.from(skills.querySelectorAll('[role=option]')).map(o => o.textContent.trim()) : null;
  };
  return { installed: true, has: ['__wdAdd', '__wdAddSkill', '__wdAddFos', '__wdChips'] };
}
