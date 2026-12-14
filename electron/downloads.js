import fs from 'fs';
import http from 'http';
import os from 'os';
import path from 'path';

export const DEFAULT_MAX_DOWNLOADS = 15;
export const DEFAULT_CONTROL_FILE = path.join(os.homedir(), '.comex', 'electron_control.json');

/**
 * Create a bounded ring buffer tracking Electron `will-download` events.
 */
export function createDownloadTracker(maxEntries = DEFAULT_MAX_DOWNLOADS) {
  const cap = Math.max(1, Number(maxEntries) || DEFAULT_MAX_DOWNLOADS);
  const entries = [];
  let seq = 0;

  function _syncItemFields(entry, item) {
    try {
      const savePath = typeof item.getSavePath === 'function' ? item.getSavePath() : '';
      if (savePath) entry.save_path = String(savePath);
    } catch {}
    try {
      const filename = typeof item.getFilename === 'function' ? item.getFilename() : '';
      if (filename) entry.filename = String(filename);
    } catch {}
    try {
      const url = typeof item.getURL === 'function' ? item.getURL() : '';
      if (url) entry.url = String(url);
    } catch {}
    try {
      const total = typeof item.getTotalBytes === 'function' ? Number(item.getTotalBytes()) : 0;
      if (Number.isFinite(total) && total >= 0) entry.total_bytes = total;
    } catch {}
    try {
      const recv = typeof item.getReceivedBytes === 'function' ? Number(item.getReceivedBytes()) : 0;
      if (Number.isFinite(recv) && recv >= 0) entry.received_bytes = recv;
    } catch {}
  }

  function trackItem(item) {
    if (!item) return null;
    seq += 1;
    const now = Date.now();
    const entry = {
      id: `dl_${seq}_${now}`,
      filename: '',
      url: '',
      save_path: '',
      total_bytes: 0,
      received_bytes: 0,
      state: 'progressing',
      started_at_ms: now,
      completed_at_ms: null,
    };
    _syncItemFields(entry, item);
    entries.push(entry);
    while (entries.length > cap) {
      entries.shift();
    }

    if (typeof item.on === 'function') {
      item.on('updated', (_event, state) => {
        _syncItemFields(entry, item);
        entry.state = state === 'interrupted' ? 'interrupted' : 'progressing';
      });
    }
    const registerDone = typeof item.once === 'function' ? item.once.bind(item) : item.on?.bind(item);
    if (typeof registerDone === 'function') {
      registerDone('done', (_event, state) => {
        _syncItemFields(entry, item);
        entry.state = String(state || 'completed');
        entry.completed_at_ms = Date.now();
      });
    }
    return entry;
  }

  function attachSession(sess) {
    if (!sess || typeof sess.on !== 'function') return () => {};
    const handler = (_event, item) => {
      trackItem(item);
    };
    sess.on('will-download', handler);
    return () => {
      if (typeof sess.off === 'function') sess.off('will-download', handler);
      else if (typeof sess.removeListener === 'function') sess.removeListener('will-download', handler);
    };
  }

  function recent(limit = 5, { sinceMs = 0, state = null } = {}) {
    const n = Math.max(0, Number(limit) || 0);
    if (n === 0) return [];
    const minTs = Number(sinceMs) || 0;
    const stateFilter = state ? String(state) : null;
    const out = [];
    for (let i = entries.length - 1; i >= 0; i -= 1) {
      const entry = entries[i];
      const ts = entry.completed_at_ms || entry.started_at_ms || 0;
      if (minTs > 0 && ts <= minTs) continue;
      if (stateFilter && entry.state !== stateFilter) continue;
      out.push({ ...entry });
      if (out.length >= n) break;
    }
    return out;
  }

  return {
    maxEntries: cap,
    trackItem,
    attachSession,
    recent,
    size: () => entries.length,
  };
}

export const DEFAULT_MAX_CLIPBOARD_BODY_BYTES = 5 * 1024 * 1024;

