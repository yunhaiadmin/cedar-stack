// 用 CDP 驱动本机 Chromium 重拍 01 号截图（仅开发截图用，不入生产）。
// 流程：登录拿 JWT → 写 localStorage → 进 /admin/invitations → 等数据渲染 → 截图。
// 用法：CHROME=/usr/bin/chromium SHOT_PORT=5174 SHOT_OUT=/tmp/01.png \
//          node scripts/dev/admin-shots/shot_01.mjs
import { spawn } from 'node:child_process';
import fs from 'node:fs';

const CHROME = process.env.CHROME || '/usr/bin/chromium';
const PORT = 9222;
const OUT = process.env.SHOT_OUT || '/tmp/b01-statfix/01-retake.png';
const ORIGIN = `http://127.0.0.1:${process.env.SHOT_PORT || 5174}`;
const ADMIN_PASSWORD = process.env.SHOT_ADMIN_PASSWORD || 'ShotAdmin!2026';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function login() {
  const res = await fetch('http://127.0.0.1:8001/api/admin/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: 'shotadmin', password: ADMIN_PASSWORD }),
  });
  const data = await res.json();
  if (!data.access_token) throw new Error('login failed: ' + JSON.stringify(data).slice(0, 200));
  return data.access_token;
}

function wsConnect(url) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    let id = 0;
    const pending = new Map();
    ws.onopen = () => resolve({
      send: (method, params = {}) => new Promise((res2, rej2) => {
        const mid = ++id;
        pending.set(mid, { res2, rej2 });
        ws.send(JSON.stringify({ id: mid, method, params }));
      }),
      close: () => ws.close(),
    });
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && pending.has(msg.id)) {
        const { res2, rej2 } = pending.get(msg.id);
        pending.delete(msg.id);
        msg.error ? rej2(new Error(JSON.stringify(msg.error))) : res2(msg.result);
      }
    };
    ws.onerror = (e) => reject(e);
  });
}

const token = await login();
console.log('login ok, token len', token.length);

const chrome = spawn(CHROME, [
  '--headless=new', `--remote-debugging-port=${PORT}`,
  '--window-size=1440,900', '--no-sandbox', '--disable-gpu',
  '--hide-scrollbars', 'about:blank',
], { stdio: 'ignore' });

try {
  let up = false;
  for (let i = 0; i < 30; i++) {
    await sleep(500);
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/json/version`);
      if (r.ok) { up = true; break; }
    } catch { /* retry */ }
  }
  if (!up) throw new Error('chrome devtools not up');

  const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
  const page = list.find((t) => t.type === 'page');
  const cdp = await wsConnect(page.webSocketDebuggerUrl);
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width: 1440, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  // 先进同源空白页写 token，再进邀请管理页（store 启动即读 token 探 /me）
  await cdp.send('Page.navigate', { url: `${ORIGIN}/admin/` });
  await sleep(2500);
  await cdp.send('Runtime.evaluate', {
    expression: `localStorage.setItem('admin_access_token', ${JSON.stringify(token)}); 'ok'`,
    awaitPromise: true,
  });
  await cdp.send('Page.navigate', { url: `${ORIGIN}/admin/invitations` });
  // 等统计卡片渲染出数字
  let text = '';
  for (let i = 0; i < 30; i++) {
    await sleep(1000);
    const r = await cdp.send('Runtime.evaluate', {
      expression: `document.body.innerText`,
      returnByValue: true,
    });
    text = r.result.value || '';
    if (text.includes('已付费好友') && /\d+\.\d%/.test(text) && text.includes('$12.50')) break;
  }
  const mRate = text.match(/(\d+ 人 · [\d.]+%)/);
  const mCred = text.match(/\$\$?[\d.]+/g);
  console.log('stat tile conversion:', mRate ? mRate[1] : 'NOT FOUND');
  console.log('dollar amounts on page:', mCred ? [...new Set(mCred)].slice(0, 8) : 'NONE');
  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(OUT, Buffer.from(shot.data, 'base64'));
  console.log('saved', OUT, fs.statSync(OUT).size, 'bytes');
  cdp.close();
} finally {
  chrome.kill('SIGKILL');
}
