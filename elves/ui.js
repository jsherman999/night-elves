// The forms and disclosures also work without JavaScript.
(() => {
  const one = selector => document.querySelector(selector);
  const compose = one('#new-task');
  if (compose) {
    const reveal = () => {
      if (location.hash !== '#new-task') return;
      compose.open = true;
      compose.scrollIntoView({block:'start'});
      one('#prompt').focus({preventScroll:true});
    };
    if (matchMedia('(max-width:820px)').matches && !location.hash) compose.open = false;
    addEventListener('hashchange', reveal);
    one('.create')?.addEventListener('click', () => { if (location.hash === '#new-task') reveal() });
    reveal();
  }

  // Size each field to its content. Keep unusually long text bounded until expanded.
  document.querySelectorAll('textarea[data-lines]').forEach(field => {
    const toggle = document.createElement('button');
    toggle.className = 'expand';
    toggle.type = 'button';
    toggle.hidden = true;
    toggle.setAttribute('aria-controls', field.id);
    const label = field.parentNode.querySelector('.fieldhead');
    label.append(toggle);
    let full = false, lastWidth = 0;
    function fit() {
      if (!field.clientWidth) return;
      lastWidth = field.clientWidth;
      const css = getComputedStyle(field);
      const cap = parseFloat(css.lineHeight) * Number(field.dataset.lines) + 26;
      const top = field.scrollTop;
      field.style.height = 'auto';
      const size = field.scrollHeight + 2;
      const long = size > cap + 2;
      toggle.hidden = !long;
      toggle.textContent = full ? 'Collapse' : 'Show all';
      toggle.setAttribute('aria-expanded', String(full));
      field.style.height = Math.ceil(full || !long ? size : cap) + 'px';
      field.scrollTop = full ? 0 : top;
    }
    toggle.addEventListener('click', () => { full = !full; fit() });
    field.addEventListener('input', fit);
    field.form.addEventListener('reset', () => requestAnimationFrame(fit));
    fit();
    if ('ResizeObserver' in window) {
      new ResizeObserver(() => { if (lastWidth !== field.clientWidth) fit() }).observe(field);
    }
  });

  // Keep changes to the task separate from actions on its saved version.
  const edit = one('#edit-task');
  let dirty = false;
  if (edit) {
    const reset = edit.querySelector('[type=reset]');
    const note = edit.querySelector('.actions .hint');
    const initial = new URLSearchParams(new FormData(edit)).toString();
    function changed() {
      dirty = new URLSearchParams(new FormData(edit)).toString() !== initial;
      reset.hidden = note.hidden = !dirty;
    }
    edit.addEventListener('input', changed);
    edit.addEventListener('change', changed);
    edit.addEventListener('reset', () => requestAnimationFrame(() => {
      one('#tier').dispatchEvent(new Event('change'));
      changed();
    }));
    document.addEventListener('submit', event => {
      if (event.target !== edit && dirty &&
          !confirm('Discard your unsaved edits and use the saved task?')) event.preventDefault();
    });
  }

  // Keep due and running jobs current without replacing drafts or interrupting reading.
  const live = one('.task[data-refresh]');
  if (live) {
    const extra = one('#extra');
    const refresh = () => {
      if (document.hidden || dirty || (extra && extra.value !== extra.defaultValue) ||
          document.activeElement.matches('input,textarea,select,button') ||
          getSelection()?.toString() || (scrollY > 60 && live.dataset.refresh !== '6')) {
        setTimeout(refresh, 6000);
        return;
      }
      location.replace(location.pathname + (location.search.includes('raw=1') ? '?raw=1' : ''));
    };
    setTimeout(refresh, Number(live.dataset.refresh) * 1000);
  }

  // Only show a scroll cue for content that is actually clipped.
  if ('ResizeObserver' in window) {
    document.querySelectorAll('.scroll,.tbl,pre.log,.logs pre,.md pre').forEach(box => {
      const cue = document.createElement('span');
      cue.className = 'scroll-tip';
      cue.hidden = true;
      if (box.matches('.card')) box.before(cue);
      else box.after(cue);
      function update() {
        const x = box.scrollWidth > box.clientWidth + 2;
        const y = box.matches('.card.scroll,pre.log,.logs pre') && box.scrollHeight > box.clientHeight + 2;
        cue.hidden = !box.clientWidth || (!x && !y);
        cue.textContent = x && y ? '↕ ↔ Scroll for more rows and columns' :
          x ? '↔ Scroll sideways to see more' : '↕ Scroll for more rows';
        if (cue.hidden) box.removeAttribute('tabindex');
        else box.tabIndex = 0;
      }
      const observer = new ResizeObserver(update);
      observer.observe(box);
      if (box.firstElementChild) observer.observe(box.firstElementChild);
      if (box.matches('pre')) new MutationObserver(update).observe(box, {childList:true});
      update();
    });
  }
})();

// The per-file disclosures also work independently, including without JS.
(() => {
  const toggle = document.getElementById('toggle-diffs');
  if (!toggle) return;
  const files = Array.from(document.querySelectorAll('details.patch'));
  const expanded = () => files.every(file => file.open);
  const update = () => { toggle.textContent = expanded() ? 'Collapse all' : 'Expand all' };
  toggle.hidden = files.length < 2;
  toggle.onclick = () => {
    const open = !expanded();
    files.forEach(file => { file.open = open });
  };
  files.forEach(file => file.addEventListener('toggle', update));
})();
