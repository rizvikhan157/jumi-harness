// Desktop / CI proof driver: a real live web preview in headless Chrome.
//
// Jumi-original stdlib-only harness (Node built-ins + the Chrome DevTools
// Protocol over the built-in WebSocket). It is the desktop stand-in for the
// on-device Android WebView driver (PocketProofWebDriver.kt); both speak the
// same newline-JSON protocol to pocket_runtime/proof.py:
//
//   {"cmd":"begin","workspace":"<abs dir>","entry":"index.html"}
//   {"cmd":"step","action":"click","text":"Save"}
//   {"cmd":"step","action":"click_selector","selector":"#save"}
//   {"cmd":"step","action":"expect_text","text":"Saved"}
//   {"cmd":"snapshot"}   -> {dom_text, console, screenshot_b64}
//   {"cmd":"end"}
//
// The preview serves the workspace over 127.0.0.1 only and Chrome is started
// with every host except 127.0.0.1 mapped to NOTFOUND, so the page cannot
// reach the network. No Chrome -> {"ok":false,"reason":"chrome_unavailable"}
// and the caller fails closed as proof-unavailable.

import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { readFileSync, existsSync, mkdtempSync, rmSync, statSync, realpathSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { extname, join, resolve, sep } from 'node:path';
import readline from 'node:readline';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.htm': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.txt': 'text/plain; charset=utf-8',
};
const MAX_SERVE_BYTES = 1024 * 1024;
const MAX_CONSOLE_LINES = 40;
const MAX_DOM_CHARS = 20000;

