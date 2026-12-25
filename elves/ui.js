// The forms and disclosures also work without JavaScript.
(() => {
  const one = selector => document.querySelector(selector);
  // An actual trusted iPhone can confirm the full route when the queue is open.
  // Store only a timestamp and one result code. No task or device data is sent.
  if (one('#phone-check') && /iPhone/.test(navigator.userAgent)) (async () => {
    const key = 'elvesLastPhoneCheck';
    if (Date.now() - Number(localStorage.getItem(key)) < 30*60*1000) return;
    const outcome = async () => {
      if (document.documentElement.scrollWidth > innerWidth + 1) return 'overflow';
      for (const [path,selector,label] of [['/dashboard','h1','dashboard'],['/workflow','svg','workflow']]) {
        const response = await fetch(path, {cache:'no-store'});
        if (!response.ok || response.redirected) return label;
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        if (!doc.querySelector(selector) || doc.querySelector('form[action="/login"]')) return label;
      }
      return 'ok';
    };
    const result = await outcome().catch(() => 'connection');
    const sent = await fetch('/soak/phone', {method:'POST',body:new URLSearchParams({outcome:result})});
    if (sent.ok) localStorage.setItem(key,String(Date.now()));
  })().catch(() => {});
  const local = one('#keep-local'), target = one('#push_target');
  let preview = '';
  if (local) {
    const form = local.form;
    // Preserve the draft, files and destination when a preflight check rejects the request.
    const error = document.createElement('p');
    error.className = 'alert';
    error.setAttribute('role','alert');
    error.hidden = true;
    local.closest('details').after(error);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (form.getAttribute('aria-busy') === 'true') return;
      form.setAttribute('aria-busy','true');
      error.hidden = true;
      try {
        const data = new FormData(form,event.submitter);
        // A preview isn't a manual override. Recheck the submitted prompt and App access.
        if (preview && target.value === preview) {
          data.set('push_target', '');
          data.set('push_preview', preview);
        }
        const body = form.id === 'edit-task' ? new URLSearchParams(data) : data;
        // The edit form has an input named "action" that shadows form.action.
        const response = await fetch(form.getAttribute('action'), {method:'POST',headers:{Accept:'application/json'},body});
        const result = await response.json();
        if (!response.ok) throw Error(result.message || result.error || 'Check the destination and try again.');
        const dest = form.id === 'edit-task' ? location.pathname : '/';
        location.assign(dest+'?m='+encodeURIComponent(result.message));
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        local.closest('details').open = true;
        error.scrollIntoView({block:'center'});
        form.removeAttribute('aria-busy');
      }
    });
  }
  const suggest = one('#suggest-push');
  if (suggest) {
    const status = one('#push-status'), prompt = one('#prompt');
    const hint = status.textContent;
    let version = 0, timer;
    function cancel() {
      ++version;
      clearTimeout(timer);
      suggest.disabled = false;
      status.classList.remove('detected');
    }
    async function lookup(automatic) {
      const current = version, original = prompt.value, oldTarget = target.value;
      suggest.disabled = !automatic;
      status.textContent = automatic ? 'Checking the prompt…' : 'Checking the default branch on GitHub…';
      try {
        const response = await fetch('/github/suggest', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({prompt:original,automatic,editing:target.form.id === 'edit-task'})
        });
        const data = await response.json();
        if (current !== version || original !== prompt.value || oldTarget !== target.value) return;
        if (!response.ok) throw Error(data.error || 'Check the destination.');
        if (!data.target) { status.textContent = hint; return; }
        target.value = data.target;
        if (automatic) {
          preview = data.target;
          status.textContent = 'From prompt · ' + preview;
          status.classList.add('detected');
        } else {
          target.dispatchEvent(new Event('input', {bubbles:true}));
          const tier = one('#tier');
          tier.value = 'agent';
          tier.dispatchEvent(new Event('change', {bubbles:true}));
        }
      } catch (error) {
        if (current === version) status.textContent = error.message;
      } finally {
        if (current === version) suggest.disabled = false;
      }
    }
    function refresh() {
      cancel();
      if (preview && target.value === preview) target.value = '';
      preview = '';
      if (local?.checked) {
        status.textContent = 'Keep local · no GitHub push';
        suggest.disabled = true;
      } else if (target.value.trim()) {
        status.textContent = (target.value === target.defaultValue ? 'Saved · ' : 'Manual override · ') + target.value;
      } else if (target.defaultValue) {
        status.textContent = 'Keeping ' + target.defaultValue + '. Select Keep local to remove it.';
      } else {
        status.textContent = hint;
        if (local && /\bpush(?:es)?\b/i.test(prompt.value)) {
          timer = setTimeout(() => lookup(true), 400);
        }
      }
    }
    prompt.addEventListener('input', refresh);
    target.addEventListener('input', () => {
      preview = '';
      if (local && target.value.trim()) local.checked = false;
      refresh();
    });
    local?.addEventListener('change', refresh);
    target.form.addEventListener('reset', () => { cancel(); requestAnimationFrame(refresh); });
    suggest.addEventListener('click', () => { cancel(); lookup(false); });
    addEventListener('pageshow', refresh);
    refresh();
  }
  const compose = one('#new-task');
  if (compose) {
    const scheduled = one('#schedule-at'), time = one('#at');
    const syncHours = () => {
      time.disabled = !scheduled.checked;
      time.required = scheduled.checked;
    };
    one('#override-option').addEventListener('change', syncHours);
    addEventListener('pageshow', syncHours);
    syncHours();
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
          document.querySelector('dialog[open]') ||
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
