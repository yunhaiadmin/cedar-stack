// 开发截图用静态+代理服务器（仅本地截图，不入生产）：
//   - /admin/*  -> admin_frontend/dist（SPA 回退 index.html）
//   - /api/*    -> http://127.0.0.1:8001（截图后端）
// 用法：node scripts/dev/admin-shots/serve_shot.mjs [port]，默认 5174。
//   ADMIN_DIST 可另指 dist 目录。
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const PORT = Number(process.argv[2] || process.env.SHOT_PORT || 5174);
const DIST = process.env.ADMIN_DIST || path.join(ROOT, 'admin_frontend', 'dist');
const API = process.env.SHOT_API || 'http://127.0.0.1:8001';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.woff2': 'font/woff2',
  '.woff': 'font/woff',
  '.ttf': 'font/ttf',
};

const server = http.createServer((req, res) => {
  const u = new URL(req.url, 'http://x');
  if (u.pathname.startsWith('/api/')) {
    const p = http.request(API + u.pathname + u.search, {
      method: req.method,
      headers: { ...req.headers, host: '127.0.0.1:8001' },
    }, (up) => { res.writeHead(up.statusCode, up.headers); up.pipe(res); });
    p.on('error', (e) => { res.writeHead(502); res.end(String(e)); });
    req.pipe(p);
    return;
  }
  let p = u.pathname.replace(/^\/admin\//, '/');
  if (p === '/' || p === '') p = '/index.html';
  let file = path.join(DIST, decodeURIComponent(p));
  if (!fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(DIST, 'index.html');
  res.writeHead(200, { 'content-type': MIME[path.extname(file)] || 'application/octet-stream' });
  fs.createReadStream(file).pipe(res);
});

server.listen(PORT, '127.0.0.1', () => console.log(`shot server on 127.0.0.1:${PORT} (dist=${DIST})`));