function findChrome() {
  const candidates = [
    process.env.CHROME_BIN,
    '/opt/google/chrome/chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ].filter(Boolean);
  for (const path of candidates) {
    try {
      if (existsSync(path) && statSync(path).isFile()) return path;
    } catch { /* keep looking */ }
  }
  return '';
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

class LivePreview {
  constructor() {
    this.server = null;
    this.chrome = null;
    this.ws = null;
    this.sessionId = '';
    this.profileDir = '';
    this.pending = new Map();
    this.nextId = 1;
    this.consoleLines = [];
    this.loaded = false;
    this.origin = '';
  }

  startServer(workspace, entry) {
    const root = realpathSync(resolve(workspace));
    this.server = createServer((req, res) => {
      try {
        const url = new URL(req.url || '/', 'http://127.0.0.1');
        if (url.pathname === '/favicon.ico') {
          res.writeHead(204); res.end(); return;
        }
        const rel = decodeURIComponent(url.pathname).replace(/^\/+/, '') || entry;
        const target = resolve(join(root, rel));
        if (target !== root && !target.startsWith(root + sep)) {
          res.writeHead(403); res.end('forbidden'); return;
        }
        if (!existsSync(target) || !statSync(target).isFile()) {
          res.writeHead(404); res.end('not found'); return;
        }
        if (statSync(target).size > MAX_SERVE_BYTES) {
          res.writeHead(413); res.end('too large'); return;
        }
        const body = readFileSync(target);
        res.writeHead(200, {
          'content-type': MIME[extname(target).toLowerCase()] || 'application/octet-stream',
          'cache-control': 'no-store',
        });
        res.end(body);
      } catch {
        res.writeHead(500); res.end('error');
      }
    });
    return new Promise((ok, fail) => {
      this.server.once('error', fail);
      this.server.listen(0, '127.0.0.1', () => {
        const port = this.server.address().port;
        this.origin = `http://127.0.0.1:${port}`;
        ok(`${this.origin}/${entry}`);
      });
    });
  }

  async launchChrome() {
    const bin = findChrome();
    if (!bin) throw new Error('chrome_unavailable');
    this.profileDir = mkdtempSync(join(tmpdir(), 'jumi-proof-chrome-'));
    const args = [
      '--headless=new',
      '--remote-debugging-port=0',
      `--user-data-dir=${this.profileDir}`,
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-gpu',
      '--disable-extensions',
      '--disable-background-networking',
      '--disable-component-update',
      '--disable-sync',
      '--metrics-recording-only',
      '--mute-audio',
      '--window-size=480,900',
      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
      'about:blank',
    ];
    if (process.env.CHROME_NO_SANDBOX === '1' || process.getuid?.() === 0) {
      args.unshift('--no-sandbox');
    }
    this.chrome = spawn(bin, args, { stdio: ['ignore', 'ignore', 'pipe'] });
    const wsUrl = await new Promise((ok, fail) => {
      let buf = '';
      const timer = setTimeout(() => fail(new Error('chrome_start_timeout')), 15000);
      this.chrome.stderr.on('data', (chunk) => {
        buf += chunk.toString();
        const m = buf.match(/DevTools listening on (ws:\/\/\S+)/);
        if (m) { clearTimeout(timer); ok(m[1]); }
      });
      this.chrome.once('exit', () => { clearTimeout(timer); fail(new Error('chrome_exited')); });
    });
    await this.connect(wsUrl);
  }

  connect(wsUrl) {
    return new Promise((ok, fail) => {
      this.ws = new WebSocket(wsUrl);
      this.ws.addEventListener('open', () => ok());
      this.ws.addEventListener('error', () => fail(new Error('cdp_connect_failed')));
      this.ws.addEventListener('message', (event) => this.onMessage(event.data));
    });
  }

  onMessage(raw) {
    let msg;
    try { msg = JSON.parse(typeof raw === 'string' ? raw : raw.toString()); } catch { return; }
    if (msg.id && this.pending.has(msg.id)) {
      const { resolve: res, reject: rej } = this.pending.get(msg.id);
      this.pending.delete(msg.id);
      if (msg.error) rej(new Error(msg.error.message || 'cdp_error'));
      else res(msg.result || {});
      return;
    }
    if (msg.method === 'Page.loadEventFired') this.loaded = true;
    if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params?.exceptionDetails || {};
      const text = d.exception?.description || d.text || 'uncaught exception';
      this.consoleLines.push(`exception: ${String(text).split('\n')[0].slice(0, 240)}`);
    } else if (msg.method === 'Runtime.consoleAPICalled') {
      const type = msg.params?.type || 'log';
      const text = (msg.params?.args || [])
        .map((a) => (a.value !== undefined ? String(a.value) : a.description || a.type || ''))
        .join(' ').slice(0, 240);
      this.consoleLines.push(`${type}: ${text}`);
    } else if (msg.method === 'Log.entryAdded') {
      const e = msg.params?.entry || {};
      if (e.level === 'error' || e.level === 'warning') {
        this.consoleLines.push(`${e.level}: ${String(e.text || '').slice(0, 240)}`);
      }
    }
    if (this.consoleLines.length > MAX_CONSOLE_LINES) {
      this.consoleLines.splice(0, this.consoleLines.length - MAX_CONSOLE_LINES);
    }
  }

  send(method, params = {}, useSession = true) {
    const id = this.nextId++;
    const payload = { id, method, params };
    if (useSession && this.sessionId) payload.sessionId = this.sessionId;
    return new Promise((res, rej) => {
      this.pending.set(id, { resolve: res, reject: rej });
      this.ws.send(JSON.stringify(payload));
    });
  }

  async evaluate(expression) {
    const r = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (r.exceptionDetails) {
      return { threw: true, value: r.exceptionDetails.text || 'evaluate_threw' };
    }
    return { threw: false, value: r.result ? r.result.value : undefined };
  }

  async begin(workspace, entry) {
    const url = await this.startServer(workspace, entry);
    await this.launchChrome();
    const target = await this.send('Target.createTarget', { url: 'about:blank' }, false);
    const attached = await this.send('Target.attachToTarget', { targetId: target.targetId, flatten: true }, false);
    this.sessionId = attached.sessionId;
    await this.send('Page.enable');
    await this.send('Runtime.enable');
    await this.send('Log.enable');
    this.loaded = false;
    await this.send('Page.navigate', { url });
    const deadline = Date.now() + 10000;
    while (!this.loaded && Date.now() < deadline) await sleep(50);
    await sleep(120); // let deferred exception events arrive
    return { ok: true, url, loaded: this.loaded };
  }

  async step(request) {
    const action = String(request.action || '');
    if (action === 'click') {
      const text = String(request.text || '');
      const expr = `(() => {
        const wanted = ${JSON.stringify(text)}.trim();
        const nodes = Array.from(document.querySelectorAll('button, a, input[type=submit], input[type=button], [role=button], [onclick], summary, label'));
        const norm = (n) => (n.innerText || n.value || n.textContent || '').replace(/\\s+/g, ' ').trim();
        const exact = nodes.find((n) => norm(n) === wanted);
        const el = exact || nodes.find((n) => norm(n).includes(wanted));
        if (!el) return { ok: false, reason: 'element_not_found' };
        el.click();
        return { ok: true, reason: 'ok' };
      })()`;
      const r = await this.evaluate(expr);
      await sleep(150);
      if (r.threw) return { ok: false, reason: 'step_script_failed' };
      return r.value;
    }
    if (action === 'click_selector') {
      const selector = String(request.selector || '');
      const expr = `(() => {
        let el = null;
        try { el = document.querySelector(${JSON.stringify(selector)}); } catch (e) { return { ok: false, reason: 'bad_selector' }; }
        if (!el) return { ok: false, reason: 'element_not_found' };
        el.click();
        return { ok: true, reason: 'ok' };
      })()`;
      const r = await this.evaluate(expr);
      await sleep(150);
      if (r.threw) return { ok: false, reason: 'step_script_failed' };
      return r.value;
    }
    if (action === 'expect_text') {
      const text = String(request.text || '');
      const expr = `(() => {
        const body = (document.body ? (document.body.innerText || document.body.textContent || '') : '').replace(/\\s+/g, ' ').trim();
        const wanted = ${JSON.stringify(text)}.replace(/\\s+/g, ' ').trim();
        return wanted && body.includes(wanted) ? { ok: true, reason: 'ok' } : { ok: false, reason: 'text_not_found' };
      })()`;
      const r = await this.evaluate(expr);
      if (r.threw) return { ok: false, reason: 'step_script_failed' };
      return r.value;
    }
    return { ok: false, reason: 'unknown_action' };
  }

  async snapshot() {
    const dom = await this.evaluate(
      "(() => { const t = document.body ? (document.body.innerText || document.body.textContent || '') : ''; return t.slice(0, " + MAX_DOM_CHARS + "); })()",
    );
    let screenshot = '';
    try {
      const shot = await this.send('Page.captureScreenshot', { format: 'png' });
      screenshot = shot.data || '';
    } catch { screenshot = ''; }
    return {
      ok: true,
      dom_text: dom.threw ? '' : String(dom.value ?? ''),
      console: this.consoleLines.slice(),
      screenshot_b64: screenshot,
      url: this.origin,
    };
  }

  async end() {
    try { if (this.ws) this.ws.close(); } catch { /* ignore */ }
    try { if (this.chrome) this.chrome.kill('SIGKILL'); } catch { /* ignore */ }
    try { if (this.server) await new Promise((r) => this.server.close(r)); } catch { /* ignore */ }
    try { if (this.profileDir) rmSync(this.profileDir, { recursive: true, force: true }); } catch { /* ignore */ }
    this.ws = null; this.chrome = null; this.server = null;
    return { ok: true };
  }
}

let live = null;

async function handle(request) {
  const cmd = String(request.cmd || '');
  if (cmd === 'ping') return { ok: true, chrome: Boolean(findChrome()) };
  if (cmd === 'begin') {
    if (live) { await live.end(); live = null; }
    live = new LivePreview();
    try {
      const workspace = String(request.workspace || '');
      const entry = String(request.entry || 'index.html');
      if (!workspace || !existsSync(join(workspace, entry))) {
        await live.end(); live = null;
        return { ok: false, reason: 'preview_entry_not_found' };
      }
      return await live.begin(workspace, entry);
    } catch (err) {
      const reason = err && err.message === 'chrome_unavailable'
        ? 'chrome_unavailable' : 'preview_start_failed';
      if (live) { try { await live.end(); } catch { /* ignore */ } }
      live = null;
      return { ok: false, reason };
    }
  }
  if (cmd === 'step') {
    if (!live) return { ok: false, reason: 'no_live_preview' };
    try { return await live.step(request); } catch { return { ok: false, reason: 'step_failed' }; }
  }
  if (cmd === 'snapshot') {
    if (!live) return { ok: false, reason: 'no_live_preview' };
    try { return await live.snapshot(); } catch { return { ok: false, reason: 'snapshot_failed' }; }
  }
  if (cmd === 'end') {
    if (live) { const out = await live.end(); live = null; return out; }
    return { ok: true };
  }
  return { ok: false, reason: 'unknown_cmd' };
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
let chain = Promise.resolve();
rl.on('line', (line) => {
  if (!line.trim()) return;
  chain = chain.then(async () => {
    let request;
    try { request = JSON.parse(line); } catch {
      process.stdout.write(JSON.stringify({ ok: false, reason: 'bad_json' }) + '\n');
      return;
    }
    const reply = await handle(request);
    process.stdout.write(JSON.stringify(reply) + '\n');
  });
});
rl.on('close', () => {
  chain.then(async () => {
    if (live) { try { await live.end(); } catch { /* ignore */ } }
    process.exit(0);
  });
});
