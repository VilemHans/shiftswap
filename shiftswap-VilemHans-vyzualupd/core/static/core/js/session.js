// The server decides expiry. Reading the deadline never extends another tab's session.
(() => {
    const {url, login, user, token, idle} = document.currentScript.dataset;
    let deadline;
    let timer;
    let pending = false;
    let lastPing = Date.now();

    function schedule(seconds) {
        clearTimeout(timer);
        deadline = Date.now() + seconds * 1000;
        timer = setTimeout(() => check(false), seconds * 1000);
    }

    async function check(active) {
        if (pending) return;
        pending = true;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 8000);
        try {
            const response = await fetch(url, {
                method: active ? 'POST' : 'GET',
                credentials: 'same-origin',
                cache: 'no-store',
                headers: active ? {'X-CSRFToken': token} : {},
                signal: controller.signal,
            });
            if (response.status === 401 || response.status === 403) {
                location.replace(login);
                return;
            }
            if (!response.ok) throw new Error('Session status unavailable');
            const state = await response.json();
            if (String(state.user) !== user || state.remaining <= 0) {
                location.replace(login);
                return;
            }
            schedule(state.remaining);
        } catch {
            if (Date.now() >= deadline) location.replace(login);
        } finally {
            clearTimeout(timeout);
            pending = false;
        }
    }

    schedule(Number(idle) || 1);
    for (const event of ['pointerdown', 'keydown', 'scroll']) {
        document.addEventListener(event, e => {
            if (!e.isTrusted || document.hidden || Date.now() - lastPing < 60000) return;
            lastPing = Date.now();
            check(true);
        }, {passive: true, capture: true});
    }
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) check(false);
    });
    window.addEventListener('pageshow', event => {
        if (event.persisted) check(false);
    });
})();
