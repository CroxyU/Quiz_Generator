// Минимальный клиент Chrome DevTools Protocol без зависимостей (нужен Node.js 22+ — там есть WebSocket и fetch).
import { spawn } from 'node:child_process';
import { existsSync, mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

export const sleep = ms => new Promise(r => setTimeout(r, ms));

function findChrome() {
  const candidates = [
    process.env.CHROME_PATH,
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ].filter(Boolean);
  const found = candidates.find(p => existsSync(p));
  if (!found) throw new Error('Chrome/Edge не найден — задайте путь в переменной CHROME_PATH');
  return found;
}

async function connectWs(url) {
  const ws = new WebSocket(url);
  await new Promise((resolve, reject) => { ws.addEventListener('open', resolve, { once: true }); ws.addEventListener('error', reject, { once: true }); });
  return ws;
}

class Session {
  constructor(ws, onEvent) {
    this.ws = ws; this.id = 0; this.pending = new Map();
    ws.addEventListener('message', e => {
      const m = JSON.parse(e.data);
      if (m.id && this.pending.has(m.id)) {
        const { res, rej } = this.pending.get(m.id); this.pending.delete(m.id);
        m.error ? rej(new Error(JSON.stringify(m.error))) : res(m.result);
      } else if (onEvent) onEvent(m);
    });
  }
  send(method, params = {}) {
    return new Promise((res, rej) => { const id = ++this.id; this.pending.set(id, { res, rej }); this.ws.send(JSON.stringify({ id, method, params })); });
  }
}

export class Browser {
  static async launch() {
    const profile = mkdtempSync(path.join(tmpdir(), 'quiz_chrome_'));
    const port = 9300 + Math.floor(Math.random() * 500);
    const proc = spawn(findChrome(), ['--headless=new', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`,
      '--no-first-run', '--disable-gpu', '--window-size=1280,1100', 'about:blank'], { stdio: 'ignore' });
    let page = null;
    for (let i = 0; i < 100 && !page; i++) {
      try { page = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find(t => t.type === 'page'); } catch { /* запускается */ }
      if (!page) await sleep(150);
    }
    if (!page) throw new Error('Chrome DevTools не ответил');
    const version = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
    const browser = new Browser(proc, profile);
    browser.errors = [];
    browser.browserSession = new Session(await connectWs(version.webSocketDebuggerUrl));
    browser.session = new Session(await connectWs(page.webSocketDebuggerUrl), m => browser.onEvent(m));
    for (const domain of ['Runtime', 'Log', 'Page', 'DOM', 'Network']) await browser.session.send(domain + '.enable');
    return browser;
  }
  constructor(proc, profile) { this.proc = proc; this.profile = profile; }
  onEvent(m) {
    if (m.method === 'Runtime.exceptionThrown') this.errors.push('EXC ' + (m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
    if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') this.errors.push('console.error ' + m.params.args.map(a => a.value ?? a.description).join(' '));
    if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') this.errors.push('log ' + m.params.entry.text + ' ' + (m.params.entry.url || ''));
  }
  send(method, params) { return this.session.send(method, params); }
  async ev(expr) {
    const r = await this.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error('eval: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text) + '\n' + expr.slice(0, 300));
    return r.result.value;
  }
  async waitFor(expr, label, ms = 20000) {
    const t = Date.now();
    while (Date.now() - t < ms) { try { if (await this.ev(expr)) return true; } catch { /* страница перерисовывается */ } await sleep(80); }
    throw new Error('timeout: ' + label);
  }
  async navigate(url) { await this.send('Page.navigate', { url }); }
  async reload() { await this.send('Page.reload'); await sleep(300); }
  async shot(dir, name) { const r = await this.send('Page.captureScreenshot', { format: 'png' }); writeFileSync(path.join(dir, name), Buffer.from(r.data, 'base64')); }
  setVal(sel, v) {
    return this.ev(`(()=>{const el=document.querySelector(${JSON.stringify(sel)}); if(!el) throw new Error('нет ${sel}'); el.value=${JSON.stringify(v)}; el.dispatchEvent(new Event('input',{bubbles:true})); el.dispatchEvent(new Event('change',{bubbles:true})); return true;})()`);
  }
  click(sel) { return this.ev(`(()=>{const el=document.querySelector(${JSON.stringify(sel)}); if(!el) throw new Error('нет ${sel}'); el.click(); return true;})()`); }
  text(sel) { return this.ev(`document.querySelector(${JSON.stringify(sel)})?.textContent?.replace(/\\s+/g,' ').trim() ?? null`); }
  count(sel) { return this.ev(`document.querySelectorAll(${JSON.stringify(sel)}).length`); }
  go(hash) { return this.ev(`location.hash=${JSON.stringify(hash)}; true`); }
  async setFiles(selector, files) {
    const { root } = await this.send('DOM.getDocument', { depth: 1 });
    const { nodeId } = await this.send('DOM.querySelector', { nodeId: root.nodeId, selector });
    await this.send('DOM.setFileInputFiles', { files, nodeId });
  }
  center(sel) {
    return this.ev(`(()=>{const el=document.querySelector(${JSON.stringify(sel)}); el.scrollIntoView({block:'center'}); const r=el.getBoundingClientRect(); return {x:r.x+r.width/2, y:r.y+r.height/2};})()`);
  }
  mouse(type, x, y) { return this.send('Input.dispatchMouseEvent', { type, x, y, button: 'left', buttons: type === 'mouseReleased' ? 0 : 1, clickCount: 1 }); }
  setOffline(offline) {
    return this.send('Network.emulateNetworkConditions', { offline, latency: 0, downloadThroughput: -1, uploadThroughput: -1 });
  }
  allowDownloads(dir) { return this.browserSession.send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: dir, eventsEnabled: false }); }
  close() { try { this.session.ws.close(); this.browserSession.ws.close(); } catch { /* уже закрыто */ } this.proc.kill(); }
}
