// 验证：GQ 检测详情弹窗 + 新设置项 + 台站灵敏度参数生效
const puppeteer = require(require('path').join(__dirname, '..', '..', 'video-build', 'node_modules', 'puppeteer-core'));

const mk = (uid, place, placeEn, mag, serial, adv) => ({
  uid, source: 'gq', source_name: 'GlobalQuake 全球台网', kind: 'gq', country: 'US',
  place, place_en: placeEn, mag, depth: 16.6, lat: 33.8613, lon: -118.4047,
  origin_ts: Math.floor(Date.now() / 1000) - 60, report_ts: Math.floor(Date.now() / 1000),
  serial, active: true, warn: false, final: false,
  max_intensity: '2', max_intensity_num: 2.0, intensity_est: true,
  gq_quality: 'A', gq_maxpga: 1.23, gq_adv: adv,
});
const ev1 = mk('GQ-T1', '美国 Santa Monica Bay 附近', 'Santa Monica Bay, California', 3.5, 1,
  { used: 26, total: 26, reduced: 2, correct: 26, err_depth: 35.0, err_ns: 3.6, err_ew: 4.0, err_origin: 0.9, pct: 100 });
const ev2 = mk('GQ-T2', '美国得克萨斯州西部', 'western Texas', 3.2, 1,
  { used: 18, total: 26, reduced: 1, correct: 18, err_depth: 20.0, err_ns: 2.2, err_ew: 3.1, err_origin: 0.5, pct: 96.5 });

(async () => {
  const browser = await puppeteer.launch({
    executablePath: 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    headless: false,
    args: ['--window-size=1280,860', '--window-position=40,40'],
    defaultViewport: { width: 1264, height: 800 },
  });
  const page = await browser.newPage();
  page.on('pageerror', e => console.log('[pageerror]', e.message));
  page.on('console', m => { if (m.type() === 'error') console.log('[console]', m.text().slice(0, 160)); });
  await page.goto('http://127.0.0.1:8977/login', { waitUntil: 'domcontentloaded' });
  await page.evaluate(async () => {
    await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: 'eggy', password: 'feng1988' }) });
  });
  await page.goto('http://127.0.0.1:8977/', { waitUntil: 'domcontentloaded' });
  await new Promise(r => setTimeout(r, 3500));

  // GQ 最小震级降到 1，M2.5/M1.5 才算「进行中事件」
  await page.evaluate(() => fetch('/api/settings', { method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ settings: { gqMag: 1 }, user: 'eggy' }) }));
  await new Promise(r => setTimeout(r, 1000));

  const inject = ev => page.evaluate(ev => fetch('/api/debug/eew', { method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ev }) }), ev);
  await inject(ev1);
  await new Promise(r => setTimeout(r, 2500));
  await inject(ev2);
  await new Promise(r => setTimeout(r, 3000));

  const probe = async tag => {
    const s = await page.evaluate(() => {
      const p = document.getElementById('gqPanel');
      const vis = p && !p.hidden;
      return {
        vis,
        idx: document.getElementById('gqIdx').textContent,
        mag: document.getElementById('gqMagChip').textContent,
        place: document.getElementById('gqPlaceTxt').textContent,
        ratio: document.getElementById('gqRatio').textContent,
        match: document.getElementById('gqMatch').textContent,
        edepth: document.getElementById('gqEDepth').textContent,
      };
    });
    console.log(tag, JSON.stringify(s));
    await page.screenshot({ path: 'E:/workbuddy/deepseek v4.1 flash(1017)(max)/eew/tools/gqpop_' + tag + '.png' });
  };
  await probe('a');
  await page.evaluate(() => document.getElementById('gqNext').click());
  await new Promise(r => setTimeout(r, 400));
  await probe('b');
  const st = await page.evaluate(() => {
    const ids = ['optGqPop', 'optGqHalo', 'optGqSens', 'optGqHold', 'gqSensVal', 'gqHoldVal'];
    const o = {};
    for (const id of ids) o[id] = !!document.getElementById(id);
    o.sens = window.__eew.settings.gqSens;
    o.hold = window.__eew.settings.gqHold;
    return o;
  });
  console.log('settings controls:', JSON.stringify(st));
  await browser.close();
})().catch(e => { console.error('FATAL', e); process.exit(1); });
