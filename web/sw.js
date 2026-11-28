/* LAser 的 Service Worker：只为了让 PWA 可安装，不做离线缓存。
   本应用的所有能力都在电脑后端，缓存页面只会让用户看到过期界面。 */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
// Chrome 的可安装性要求存在 fetch handler；这里不 respondWith，交给浏览器正常处理。
self.addEventListener("fetch", () => {});
