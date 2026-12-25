// One phone-sized browser visit. Python watches the queue between visits.
import { createRequire } from 'node:module';
import fs from 'node:fs';
const require = createRequire(new URL('../e2e/package.json', import.meta.url));
const { chromium } = require('playwright');
const args = JSON.parse(fs.readFileSync(0, 'utf8'));
const { base, cookie, operation, child, tier, target, prompt } = args;

async function visit(page) {
  async function open(path) {
    const r = await page.goto(base + path, {waitUntil:'domcontentloaded'});
    if (!r.ok() || new URL(page.url()).pathname !== path.split('#')[0]) throw Error('Could not open ' + path);
    if (await page.evaluate(() => document.documentElement.scrollWidth > 390)) {
      throw Error('Page wider than phone at ' + path);
    }
  }
  const button = name => page.getByRole('button', {name, exact:true});
  if (operation === 'explore') {
    const {explore} = await import('../e2e/explore.mjs');
    return explore(page, base, args.plan);
  } else if (operation === 'inspect') {
    await open('/');
    await page.getByRole('heading', {name:'Queue',exact:true}).waitFor();
    await open('/dashboard');
    await page.getByRole('heading', {name:'Dashboard',exact:true}).waitFor();
    await open('/workflow');
    await page.locator('svg').first().waitFor({state:'attached'});
  } else if (operation === 'submit') {
    await open('/#new-task');
    await page.fill('#prompt', prompt);
    await page.selectOption('#tier', tier);
    await page.check('#override-hours');
    if (target) {
      await page.waitForFunction(t => document.querySelector('#push_target').value === t, target);
      if (!(await page.locator('#push-status').innerText()).includes(target)) {
        throw Error('The push destination was not visible before submission');
      }
    }
    // The host may retry installation, token and repository requests before queuing.
    const response = page.waitForResponse(r => r.url() === base + '/tasks' && r.request().method() === 'POST',
                                          {timeout:115000});
    await button('Queue task').click();
    const r = await response;
    if (r.status() !== 201) throw Error((await r.json()).error || 'Submission failed');
    await page.waitForURL(url => url.searchParams.has('m'));
    const message = new URL(page.url()).searchParams.get('m');
    const queued = message.match(/^Queued #(\d+)\b/);
    if (!queued || !message.includes('Due now') || (target && !message.includes('Approved push to ' + target))) {
      throw Error('Immediate submission returned an unexpected destination or time');
    }
    return {id: Number(queued[1])};
  } else if (operation === 'result') {
    await open('/t/' + child);
    await page.locator('#live-open').click();
    await page.locator('#live-log[open]').waitFor();
    await page.waitForFunction(() => document.querySelector('#live-log pre')?.textContent?.includes('run over: done'));
  } else if (operation === 'retry') {
    await open('/t/' + child);
    await button('Run again').click();
    // The due worker can claim the retry before the new page arrives.
    if (await button('Run now').count()) await button('Run now').click();
  } else throw Error('Unknown browser step');
  return {};
}

const browser = await chromium.launch({executablePath:'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                                        chromiumSandbox:true});
try {
  const context = await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true,
                                             serviceWorkers:'block'});
  await context.addCookies([{name:cookie[0],value:cookie[1],url:base,httpOnly:true,sameSite:'Strict'}]);
  await context.route('**/*', route => {
    const r = route.request();
    if (new URL(r.url()).origin !== base) return route.abort();
    if (args.parent && r.method() === 'POST' && r.url() === base + '/tasks') {
      return route.continue({headers:{...r.headers(), 'X-Elves-Soak':args.parent}});
    }
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.name));
  const result = await visit(page);
  if (errors.length) throw Error('Browser script errors: ' + errors.join(', '));
  console.log(JSON.stringify(result));
} catch (error) {
  console.error(error.message.slice(0, 420));
  process.exitCode = 1;
} finally {
  await browser.close();
}
