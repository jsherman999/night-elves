// Host-only Pages check. Never use a browser profile, executable or test from the agent.
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import {strict as assert} from 'node:assert';

const base = 'https://jsherman999.github.io/panzer-war/';
const [tools, expected, input] = process.argv.slice(2);
const {chromium} = createRequire(tools + '/package.json')('playwright-core');
const cases = JSON.parse(input);
assert(/^[0-9a-f]{40}$/.test(expected) && cases.length > 0);
const browser = await chromium.launch({
  executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  chromiumSandbox: true, headless: true,
});

async function replay([id, seed, winner], mobile) {
  assert(/^s\d+$/.test(id) && Number.isSafeInteger(seed));
  const context = await browser.newContext({
    serviceWorkers: 'block',
    viewport: mobile ? {width:390,height:844} : {width:1440,height:960},
    isMobile: mobile, hasTouch: mobile,
  });
  await context.route('**/*', route => route.request().url().startsWith(base)
    ? route.continue() : route.abort());
  const page = await context.newPage();
  const errors = [], responses = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('response', r => {
    if (['document','script','stylesheet'].includes(r.request().resourceType())) responses.push(r);
  });
  // Observe the real game's saves without modifying the simulation or timing.
  await page.addInitScript(() => {
    window.observed = [];
    const save = Storage.prototype.setItem;
    Storage.prototype.setItem = function(k,v) {
      if (k === 'panzerwar.save.v1') {
        const {g} = JSON.parse(v);
        const counts = {...g.wrecks};
        for (const u of g.units) if (!u.loadedOn) {
          const key = [u.hex.q, u.hex.r].join(',');
          counts[key] = (counts[key] || 0) + 1;
        }
        window.observed.push({id:g.scenarioId, max:Math.max(0,...Object.values(counts)), winner:g.winner});
      }
      return save.apply(this, arguments);
    };
  });
  const suffix = '?release=' + expected + '&t=' + Date.now();
  const receipt = await context.request.get(base + 'build.json' + suffix, {maxRedirects:0, timeout:15000});
  assert(receipt.ok(), 'Pages receipt unavailable');
  const manifest = await receipt.json();
  assert.equal(manifest.revision, expected, 'Pages still serving a different revision');
  const response = await page.goto(base + suffix, {waitUntil:'networkidle', timeout:20000});
  assert(response.ok() && responses.some(r => r.request().resourceType() === 'script'));
  for (const r of responses) {
    const file = r.url().slice(base.length).split('?')[0] || 'index.html';
    assert(r.ok() && r.url().startsWith(base));
    assert.equal(createHash('sha256').update(await r.body()).digest('hex'), manifest.sha256[file],
                 'Pages asset differs from the deployment record');
  }
  await page.getByTestId('sc-' + id).click();
  await page.getByLabel('Watch computer vs computer').check();
  await page.getByLabel('Dice seed').fill(String(seed));
  await page.getByTestId('start').click();
  await page.getByTestId('gameover').waitFor({timeout:100000});
  const games = await page.evaluate(() => window.observed);
  assert(games.length && games.every(g => g.id === id && g.max <= 4), 'Invalid board in browser');
  assert.equal(games.at(-1).winner, winner, 'Unexpected live result');
  assert.equal(errors.length, 0, 'JavaScript error during battle');
  await context.close();
  return [id,seed,winner];
}
try {
  const games = await Promise.all([replay(cases[0],true), replay(cases.at(-1),false)]);
  console.log(JSON.stringify({revision:expected,games}));
} finally {
  await browser.close();
}