function _readJsonBody(req, maxBytes = DEFAULT_MAX_CLIPBOARD_BODY_BYTES) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    req.on('data', (chunk) => {
      if (settled) return;
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      total += buf.length;
      if (total > maxBytes) {
        settled = true;
        chunks.length = 0;
        const err = new Error('Payload exceeds 5 MiB limit');
        err.statusCode = 413;
        reject(err);
        req.resume();
        return;
      }
      chunks.push(buf);
    });
    req.on('end', () => {
      if (settled) return;
      settled = true;
      try {
        const raw = Buffer.concat(chunks).toString('utf8').trim();
        resolve(raw ? JSON.parse(raw) : {});
      } catch {
        const err = new Error('Invalid JSON payload');
        err.statusCode = 400;
        reject(err);
      }
    });
    req.on('error', (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    });
  });
}

/**
 * Start a lightweight loopback HTTP endpoint exposing recent Electron downloads
 * and main-process clipboard read/write.
 */
export function startDownloadsHttpServer(
  tracker,
  { controlFilePath = DEFAULT_CONTROL_FILE, host = '127.0.0.1', port = 0, clipboard = null } = {},
) {
  const server = http.createServer(async (req, res) => {
    try {
      const parsed = new URL(req.url || '/', `http://${host}`);
      if (req.method === 'GET' && parsed.pathname === '/downloads/recent') {
        const limitRaw = parsed.searchParams.get('limit');
        const sinceRaw = parsed.searchParams.get('since_ms');
        const stateRaw = parsed.searchParams.get('state');
        const limit = limitRaw == null ? 5 : Math.min(tracker.maxEntries, Math.max(0, Number(limitRaw) || 5));
        const sinceMs = sinceRaw == null ? 0 : Number(sinceRaw) || 0;
        const downloads = tracker.recent(limit, { sinceMs, state: stateRaw || null });
        const body = JSON.stringify({ ok: true, downloads });
        res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(body);
        return;
      }
      if (clipboard && parsed.pathname === '/clipboard') {
        if (req.method === 'GET') {
          const result = await clipboard.readClipboard();
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
          res.end(JSON.stringify({ ok: true, text: result.text || '', html: result.html || '' }));
          return;
        }
        if (req.method === 'POST') {
          const payload = await _readJsonBody(req, DEFAULT_MAX_CLIPBOARD_BODY_BYTES);
          const result = await clipboard.writeClipboard({
            text: payload?.text ?? '',
            html: payload?.html ?? null,
          });
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
          res.end(JSON.stringify({ ok: true, text_len: result.text_len, html_len: result.html_len }));
          return;
        }
      }
      res.writeHead(404, { 'Content-Type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify({ ok: false, error: 'not_found' }));
    } catch (err) {
      const code = Number(err?.statusCode) || 500;
      const hdrs = { 'Content-Type': 'application/json; charset=utf-8' };
      if (code === 413) hdrs.Connection = 'close';
      res.writeHead(code, hdrs);
      res.end(JSON.stringify({ ok: false, error: err?.message || String(err) }));
    }
  });

  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      server.removeListener('error', reject);
      const addr = server.address();
      const boundPort = typeof addr === 'object' && addr ? addr.port : port;
      const baseUrl = `http://${host}:${boundPort}`;
      if (controlFilePath) {
        try {
          fs.mkdirSync(path.dirname(controlFilePath), { recursive: true });
          fs.writeFileSync(
            controlFilePath,
            JSON.stringify(
              {
                pid: process.pid,
                downloads_url: `${baseUrl}/downloads/recent`,
                clipboard_url: `${baseUrl}/clipboard`,
                started_at_ms: Date.now(),
              },
              null,
              2,
            ),
            'utf8',
          );
        } catch {}
      }
      const close = () => {
        if (controlFilePath) {
          try {
            if (fs.existsSync(controlFilePath)) {
              const raw = JSON.parse(fs.readFileSync(controlFilePath, 'utf8'));
              if (raw && raw.pid === process.pid) fs.unlinkSync(controlFilePath);
            }
          } catch {}
        }
        return new Promise((done) => server.close(() => done()));
      };
      resolve({
        server,
        port: boundPort,
        url: `${baseUrl}/downloads/recent`,
        clipboardUrl: `${baseUrl}/clipboard`,
        close,
      });
    });
  });
}
