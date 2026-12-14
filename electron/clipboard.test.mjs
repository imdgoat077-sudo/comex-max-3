import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { createClipboardAdapter } from './clipboard.js';
import { createDownloadTracker, startDownloadsHttpServer } from './downloads.js';

test('createClipboardAdapter handles classic Electron sync API and HTML plain-text fallback', async () => {
  let storedText = 'initial';
  let storedHtml = '<b>initial</b>';
  let writeCalls = 0;

  const classicMock = {
    readText: () => storedText,
    readHTML: () => storedHtml,
    write: ({ text = '', html = '' } = {}) => {
      writeCalls += 1;
      storedText = text;
      storedHtml = html;
    },
  };

  const adapter = createClipboardAdapter(classicMock);
  assert.equal(adapter.mode, 'classic');
  assert.deepEqual(await adapter.readClipboard(), { ok: true, text: 'initial', html: '<b>initial</b>' });

  const w1 = await adapter.writeClipboard({ text: 'A\tB\n1\t2', html: '<table><tr><td>A</td><td>B</td></tr></table>' });
  assert.equal(w1.ok, true);
  assert.equal(w1.text_len, 7);
  assert.equal(writeCalls, 1);
  assert.deepEqual(await adapter.readClipboard(), {
    ok: true,
    text: 'A\tB\n1\t2',
    html: '<table><tr><td>A</td><td>B</td></tr></table>',
  });

  // HTML-only write populates plain-text fallback automatically
  const w2 = await adapter.writeClipboard({ html: '<p>Hello <b>World</b></p>' });
  assert.equal(w2.ok, true);
  assert.ok(w2.text_len > 0);
  const r2 = await adapter.readClipboard();
  assert.equal(r2.html, '<p>Hello <b>World</b></p>');
  assert.equal(r2.text, 'Hello World');
});

test('createClipboardAdapter handles async W3C ClipboardItem API', async () => {
  class MockClipboardItem {
    constructor(parts) {
      this._parts = parts;
      this.types = Object.keys(parts);
    }
    async getType(mime) {
      return this._parts[mime];
    }
  }

  let items = [
    new MockClipboardItem({
      'text/plain': new Blob(['hello'], { type: 'text/plain' }),
      'text/html': new Blob(['<em>hello</em>'], { type: 'text/html' }),
    }),
  ];

  const w3cMock = {
    read: async () => items,
    write: async (nextItems) => {
      items = nextItems;
    },
  };

  const adapter = createClipboardAdapter(w3cMock, { ClipboardItemCtor: MockClipboardItem });
  assert.equal(adapter.mode, 'w3c');
  assert.deepEqual(await adapter.readClipboard(), { ok: true, text: 'hello', html: '<em>hello</em>' });

  const w = await adapter.writeClipboard({ text: 'row1\tval1', html: '<p>row1 val1</p>' });
  assert.deepEqual(w, { ok: true, text_len: 9, html_len: 16 });
  assert.deepEqual(await adapter.readClipboard(), { ok: true, text: 'row1\tval1', html: '<p>row1 val1</p>' });
});

test('loopback server serves GET/POST /clipboard, writes clipboard_url, and enforces 5 MiB limit', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'comex-cb-test-'));
  const controlFile = path.join(tmpDir, 'electron_control.json');
  let curText = '';
  let curHtml = '';
  const clipboard = createClipboardAdapter({
    readText: () => curText,
    readHTML: () => curHtml,
    write: ({ text = '', html = '' } = {}) => {
      curText = text;
      curHtml = html;
    },
  });
  const tracker = createDownloadTracker(15);
  const handle = await startDownloadsHttpServer(tracker, { controlFilePath: controlFile, port: 0, clipboard });
  try {
    const meta = JSON.parse(fs.readFileSync(controlFile, 'utf8'));
    assert.equal(meta.clipboard_url, handle.clipboardUrl);

    const postResp = await fetch(handle.clipboardUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'c1\tc2\nv1\tv2', html: '<b>c1</b>' }),
    });
    assert.equal(postResp.status, 200);
    assert.deepEqual(await postResp.json(), { ok: true, text_len: 11, html_len: 9 });

    const getResp = await fetch(handle.clipboardUrl);
    assert.equal(getResp.status, 200);
    assert.deepEqual(await getResp.json(), { ok: true, text: 'c1\tc2\nv1\tv2', html: '<b>c1</b>' });

    const tooBig = await fetch(handle.clipboardUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'x'.repeat(5 * 1024 * 1024 + 64) }),
    });
    assert.equal(tooBig.status, 413);
  } finally {
    await handle.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
