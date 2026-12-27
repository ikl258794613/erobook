/* erobook 唯讀版的離線快取。
   有網路時拿最新的程式，沒網路（或等超過 4 秒）才用上次存下來的。
   只處理本站自己的檔案；使用者匯入的資料不經過這裡。 */
const CACHE = 'erobook-v1';
const FILES = ['./', 'manifest.webmanifest', 'icon.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  const fresh = fetch(e.request).then(res => {
    if (res.ok) {
      const copy = res.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
    }
    return res;
  });
  const slow = new Promise((_, reject) => setTimeout(reject, 4000));
  e.respondWith(
    Promise.race([fresh, slow])
      .catch(() => caches.match(e.request, { ignoreSearch: true }))
      .then(res => res || caches.match('./'))
      .then(res => res || fresh));
});
