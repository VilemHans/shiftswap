// Do not store authenticated pages, API responses, or login links in Cache Storage.
self.addEventListener('fetch', event => {
    const request = event.request;
    if (request.method !== 'GET' || request.mode !== 'navigate' ||
        new URL(request.url).origin !== self.location.origin) return;
    event.respondWith(fetch(request).catch(() => new Response(
        '<!doctype html><html lang="cs"><meta charset="utf-8">' +
        '<meta name="viewport" content="width=device-width, initial-scale=1">' +
        '<title>ShiftSwap · Offline</title><body style="font:1rem system-ui;max-width:28rem;margin:15vh auto;padding:1rem">' +
        '<h1>ShiftSwap</h1><h2>Jste offline</h2>' +
        '<p>Pro aktuální rozvrh a výměnu směn potřebujete připojení.</p>' +
        '<a href="/">Zkusit znovu</a></body></html>',
        {status: 503, headers: {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'}}
    )));
});
