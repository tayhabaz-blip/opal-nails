// התראות לטלפון. הקובץ הזה רץ ברקע גם כשהאתר סגור, ומציג את הבאנר כשהשרת שולח עדכון.
self.addEventListener('install', function () { self.skipWaiting() });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()) });

self.addEventListener('push', function (e) {
  var d = {};
  try { d = e.data ? e.data.json() : {} } catch (x) { d = { body: e.data && e.data.text() } }
  var show = self.registration.showNotification(d.title || 'Nail Studio by Opal', {
    body: d.body || '', icon: '/img/icon-192.png', badge: '/img/badge-72.png', dir: 'rtl', lang: 'he',
    tag: d.tag || undefined, renotify: !!d.tag, vibrate: [120, 60, 120], data: { url: d.url || '/' }
  });
  // אם הניהול פתוח עכשיו, הוא מתעדכן מיד ומציג באנר משלו
  var tell = self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (cs) {
    cs.forEach(function (c) { c.postMessage({ type: 'push', d: d }) })
  });
  e.waitUntil(Promise.all([show, tell]));
});

self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (cs) {
    for (var i = 0; i < cs.length; i++) {
      if ('focus' in cs[i]) { cs[i].postMessage({ type: 'open', url: url }); return cs[i].focus() }
    }
    return self.clients.openWindow(url);
  }));
});
