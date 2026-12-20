// Browser test of the live workflow on a running task's page. It starts demo_server.py, opens
// the task, checks that only the current step glows and the rest is muted, selects the glowing
// step, and checks that the session log opens and keeps growing as the run goes on.
import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');
const python = process.env.PYTHON || (fs.existsSync(path.join(root, '.venv/bin/python')) ? path.join(root, '.venv/bin/python') : 'python3');
const shots = path.join(here, 'screenshots');
fs.mkdirSync(shots, { recursive: true });

function fail(msg) { throw new Error(msg); }
function check(cond, msg) { if (!cond) fail(msg); console.log('ok -', msg); }

const server = spawn(python, [path.join(here, 'demo_server.py'), '0', '2'], { stdio: ['ignore', 'pipe', 'pipe'] });
let browser;
const stop = () => { try { server.kill('SIGTERM'); } catch {} };
process.on('exit', stop);

try {
  const ready = await new Promise((resolve, reject) => {
    let out = '';
    const timer = setTimeout(() => reject(new Error('the demo server did not start: ' + out)), 20000);
    server.stdout.on('data', d => {
      out += d;
      const m = out.match(/READY (\d+) (\d+) (\S+)/);
      if (m) { clearTimeout(timer); resolve({ port: m[1], id: m[2], cookie: m[3] }); }
    });
    server.stderr.on('data', d => { out += d; });
    server.on('exit', code => reject(new Error(`the demo server exited ${code}: ${out}`)));
  });
  const base = `http://127.0.0.1:${ready.port}`;
  browser = await chromium.launch({ executablePath: process.env.CHROME });
  const context = await browser.newContext({ viewport: { width: 1280, height: 1100 } });
  const [name, value] = ready.cookie.split('=');
  await context.addCookies([{ name, value, url: base }]);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });

  await page.goto(`${base}/t/${ready.id}`);
  const card = page.locator('#live');
  await card.waitFor();
  check(await card.locator('h2').innerText().then(t => t.includes('Where it is now')), 'the running task shows its workflow');
  check(await page.locator('#live svg').count() === 1, 'one figure, the one for the step it is at');
  check(await page.locator('#live g.on').count() === 1, 'exactly one step is lit');

  // The lit box glows in neon; everything else is muted grey.
  const lit = page.locator('#live g.on rect, #live g.on polygon').first();
  const style = await lit.evaluate(el => { const s = getComputedStyle(el); return { stroke: s.stroke, width: s.strokeWidth, filter: s.filter }; });
  check(style.filter.includes('drop-shadow'), `the lit step glows (filter: ${style.filter.slice(0, 60)}…)`);
  check(/rgb\((0, 232, 255|57, 255, 136|255, 61, 180)\)/.test(style.stroke), `its outline is neon (${style.stroke})`);
  const muted = await page.locator('#live svg > g:not(.on)').first().evaluate(el => {
    const s = getComputedStyle(el); return { opacity: Number(s.opacity), filter: s.filter };
  });
  check(muted.opacity < 0.5 && muted.filter.includes('grayscale'), `the other steps are muted (opacity ${muted.opacity}, ${muted.filter})`);
  const lines = await page.locator('#live svg > path').first().evaluate(el => Number(getComputedStyle(el).opacity));
  check(lines < 0.5, 'the lines between steps are muted too');
  await page.screenshot({ path: path.join(shots, 'live-workflow.png'), fullPage: false });

  // The light moves as the run goes from step to step, without reloading the page.
  const first = await card.getAttribute('data-node');
  await page.evaluate(() => { window.__same = true; });
  await page.waitForFunction(n => document.getElementById('live').dataset.node !== n, first, { timeout: 15000 });
  check(await page.evaluate(() => window.__same === true), 'the page was not reloaded to move the light');
  const second = await card.getAttribute('data-node');
  check(await page.locator(`#live g[data-stage="${second}"].on`).count() === 1 &&
        await page.locator('#live g.on').count() === 1, `the light moved from ${first} to ${second}`);

  // Selecting the lit step opens the session log.
  check(!(await page.locator('#live-log').evaluate(d => d.open)), 'the session log starts closed');
  await page.locator('#live g.on').click();
  await page.waitForFunction(() => document.getElementById('live-log').open);
  check(true, 'clicking the glowing step opens the session log');
  await page.waitForFunction(() => document.getElementById('live-text').textContent.includes('== '));
  const before = await page.locator('#live-text').innerText();
  check(before.includes('plan=None exec=nano_agent'), 'the log shows the run from its start');
  await page.waitForFunction(n => document.getElementById('live-text').textContent.length > n, before.length, { timeout: 15000 });
  const after = await page.locator('#live-text').innerText();
  check(after.startsWith(before.slice(0, 200)) && after.length > before.length, 'the log grows while it is open');
  await page.screenshot({ path: path.join(shots, 'session-log.png'), fullPage: false });

  // Keyboard: close it, then open it again from the step with Enter.
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.getElementById('live-log').open);
  await page.locator('#live g.on').focus();
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => document.getElementById('live-log').open);
  check(true, 'Enter on the focused step opens the log too');
  await page.locator('#live-close').click();
  await page.waitForFunction(() => !document.getElementById('live-log').open);
  check(true, 'Close closes it');

  const phone = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  await phone.addCookies([{ name, value, url: base }]);
  const preview = await phone.newPage();
  preview.on('pageerror', e => errors.push(String(e)));
  preview.on('request', r => { if (r.url().includes('/t/0/')) errors.push('preview queried a real log'); });
  await preview.goto(base + '/workflow?preview=1');
  const toggle = preview.locator('#preview-toggle');
  await toggle.tap();
  check(await toggle.innerText() === 'Resume preview', 'preview pauses on tap');
  await preview.screenshot({path: path.join(shots, 'phone.png')});
  check(await preview.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
        'phone page fits without horizontal overflow');
  await preview.locator('#live g.on').tap();
  check(await preview.locator('#live-log').isVisible(), 'tap opens the example log');
  await preview.locator('#live-close').tap();
  await toggle.tap();
  check(await preview.locator('#live').getAttribute('data-node') === 'check', 'preview resumes and moves the light');
  const queued = await phone.request.post(base + '/tasks', {data:{prompt:'Example job',tier:'agent'}});
  check(queued.status() === 201, 'an Agent job enters the isolated queue');
  const task = await queued.json();
  await preview.goto(base + '/t/' + task.id);
  const now = preview.getByRole('button', {name:'Run now',exact:true});
  check(await now.count() === 1 && await preview.locator('input[value=override_hours]').count() === 0,
        'one Run now button on the phone');
  await now.tap();
  await preview.getByText(/Run now requested/).waitFor({timeout:5000});
  const updated = await (await phone.request.get(base + '/tasks/' + task.id, {headers:{Authorization:'Bearer demo-token-0123456789'}})).json();
  check(!!updated.override_hours && !!updated.run_after, 'one tap bypasses model hours and makes the job due');
  await phone.close();
  check(errors.length === 0, 'no script errors' + (errors.length ? ': ' + errors.join('; ') : ''));
  console.log('PASS');
} catch (err) {
  console.error('FAIL:', err.message);
  process.exitCode = 1;
} finally {
  if (browser) await browser.close();
  stop();
}
