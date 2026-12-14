import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import {
  DEFAULT_MAX_DOWNLOADS,
  createDownloadTracker,
  startDownloadsHttpServer,
} from './downloads.js';

function makeMockDownloadItem({
  filename = 'report.pdf',
  url = 'https://example.com/report.pdf',
  savePath = '/tmp/report.pdf',
  totalBytes = 1024,
  receivedBytes = 0,
} = {}) {
  const item = new EventEmitter();
  let curSavePath = savePath;
  let curFilename = filename;
  let curReceived = receivedBytes;
  let curTotal = totalBytes;
  item.getFilename = () => curFilename;
  item.getURL = () => url;
  item.getSavePath = () => curSavePath;
  item.getTotalBytes = () => curTotal;
  item.getReceivedBytes = () => curReceived;
  item.setProgress = ({ savePath: sp, filename: fn, receivedBytes: rb, totalBytes: tb }) => {
    if (sp !== undefined) curSavePath = sp;
    if (fn !== undefined) curFilename = fn;
    if (rb !== undefined) curReceived = rb;
    if (tb !== undefined) curTotal = tb;
  };
  return item;
}

test('createDownloadTracker captures will-download, updated, and done transitions bounded at cap', () => {
  const tracker = createDownloadTracker(DEFAULT_MAX_DOWNLOADS);
  const sess = new EventEmitter();
  const detach = tracker.attachSession(sess);

  const item = makeMockDownloadItem({
    filename: 'statement.pdf',
    url: 'https://example.com/statement.pdf',
    savePath: '/Users/test/Downloads/statement.pdf.crdownload',
    totalBytes: 4096,
    receivedBytes: 512,
  });

  sess.emit('will-download', {}, item);
  let recent = tracker.recent(5);
  assert.equal(recent.length, 1);
  assert.equal(recent[0].state, 'progressing');
  assert.equal(recent[0].filename, 'statement.pdf');

  item.setProgress({
    savePath: '/Users/test/Downloads/statement.pdf',
    receivedBytes: 2048,
  });
  item.emit('updated', {}, 'progressing');
  assert.equal(tracker.recent(1)[0].received_bytes, 2048);

  item.setProgress({ receivedBytes: 4096 });
  item.emit('done', {}, 'completed');
  const completed = tracker.recent(1)[0];
  assert.equal(completed.state, 'completed');
  assert.equal(completed.save_path, '/Users/test/Downloads/statement.pdf');
  assert.equal(completed.received_bytes, 4096);
  assert.ok(completed.completed_at_ms > 0);

  for (let i = 0; i < 20; i += 1) {
    const extra = makeMockDownloadItem({ filename: `file_${i}.csv`, savePath: `/tmp/file_${i}.csv` });
    sess.emit('will-download', {}, extra);
    extra.emit('done', {}, 'completed');
  }
  assert.equal(tracker.size(), 15);
  const newest = tracker.recent(3);
  assert.deepEqual(
    newest.map((d) => d.filename),
    ['file_19.csv', 'file_18.csv', 'file_17.csv'],
  );

  detach();
});

test('startDownloadsHttpServer serves /downloads/recent and writes/cleans control file', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'comex-dl-test-'));
  const controlFile = path.join(tmpDir, 'electron_control.json');
  const tracker = createDownloadTracker(15);
  const item = makeMockDownloadItem({
    filename: 'data.csv',
    savePath: '/tmp/data.csv',
    totalBytes: 256,
    receivedBytes: 256,
  });
  tracker.trackItem(item);
  item.emit('done', {}, 'completed');

  const handle = await startDownloadsHttpServer(tracker, { controlFilePath: controlFile, port: 0 });
  try {
    assert.ok(fs.existsSync(controlFile));
    const meta = JSON.parse(fs.readFileSync(controlFile, 'utf8'));
    assert.equal(meta.downloads_url, handle.url);

    const resp = await fetch(`${handle.url}?limit=5&state=completed`);
    assert.equal(resp.status, 200);
    const payload = await resp.json();
    assert.equal(payload.ok, true);
    assert.equal(payload.downloads.length, 1);
    assert.equal(payload.downloads[0].filename, 'data.csv');
    assert.equal(payload.downloads[0].save_path, '/tmp/data.csv');
  } finally {
    await handle.close();
    assert.equal(fs.existsSync(controlFile), false);
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
