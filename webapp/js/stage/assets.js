// Shared asset download helper (Live2D model files, 2D sprite frames): parallel fetches
// into blob: URLs with combined byte progress, so the page can show "37%（8 / 21 MB）".

function baseName(path) {
  return String(path || "").split("/").pop();
}

/** Fetch several URLs in parallel as blob: URLs, reporting combined byte progress. */
export async function fetchAsBlobUrls(urls, onProgress, signal) {
  return download(urls, onProgress, signal, true);
}

/**
 * Warm the caches for several URLs (HTTP cache: immutable; service worker: avatar bucket) with
 * combined byte progress, keeping no copy. For consumers that fetch the URLs themselves (the
 * Live2D engine): fetching blob: URLs would need `blob:` in the CSP's connect-src.
 */
export async function prefetch(urls, onProgress, signal) {
  await download(urls, onProgress, signal, false);
  return urls;
}

async function download(urls, onProgress, signal, keep) {
  const loaded = new Array(urls.length).fill(0);
  const expected = new Array(urls.length).fill(0);
  const report = () => {
    if (!onProgress) return;
    const got = loaded.reduce((a, b) => a + b, 0);
    const total = expected.reduce((a, b, i) => a + Math.max(b, loaded[i]), 0);
    onProgress(got, total);
  };
  const one = async (url, i) => {
    const res = await fetch(url, { signal });
    if (!res.ok) throw new Error(`${baseName(decodeURIComponent(url))}: HTTP ${res.status}`);
    // gzip'd responses (moc3 / json) report the decoded size separately: fetch() hands us
    // decoded bytes, so that is what the progress bar must count against.
    expected[i] = Number(res.headers.get("x-uncompressed-length")) || Number(res.headers.get("content-length")) || 0;
    const type = res.headers.get("content-type") || "application/octet-stream";
    if (!res.body || !res.body.getReader) {
      const blob = await res.blob();
      loaded[i] = blob.size;
      report();
      return keep ? URL.createObjectURL(blob) : url;
    }
    const reader = res.body.getReader();
    const chunks = [];
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (keep) chunks.push(value);
      loaded[i] += value.byteLength;
      report();
    }
    return keep ? URL.createObjectURL(new Blob(chunks, { type })) : url;
  };
  return Promise.all(urls.map(one));
}

/** Decode an image from a (blob:) URL; resolves with the HTMLImageElement. */
export function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.decoding = "async";
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error(`图片解码失败：${url}`));
    img.src = url;
  });
}
