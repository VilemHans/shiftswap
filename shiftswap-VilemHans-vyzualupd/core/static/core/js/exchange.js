// Use the server clock even when a phone has a different time or timezone.
const exchangeMain = document.getElementById('dashboardMain');
let exchangeOffset = Date.parse(exchangeMain.dataset.now) - Date.now();
function exchangeTime() { return Date.now() + exchangeOffset; }

(() => {
    const refresh = document.querySelector('.market-refresh');
    const changed = document.getElementById('exchange-changed');
    changed.querySelector('button').onclick = () => location.reload();
    const toast = document.getElementById('exchangeToast');
    const notices = document.getElementById('noticePanel');
    const bell = document.getElementById('noticeBell');
    const count = document.getElementById('noticeCount');
    const list = document.getElementById('noticeList');
    const status = document.getElementById('noticeStatus');
    const readAll = document.getElementById('noticeReadAll');
    const more = document.getElementById('noticeMore');
    const recent = document.getElementById('noticeNew');
    let onlyUnread = false;
    let through = 0;
    let loading = 0;
    let changes = 0;
    const unread = document.getElementById('liveUnread');
    const offers = document.getElementById('liveOffers');
    const initialOffers = Number(offers.textContent);
    let latest = Number(notices.dataset.latest);
    let busy = false;
    let dismiss;
    refresh.querySelector('button').onclick = () => location.reload();
    toast.querySelector('button').onclick = () => { toast.hidden = true; };

    function checkDeadlines() {
        const now = exchangeTime();
        const actions = document.getElementById('modalActionContainer');
        if (Date.parse(actions?.dataset.deadline) <= now) {
            actions.textContent = 'Směna už začala. Výměna není možná.';
            delete actions.dataset.deadline;
        }
        let expired = 0;
        for (const row of document.querySelectorAll('[data-market-start]')) {
            const remaining = Date.parse(row.dataset.marketStart) - now;
            if (remaining <= 0) {
                row.remove();
                expired++;
            } else {
                row.querySelector('.exchange-urgent').hidden = remaining > 86400000;
            }
        }
        if (expired) {
            refresh.hidden = false;
            const count = document.getElementById('marketCount');
            if (count) count.textContent = Math.max(0, Number(count.textContent) - expired);
        }
        for (const row of document.querySelectorAll('[data-own-start]')) {
            if (Date.parse(row.dataset.ownStart) > now) continue;
            delete row.dataset.ownStart;
            row.querySelector('.upcoming-state').textContent = 'Probíhá';
            row.querySelector('.upcoming-toggle').textContent = 'Detail';
            row.querySelector('.upcoming-detail').textContent = 'Po začátku směny už výměna není možná.';
        }
        for (const row of document.querySelectorAll('[data-request-until]')) {
            if (Date.parse(row.dataset.requestUntil) > now) continue;
            delete row.dataset.requestUntil;
            row.querySelectorAll('form').forEach(form => form.remove());
            const progress = row.querySelector('.exchange-progress');
            (progress || row.lastElementChild).textContent = 'Výměna vypršela';
            if (progress) row.querySelector('.exchange-actions').remove();
        }
    }

    function setCount(value) {
        unread.hidden = !value;
        unread.textContent = value > 99 ? '99+' : value;
        count.textContent = value;
        readAll.hidden = !value || !through;
        bell.setAttribute('aria-label', 'Oznámení, nepřečteno ' + value);
    }

    async function historyRequest(url, options = {}) {
        const response = await fetch(url, {
            credentials: 'same-origin', cache: 'no-store', ...options,
            signal: AbortSignal.timeout(10000)
        });
        if (!response.ok || response.redirected) throw new Error();
        const data = await response.json();
        if (String(data.user) !== exchangeMain.dataset.account) throw new Error();
        return data;
    }

    async function markRead(fields, item = null, navigate = false) {
        if (notices.hasAttribute('aria-busy')) return;
        notices.setAttribute('aria-busy', 'true');
        changes++;
        try {
            const data = await historyRequest(notices.dataset.read, {
                method: 'POST',
                headers: {'X-CSRFToken': getCsrfToken(), 'Accept': 'application/json'},
                body: new URLSearchParams(fields)
            });
            setCount(data.unread);
            if (navigate) {
                location.assign('?notice=' + item.id);
                return;
            }
            if (onlyUnread) {
                await loadHistory();
            } else {
                for (const row of list.children) {
                    if (item && row.dataset.id !== String(item.id)) continue;
                    if (!item && Number(row.dataset.id) > fields.through) continue;
                    row.classList.remove('unread');
                    row.querySelector('.notice-read')?.remove();
                }
                status.textContent = '';
            }
        } catch {
            if (!notices.matches(':popover-open')) notices.showPopover();
            status.textContent = 'Změnu se nepodařilo uložit. Zkuste to znovu.';
        } finally {
            changes++;
            notices.removeAttribute('aria-busy');
        }
    }

    function targetLabel(item) {
        return item.target === 'exchange' ? 'Otevřít výměnu' : 'Otevřít směnu';
    }

    function noticeRow(item) {
        const row = document.createElement('li');
        row.dataset.id = item.id;
        row.classList.toggle('unread', !item.is_read);
        const title = document.createElement('strong');
        title.textContent = item.title;
        const message = document.createElement('p');
        message.textContent = item.message;
        const time = document.createElement('time');
        time.dateTime = item.created_at;
        time.textContent = new Date(item.created_at).toLocaleString('cs-CZ', {
            timeZone: 'Europe/Prague', day: '2-digit', month: '2-digit', year: 'numeric',
            hour: '2-digit', minute: '2-digit', hour12: false
        });
        const footer = document.createElement('div');
        footer.append(time);
        if (item.target) {
            const open = document.createElement('button');
            open.type = 'button';
            open.textContent = targetLabel(item) + ' →';
            open.onclick = () => markRead({id: item.id}, item, true);
            footer.append(open);
        }
        row.append(title, message, footer);
        if (!item.is_read) {
            const read = document.createElement('button');
            read.type = 'button';
            read.className = 'notice-read';
            read.textContent = '✓';
            read.title = 'Označit jako přečtené';
            read.setAttribute('aria-label', read.title + ' – ' + item.title);
            read.onclick = () => markRead({id: item.id}, item);
            row.append(read);
        }
        return row;
    }

    async function loadHistory(append = false) {
        const sequence = ++loading;
        const url = new URL(notices.dataset.url, location.origin);
        if (onlyUnread) url.searchParams.set('unread', '1');
        if (append && list.lastElementChild) {
            url.searchParams.set('before', list.lastElementChild.dataset.id);
        } else {
            list.replaceChildren();
            list.parentElement.scrollTop = 0;
            through = 0;
            readAll.hidden = recent.hidden = true;
        }
        status.textContent = 'Načítám oznámení…';
        more.hidden = true;
        try {
            const data = await historyRequest(url);
            if (loading !== sequence) return;
            if (!append) through = data.items[0]?.id || 0;
            latest = Math.max(latest, through);
            setCount(data.unread);
            list.append(...data.items.map(noticeRow));
            more.textContent = 'Načíst starší';
            more.hidden = !data.more;
            status.textContent = list.childElementCount ? '' :
                onlyUnread ? 'Všechna oznámení jsou přečtená.' : 'Zatím nemáte žádná oznámení.';
        } catch {
            if (loading !== sequence) return;
            status.textContent = 'Oznámení se nepodařilo načíst.';
            more.textContent = 'Zkusit znovu';
            more.hidden = false;
        }
    }

    notices.addEventListener('toggle', event => {
        if (event.newState === 'open') {
            toast.hidden = true;
            loadHistory();
        } else {
            loading++;
        }
    });
    for (const button of notices.querySelectorAll('[data-filter]')) {
        button.onclick = () => {
            onlyUnread = button.dataset.filter === 'unread';
            for (const tab of notices.querySelectorAll('[data-filter]')) {
                tab.setAttribute('aria-pressed', String(tab === button));
            }
            loadHistory();
        };
    }
    more.onclick = () => loadHistory(Boolean(list.childElementCount));
    recent.onclick = () => loadHistory();
    readAll.onclick = () => { if (through) markRead({through}); };

    function showNotice(item) {
        if (notices.matches(':popover-open')) {
            recent.textContent = 'Načíst nová oznámení';
            recent.hidden = false;
            return;
        }
        const link = toast.querySelector('a');
        link.textContent = item.target ? targetLabel(item) : 'Zobrazit oznámení';
        link.href = item.target ? '?notice=' + item.id : '#noticePanel';
        link.onclick = event => {
            event.preventDefault();
            if (item.target) markRead({id: item.id}, item, true);
            else notices.showPopover();
        };
        toast.querySelector('strong').textContent = item.title;
        toast.querySelector('p').textContent = item.message;
        toast.hidden = false;
        clearTimeout(dismiss);
        dismiss = setTimeout(() => { toast.hidden = true; }, 12000);
    }

    async function update() {
        if (document.hidden || busy) return;
        checkDeadlines();
        busy = true;
        const revision = changes;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 9000);
        try {
            const response = await fetch(exchangeMain.dataset.updates, {
                cache: 'no-store', credentials: 'same-origin', signal: controller.signal
            });
            if (!response.ok || response.redirected) return;
            const state = await response.json();
            if (String(state.user) !== exchangeMain.dataset.account) return;
            exchangeOffset = Date.parse(state.now) - Date.now();
            checkDeadlines();
            changed.hidden = state.exchanges === exchangeMain.dataset.exchanges;
            offers.hidden = !state.offers;
            offers.textContent = state.offers;
            for (const item of document.querySelectorAll('[data-offer-count]')) {
                item.textContent = state.offers;
                if (item.matches('span')) item.hidden = !state.offers;
            }
            if (state.offers !== initialOffers) refresh.hidden = false;
            const first = state.items[0];
            if (changes !== revision || notices.hasAttribute('aria-busy')) return;
            if (Number(count.textContent) !== state.unread) {
                setCount(state.unread);
                if (notices.matches(':popover-open')) {
                    recent.textContent = 'Aktualizovat seznam';
                    recent.hidden = false;
                }
            }
            if (first?.id > latest) {
                latest = first.id;
                showNotice(first);
            }
        } catch {
            // Retry on the next visible tick without clearing existing notices.
        } finally {
            clearTimeout(timeout);
            busy = false;
        }
    }

    setInterval(update, 15000);
    document.addEventListener('visibilitychange', update);
    window.addEventListener('pageshow', event => { if (event.persisted) update(); });
})();
