/**
 * Version-safe Electron clipboard adapter supporting both:
 *  - Classic Electron API (`clipboard.readText()`, `clipboard.readHTML()`, `clipboard.write({ text, html })`)
 *  - Newer async W3C ClipboardItem API (`await clipboard.read()`, `await clipboard.write([new ClipboardItem(...)])`)
 */

function _htmlToPlainText(html) {
  return String(html || '')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(tr|p|div|li|h[1-6]|blockquote)>/gi, '\n')
    .replace(/<t[dh][^>]*>/gi, '\t')
    .replace(/<[^>]+>/g, '')
    .replace(/\r\n/g, '\n')
    .replace(/\n\t/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

export function createClipboardAdapter(
  clipboardMod,
  {
    ClipboardItemCtor = globalThis.ClipboardItem,
    BlobCtor = globalThis.Blob,
  } = {},
) {
  if (!clipboardMod) {
    throw new Error('clipboard module is required');
  }

  const hasClassicHtml = typeof clipboardMod.readHTML === 'function';
  const hasW3cAsync = !hasClassicHtml && typeof clipboardMod.read === 'function';

  async function readClipboard() {
    if (hasW3cAsync) {
      let text = '';
      let html = '';
      const items = await clipboardMod.read();
      for (const item of items || []) {
        const types = Array.isArray(item?.types) ? item.types : [];
        if (!text && types.includes('text/plain') && typeof item.getType === 'function') {
          const blob = await item.getType('text/plain');
          text = blob && typeof blob.text === 'function' ? await blob.text() : String(blob || '');
        }
        if (!html && types.includes('text/html') && typeof item.getType === 'function') {
          const blob = await item.getType('text/html');
          html = blob && typeof blob.text === 'function' ? await blob.text() : String(blob || '');
        }
      }
      return { ok: true, text: String(text || ''), html: String(html || '') };
    }

    const text = typeof clipboardMod.readText === 'function' ? String(clipboardMod.readText() || '') : '';
    const html = typeof clipboardMod.readHTML === 'function' ? String(clipboardMod.readHTML() || '') : '';
    return { ok: true, text, html };
  }

  async function writeClipboard({ text = '', html = null } = {}) {
    const htmlStr = html != null ? String(html) : '';
    const hasHtml = html != null && htmlStr.length > 0;
    let plainText = text != null ? String(text) : '';
    if (hasHtml && !plainText) {
      plainText = _htmlToPlainText(htmlStr);
    }

    if (hasW3cAsync && typeof clipboardMod.write === 'function') {
      const makeBlob = (val, mime) =>
        typeof BlobCtor === 'function'
          ? new BlobCtor([val], { type: mime })
          : { size: val.length, type: mime, async text() { return val; } };

      const parts = {
        'text/plain': makeBlob(plainText, 'text/plain'),
      };
      if (hasHtml) {
        parts['text/html'] = makeBlob(htmlStr, 'text/html');
      }
      const entry = typeof ClipboardItemCtor === 'function' ? new ClipboardItemCtor(parts) : parts;
      await clipboardMod.write([entry]);
      return { ok: true, text_len: plainText.length, html_len: htmlStr.length };
    }

    if (typeof clipboardMod.write === 'function') {
      const payload = { text: plainText };
      if (hasHtml) payload.html = htmlStr;
      await clipboardMod.write(payload);
    } else if (hasHtml && typeof clipboardMod.writeHTML === 'function') {
      clipboardMod.writeHTML(htmlStr);
    } else if (typeof clipboardMod.writeText === 'function') {
      clipboardMod.writeText(plainText);
    } else {
      throw new Error('Electron clipboard write API unavailable');
    }

    return { ok: true, text_len: plainText.length, html_len: htmlStr.length };
  }

  return {
    mode: hasW3cAsync ? 'w3c' : 'classic',
    readClipboard,
    writeClipboard,
  };
}
