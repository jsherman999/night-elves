// This runs only against soak_test.py's disposable database and mocked App.
export async function explore(page, base, plan) {
  const button = name => page.getByRole('button', {name, exact:true});
  const input = id => page.locator('#' + id);
  const issues = new Set(), controls = new Set(), steps = [], touchHeights = {};
  let stage = 'start';
  const require = (ok, message) => { if (!ok) throw Error(message); };
  const step = s => { stage = s; steps.push(s); };
  const inspect = async path => {
    step(path.split('?')[0]);
    const response = await page.goto(base + path);
    require(response.ok() && new URL(page.url()).pathname === path.split('?')[0], 'unexpected redirect');
    const stats = await page.evaluate(() => {
      const warnings = [], names = [];
      for (const el of document.querySelectorAll('button, summary, input, textarea, select, nav a')) {
        const r = el.getBoundingClientRect();
        if (!el.checkVisibility() || !r.width || !r.height) continue;
        const label = (el.getAttribute('aria-label') || el.labels?.[0]?.textContent || el.textContent || '').trim().slice(0, 40);
        if (!label) warnings.push('No visible name on ' + el.tagName + '#' + el.id);
        else names.push(label);
        if (r.height < 24 && !el.labels?.length) warnings.push('Small tap area: ' + label);
      }
      return {warnings, names, overflow:document.documentElement.scrollWidth - innerWidth};
    });
    require(stats.overflow <= 1, 'horizontal overflow ' + stats.overflow + 'px');
    stats.names.forEach(s => controls.add(s));
    stats.warnings.forEach(s => issues.add(s));
  };
  const queue = async (text, expected=201) => {
    if (await input('prompt').inputValue() !== text) await input('prompt').fill(text);
    const reply = page.waitForResponse(r => r.url() === base + '/tasks' && r.request().method() === 'POST');
    await button('Queue task').click();
    const response = await reply;
    require(response.status() === expected, 'unexpected HTTP ' + response.status());
    if (expected === 400) {
      await page.locator('[role=alert]:visible').first().waitFor();
      require(await input('prompt').inputValue() === text, 'draft was lost');
      return;
    }
    await page.waitForURL(u => u.searchParams.has('m'));
    const message = new URL(page.url()).searchParams.get('m');
    const queued = message.match(/^Queued #(\d+)/);
    require(queued,'missing task number');
    return {id:queued[1],push_target:message.match(/Approved push to (\S+)/)?.[1],
            files:message.includes('with 1 file') ? 1 : 0, run_after:message.includes(' for ')};
  };
  const submit = async name => {
    step(name);
    const loaded = page.waitForEvent('load');
    await button(name).click();
    await loaded;
  };
  page.on('dialog', d => d.accept());
  page.setDefaultTimeout(6000);
  const target = 'alice/night-elves-soak@main';
  const preview = async (text, expected) => {
    await input('prompt').fill(text);
    await page.waitForFunction(t => document.querySelector('#push_target').value === t, expected);
    require((await input('push-status').innerText()).includes(expected), 'destination preview missing');
  };
  try {
    for (const width of plan.widths) {
      await page.setViewportSize({width,height:844});
      for (const path of ['/', '/dashboard', '/workflow', '/t/1']) await inspect(path);
    }
    for (const flow of plan.flows) {
      await inspect('/');
      await page.locator('nav a.create').click();
      if (flow === plan.flows[0]) {
        await page.locator('details.permit summary').click();
        for (const [name, selector] of Object.entries({
          'Nightly label':'label[for=nightly]', 'Schedule label':'label[for=schedule-at]',
          'Run now label':'label[for=override-hours]', 'Keep local label':'label:has(#keep-local)',
          'Archive':'button.mini[aria-label^="Archive"]', 'New task':'nav a.create'
        })) {
          const box = await page.locator(selector).first().boundingBox();
          require(box && box.height >= 44, 'phone target under 44px for ' + name);
          touchHeights[name] = Math.round(box.height);
        }
      }
      if (plan.screenshot && flow === plan.flows[0]) {
        await preview(plan.prompt, target);
        await page.screenshot({path:plan.screenshot, fullPage:true});
      }
      step(flow);
      if (flow === 'permission') {
        await input('files').setInputFiles({name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('Stay local')});
        await queue('Edit this file and push to main.',400);
        require(await input('files').evaluate(n => n.files.length === 1),'attachment was lost');
        await input('keep-local').check();
        const task = await queue('Edit this file and push to main.');
        require(!task.push_target && task.files === 1,'Keep local or attachment failed');
      } else if (flow === 'destination') {
        const permit = page.locator('details.permit');
        if (!await permit.evaluate(el => el.open)) await permit.locator('summary').click();
        await preview('Push to alice/night-elves-soak@feature/demo.', 'alice/night-elves-soak@feature/demo');
        await input('prompt').fill('Read alice/night-elves-soak.');
        require(!(await input('push_target').inputValue()),'removed push kept a stale destination');
        // Deliver an old lookup after the user opts out. It must not re-enable a push.
        const url = base + '/github/suggest';
        let release;
        const paused = new Promise(resolve => { release = resolve; });
        await page.route(url, async route => {
          await paused;
          await route.fulfill({json:{target}});
        }, {times:1});
        const requested = page.waitForRequest(url), finished = page.waitForResponse(url);
        await input('prompt').fill('Push to alice/night-elves-soak.');
        await requested;
        await input('keep-local').check();
        release();
        await (await finished).finished();
        await input('prompt').fill('Read alice/night-elves-soak.');
        require(await input('keep-local').isChecked() && !(await input('push_target').inputValue()),
                'late preview overrode Keep local');
        await input('keep-local').uncheck();
        await button('Use default branch').click();
        await page.waitForFunction(t => document.querySelector('#push_target').value === t, target);
        await input('push_target').fill('alice/night-elves-soak@manual');
        await input('prompt').fill(plan.prompt);
        require((await input('push-status').innerText()).includes('@manual'), 'manual destination was overwritten');
        await input('push_target').fill('');
        await preview(plan.prompt, target);
        await input('keep-local').check();
        require(!(await input('push_target').inputValue()),'Keep local retained the preview');
        await input('keep-local').uncheck();
        await preview(plan.prompt, target);
        const task = await queue(plan.prompt);
        require(task.push_target === target,'prompt did not select the expected repository');
        await inspect('/t/' + task.id);
        require(await input('push_target').inputValue() === target,'saved destination missing');
        await input('criteria').fill('Exercise ' + plan.seed + ' — offline check');
        await submit('Save changes');
        require(await input('push_target').inputValue() === target,'editing lost permission');
        await submit('Cancel task');
        await submit('Put back in the queue');
        require(await input('push_target').inputValue() === target,'retry lost permission');
        await input('keep-local').check();
        await submit('Save changes');
        require(await input('keep-local').isChecked() && !(await input('push_target').inputValue()),'opt-out lost');
      } else if (flow === 'lifecycle') {
        require(await input('nightly').isChecked() && !await input('at').isVisible(), 'nightly default unclear');
        await input('schedule-at').check();
        require(await input('at').evaluate(el => el.required),'schedule time not required');
        await input('at').fill('11:59pm');
        await input('override-hours').check();
        require(await input('at').isDisabled() && !await input('at').isVisible() &&
                await input('override-hint').isVisible(),'Run now kept scheduled time active');
        await input('schedule-at').check();
        const task = await queue('Queue exercise ' + plan.seed + ' ' + 'word'.repeat(40));
        require(task.run_after,'scheduled task has no time');
        await inspect('/t/' + task.id);
        await submit('Run now');
        require(!(await button('Run now').count()),'second Run now still available');
        await submit('Cancel task');
        await submit('Archive');
        await inspect('/?archived=1');
        require(await page.locator('a[href="/t/' + task.id + '"]').count(),'archived task missing');
        await inspect('/t/' + task.id);
        await submit('Unarchive');
        await inspect('/?q=' + encodeURIComponent('Queue exercise ' + plan.seed));
        require(await page.locator('a[href="/t/' + task.id + '"]').count(),'search lost task');
      } else throw Error('unknown flow');
    }
    // Walk a different sequence through the task states each night. The
    // recorded seed also selects the exact sequence for a repair replay.
    await inspect('/');
    await page.locator('nav a.create').click();
    const sample = await queue('Local draft for session ' + plan.seed);
    const path = '/t/' + sample.id;
    let queued = true, criteria = '';
    for (const [i, choice] of plan.choices.entries()) {
      await page.setViewportSize({width:plan.widths[choice % plan.widths.length],height:844});
      await inspect(path);
      require(await input('criteria').inputValue() === criteria, 'lost criteria on revisit');
      const transition = queued ? 'Cancel task' : 'Put back in the queue';
      require(await button(transition).isVisible(), 'wrong controls after transition');
      if (choice < 35) {
        await submit(transition);
        queued = !queued;
      } else if (choice < 80) {
        criteria = 'Test ' + plan.seed + '-' + i + ' with quotes, +, &, % and ✓';
        await input('criteria').fill(criteria);
        await input('priority').fill(String(choice % 9 + 1));
        await submit('Save changes');
      } else {
        await inspect(choice % 2 ? '/workflow' : '/dashboard');
      }
    }
    await inspect(path);
    require(await input('criteria').inputValue() === criteria, 'final edit missing');
    return {steps:steps.length, touchHeights, issues:[...issues].slice(0,12), controls:[...controls].slice(0,55)};
  } catch (e) { throw Error(stage + ' — ' + e.message); }
}
