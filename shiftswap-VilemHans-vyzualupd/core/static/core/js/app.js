let calendarInstance = null;
let isDrawerOpen = false;
let pendingConfirmForm = null;

function toggleTheme() {
    const html = document.documentElement;
    const isDark = html.classList.contains('dark');
    if (isDark) {
        html.classList.remove('dark');
        localStorage.setItem('shift_swap_theme', 'light');
    } else {
        html.classList.add('dark');
        localStorage.setItem('shift_swap_theme', 'dark');
    }
    if (calendarInstance) {
        requestAnimationFrame(() => {
            calendarInstance.render();
        });
    }
}

function fillCredentials(companyCode, username, password) {
    const c = document.getElementById('id_company_code');
    const u = document.getElementById('id_username');
    const p = document.getElementById('id_password');
    if (c) c.value = companyCode;
    if (u) u.value = username;
    if (p) p.value = password;
}

function togglePasswordVisibility() {
    const password = document.getElementById('id_password');
    const button = document.getElementById('togglePasswordBtn');
    if (!password || !button) return;

    const showPassword = password.type === 'password';
    password.type = showPassword ? 'text' : 'password';
    button.setAttribute('aria-pressed', String(showPassword));
    button.setAttribute('aria-label', showPassword ? 'Skrýt heslo' : 'Zobrazit heslo');
    button.classList.toggle('is-visible', showPassword);
}

function openDrawer() {
    const drawerOverlay = document.getElementById('drawerOverlay');
    const drawerSidebar = document.getElementById('drawerSidebar');
    const drawerToggleBtn = document.getElementById('drawerToggleBtn');
    if (!drawerOverlay || !drawerSidebar || !drawerToggleBtn) return;

    drawerOverlay.classList.remove('opacity-0', 'pointer-events-none');
    drawerOverlay.classList.add('opacity-100');
    drawerSidebar.inert = false;
    drawerToggleBtn.setAttribute('aria-expanded', 'true');
    document.body.classList.add('overflow-hidden');
    isDrawerOpen = true;
}

function closeDrawer() {
    const drawerOverlay = document.getElementById('drawerOverlay');
    const drawerSidebar = document.getElementById('drawerSidebar');
    const drawerToggleBtn = document.getElementById('drawerToggleBtn');
    if (!drawerOverlay || !drawerSidebar || !drawerToggleBtn) return;

    drawerOverlay.classList.remove('opacity-100');
    drawerOverlay.classList.add('opacity-0', 'pointer-events-none');
    drawerSidebar.inert = true;
    drawerToggleBtn.focus({preventScroll: true});
    drawerToggleBtn.setAttribute('aria-expanded', 'false');
    document.body.classList.remove('overflow-hidden');
    isDrawerOpen = false;

    // Keep the content still while the panel slides out, including after a long scroll.
    requestAnimationFrame(() => {
        const reset = () => {
            if (!drawerSidebar.inert) return;
            drawerSidebar.scrollTop = 0;
            drawerSidebar.querySelectorAll('.drawer-profile[open]').forEach(panel => { panel.open = false; });
        };
        const slide = drawerSidebar.getAnimations().find(a => a.transitionProperty === 'transform');
        if (slide) slide.finished.then(reset, () => {});
        else reset();
    });
}

const viewHashes = {
    home: '#prehled', shifts: '#moje-smeny', market: '#burza',
    calendar: '#kalendar', manager: '#sprava', all: '#vse'
};

function switchView(view, initial = false) {
    const main = document.getElementById('dashboardMain');
    if (!main) return;
    if (!Object.hasOwn(viewHashes, view) || (view === 'manager' && !document.getElementById('section-manager'))) {
        view = 'home';
    }
    const calendar = document.getElementById('section-calendar');
    const wasHidden = calendar.hidden;
    main.dataset.view = view;
    main.querySelectorAll('[data-views]').forEach(section => {
        section.hidden = view !== 'all' && !section.dataset.views.split(' ').includes(view);
    });
    document.querySelectorAll('.workspace-nav button, [data-drawer-view]').forEach(item => {
        const active = (item.dataset.drawerView || item.dataset.openView) === view;
        item.classList.toggle('active', active);
        if (active) item.setAttribute('aria-current', 'page');
        else item.removeAttribute('aria-current');
    });
    try { localStorage.setItem('shift_swap_workspace', view); } catch {}
    if (location.hash !== viewHashes[view]) {
        history.replaceState(null, '', viewHashes[view]);
    }
    if (!initial) window.scrollTo({top: 0, behavior: 'instant'});
    if (wasHidden && !calendar.hidden && calendarInstance) {
        requestAnimationFrame(() => {
            calendarInstance.updateSize();
            calendarInstance.refetchEvents();
        });
    }
}

function showDashboard(hash, initial = false) {
    const anchors = ['#manager-shifts', '#team-history', '#section-manager'];
    const target = anchors.includes(hash) ? document.getElementById(hash.slice(1)) : null;
    let view = Object.keys(viewHashes).find(key => viewHashes[key] === hash);
    if (hash === '#vymena') view = 'market';
    if (target) view = 'manager';
    if (!view) {
        try { view = localStorage.getItem('shift_swap_workspace'); } catch {}
    }
    switchView(view || 'home', initial);
    if (target) {
        const panel = target.closest('details');
        if (panel) panel.open = true;
        requestAnimationFrame(() => target.scrollIntoView({block: 'start'}));
    }
}

function focusManagerShiftForm() {
    const employeeField = document.getElementById('managerEmployee');
    if (!employeeField) return;
    switchView('manager');
    document.getElementById('team-create').open = true;
    const selected = document.getElementById('calendarEmployeeFilter')?.value;
    if (selected && !employeeField.dataset.edited && [...employeeField.options].some(o => o.value === selected)) {
        employeeField.value = selected;
    }
    employeeField.focus({preventScroll: true});
}

document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    if (data.drawerView) {
        switchView(data.drawerView);
        closeDrawer();
    } else if (data.openView) {
        switchView(data.openView);
    } else if (data.demoLogin) {
        fillCredentials(data.demoCompany, data.demoLogin, data.demoPassword);
    } else {
        switch (data.action) {
            case 'dismiss-message': button.parentElement.remove(); break;
            case 'toggle-theme': toggleTheme(); break;
            case 'toggle-password': togglePasswordVisibility(); break;
            case 'close-shift': closeShiftModal(); break;
            case 'close-confirm': closeConfirmModal(); break;
            case 'new-shift': focusManagerShiftForm(); break;
            case 'review-requests':
                switchView('manager');
                document.getElementById('team-requests')?.scrollIntoView({block: 'start'});
                break;
        }
    }
});

function getCsrfToken() {
    return document.body.dataset.csrfToken || '';
}

function addModalAction(container, actionUrl, label, btnClasses, confirmText, extraFields = {}) {
    const form = document.createElement('form');
    form.method = 'post';
    form.action = actionUrl;
    form.className = 'inline';
    if (confirmText) {
        form.dataset.confirm = confirmText;
        form.dataset.confirmLabel = label;
    }
    const csrf = document.createElement('input');
    csrf.type = 'hidden';
    csrf.name = 'csrfmiddlewaretoken';
    csrf.value = getCsrfToken();
    for (const [name, value] of Object.entries(extraFields)) {
        const field = document.createElement('input');
        field.type = 'hidden';
        field.name = name;
        field.value = value;
        form.append(field);
    }
    const button = document.createElement('button');
    button.type = 'submit';
    button.className = btnClasses;
    button.textContent = label;
    form.append(csrf, button);
    container.append(form);
}

function addModalMessage(container, text, classes) {
    const message = document.createElement('span');
    message.className = classes;
    message.textContent = text;
    container.append(message);
}

// Keep keyboard focus in the topmost dialog, including confirmations
// opened from an existing shift detail.
const dialogFocus = new WeakMap();
function focusDialog(dialog) {
    dialogFocus.set(dialog, document.activeElement);
    dialog.querySelector('button').focus({preventScroll: true});
}
function restoreDialogFocus(dialog) {
    const previous = dialogFocus.get(dialog);
    dialogFocus.delete(dialog);
    if (previous?.isConnected) previous.focus({preventScroll: true});
}

function openShiftModal(eventObj, onEditTime) {
    const shiftModal = document.getElementById('shiftDetailModal');
    const shiftModalCard = document.getElementById('shiftDetailModalCard');
    if (!shiftModal || !shiftModalCard) return;

    const props = eventObj.extendedProps || {};
    const startDate = eventObj.start ? new Date(eventObj.start).toLocaleString('cs-CZ', { dateStyle: 'full', timeStyle: 'short' }) : '—';
    const endDate = eventObj.end ? new Date(eventObj.end).toLocaleTimeString('cs-CZ', { hour: '2-digit', minute: '2-digit' }) : '';

    document.getElementById('modalTitle').textContent = eventObj.title || 'Detail směny';
    document.getElementById('modalTime').textContent = props.dateStr || `${startDate} – ${endDate}`;
    document.getElementById('modalOwner').textContent = props.owner || '—';
    document.getElementById('modalStatus').textContent = (props.urgent ? 'Záskok do 24 h · ' : '') + (props.statusLabel || 'Přiřazeno');
    document.getElementById('modalNote').textContent = props.note || 'Bez poznámky';

    const badge = document.getElementById('modalTypeBadge');
    const actionContainer = document.getElementById('modalActionContainer');
    actionContainer.replaceChildren();
    actionContainer.dataset.deadline = props.type === 'manager_shift' ? '' : props.exchangeDeadline || '';

    const expired = Date.parse(props.exchangeDeadline) <= exchangeTime();
    if (props.type === 'my_shift') {
        badge.textContent = 'Moje směna';
        badge.className = 'px-2 py-0.5 rounded text-[11px] font-semibold bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300 border border-blue-200 dark:border-blue-800';

        if (expired) {
            addModalMessage(actionContainer, 'Směna už začala.', 'text-xs text-slate-500');
        } else if (props.counterPending) {
            addModalMessage(actionContainer, 'Tato směna je protisměnou. Žádosti najdete v sekci Moje výměny.', 'text-xs text-slate-500');
        } else if (props.canOffer || props.directPending) {
            const direct = document.createElement('button');
            direct.type = 'button';
            direct.className = 'offer-to-team';
            direct.textContent = props.directPending ? 'Zobrazit nabídku' : 'Vybrat kolegy';
            direct.addEventListener('click', () => {
                const row = document.getElementById('upcoming-' + props.shiftId);
                if (!row) {
                    // Let the dashboard find this shift on another page.
                    location.assign('?my_shift=' + props.shiftId + '#moje-smeny');
                    return;
                }
                closeShiftModal();
                switchView('shifts');
                row.open = true;
                row.querySelector('summary').focus({preventScroll: true});
                row.scrollIntoView({block: 'start'});
            });
            actionContainer.append(direct);
            if (props.canOffer) addModalAction(actionContainer,
                `/offer/${props.shiftId}/`,
                'Nabídnout na burze',
                'px-3 py-1.5 rounded bg-slate-900 dark:bg-indigo-600 hover:bg-slate-800 dark:hover:bg-indigo-500 text-white text-xs font-medium transition shadow-2xs',
                `Nabídnout směnu ${props.dateStr} na burze?`,
                {shift_revision: props.shiftRevision}
            );
        } else if (props.canCancelOffer) {
            addModalAction(actionContainer,
                `/cancel-offer/${props.shiftId}/`,
                'Vzít zpět',
                'px-3 py-1.5 rounded bg-white dark:bg-slate-800 hover:bg-rose-50 dark:hover:bg-rose-950/40 text-slate-700 dark:text-slate-200 hover:text-rose-600 dark:hover:text-rose-400 border border-slate-200 dark:border-slate-700 text-xs font-medium transition shadow-2xs',
                '',
                {shift_revision: props.shiftRevision}
            );
        }
    } else if (props.type === 'manager_shift') {
        badge.textContent = 'Směna zaměstnance';
        badge.className = 'px-2 py-0.5 rounded text-[11px] font-semibold bg-indigo-50 dark:bg-indigo-950/60 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-800';
        if (onEditTime) {
            const edit = document.createElement('button');
            edit.type = 'button';
            edit.className = 'underline text-xs';
            edit.textContent = 'Otevřít časovou osu';
            edit.addEventListener('click', () => {
                closeShiftModal();
                onEditTime();
            });
            actionContainer.append(edit);
        } else {
            addModalMessage(actionContainer, 'Čas lze upravit přetažením v kalendáři.', 'text-xs text-slate-500');
        }
    } else {
        badge.textContent = 'Burza směn';
        badge.className = 'px-2 py-0.5 rounded text-[11px] font-semibold bg-amber-50 dark:bg-amber-950/60 text-amber-800 dark:text-amber-300 border border-amber-200 dark:border-amber-800';

        if (expired) {
            addModalMessage(actionContainer, 'Tato nabídka už vypršela.', 'text-xs text-slate-500');
        } else if (props.isRequested) {
            addModalAction(actionContainer,
                `/cancel-request/${props.shiftId}/`,
                'Zrušit žádost',
                'px-3 py-1.5 rounded bg-white dark:bg-slate-800 hover:bg-rose-50 dark:hover:bg-rose-950/40 text-rose-600 dark:text-rose-400 border border-slate-200 dark:border-slate-700 text-xs font-medium transition shadow-2xs',
                'Opravdu chcete zrušit svou žádost o tuto směnu?',
                {request_id: props.requestId}
            );
        } else if (props.hasConflict) {
            addModalMessage(actionContainer, props.conflictReason || 'Směnu nelze převzít.',
                'px-3 py-1.5 rounded bg-rose-50 dark:bg-rose-950/50 text-rose-700 dark:text-rose-300 border border-rose-200 dark:border-rose-800 text-xs font-medium');
        } else {
            addModalAction(actionContainer,
                `/request/${props.shiftId}/`,
                'Mám zájem o směnu',
                'px-3 py-1.5 rounded bg-slate-900 dark:bg-indigo-600 hover:bg-slate-800 dark:hover:bg-indigo-500 text-white text-xs font-medium transition shadow-2xs',
                `Požádat o směnu ${props.dateStr} od kolegy ${props.owner}?`,
                {offer_revision: props.offerRevision}
            );
        }
    }

    shiftModal.classList.remove('opacity-0', 'pointer-events-none');
    shiftModal.classList.add('opacity-100');
    shiftModalCard.scrollTop = 0;
    shiftModalCard.classList.remove('scale-95');
    shiftModalCard.classList.add('scale-100');
    focusDialog(shiftModal);
}

function formatCalendarDateTime(date) {
    return luxon.DateTime.fromJSDate(date, {zone: 'Europe/Prague'}).toISO({suppressMilliseconds: true});
}

function splitMultiDayCalendarEvent(event) {
    if (!event.start || !event.end) return [event];

    const start = new Date(event.start);
    const end = new Date(event.end);
    if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end <= start) return [event];

    const segments = [];
    const crossesMidnight = event.extendedProps.calendarOvernight;
    let segmentStart = start;
    while (segmentStart < end) {
        const nextMidnight = luxon.DateTime.fromJSDate(segmentStart, {zone: 'Europe/Prague'})
            .plus({days: 1})
            .startOf('day')
            .toJSDate();
        const segmentEnd = end < nextMidnight ? end : nextMidnight;
        segments.push({
            ...event,
            id: `${event.id}-day-${segments.length}`,
            start: formatCalendarDateTime(segmentStart),
            end: formatCalendarDateTime(segmentEnd),
            extendedProps: {
                ...(event.extendedProps || {}),
                overnightSegment: crossesMidnight,
                overnightFirstSegment: crossesMidnight && segments.length === 0,
                overnightLastSegment: crossesMidnight && segmentEnd.getTime() === end.getTime()
            },
            editable: false,
            startEditable: false,
            durationEditable: false
        });
        segmentStart = segmentEnd;
    }
    return segments;
}

function annotateCalendarEventTimes(event) {
    if (!event.start || !event.end) return event;
    const start = luxon.DateTime.fromISO(event.start, {setZone: true}).setZone('Europe/Prague');
    const end = luxon.DateTime.fromISO(event.end, {setZone: true}).setZone('Europe/Prague');
    if (!start.isValid || !end.isValid) return event;
    return {
        ...event,
        extendedProps: {
            ...(event.extendedProps || {}),
            calendarOvernight: !start.hasSame(end, 'day'),
            calendarStartTime: start.toFormat('HH:mm'),
            calendarEndTime: end.toFormat('HH:mm')
        }
    };
}

function calendarSegmentLabel(props) {
    if (props.overnightSegment && !props.overnightFirstSegment) {
        return props.overnightLastSegment ? `↳ do ${props.calendarEndTime}` : '↳ pokračuje';
    }
    return `${props.calendarStartTime}–${props.calendarEndTime}`;
}

function renderMonthShift(h, event) {
    const props = event.extendedProps;
    const name = props.type === 'manager_shift' ? props.owner : event.title;
    const classes = ['month-shift'];
    if (props.isRequested || (props.status === 'offered' && props.type !== 'market_shift')) {
        classes.push('is-offered');
    } else if (props.type === 'market_shift') {
        classes.push('is-market');
    }
    if (props.overnightSegment && !props.overnightFirstSegment) classes.push('is-continuation');
    const label = `${event.title} · ${props.dateStr} · ${props.statusLabel}`;
    return h('span', {className: classes.join(' '), title: label},
        h('strong', null, name),
        h('span', null, calendarSegmentLabel(props))
    );
}

const rosterFilter = {query: '', scheduled: false};
function normalizeName(name) {
    return name.trim().toLocaleLowerCase('cs').normalize('NFD').replace(/[\u0300-\u036f]/g, '');
}

let selectedAgendaDay;

function renderAgendaWeek(h, calendar, selectEmployee) {
    const zone = 'Europe/Prague';
    const monday = luxon.DateTime.fromJSDate(calendar.view.currentStart, {zone, locale: 'cs'});
    const today = luxon.DateTime.now().setZone(zone).toISODate();
    const events = calendar.getEvents().sort((a, b) => a.start - b.start);
    const days = Array.from({length: 7}, (_, i) => {
        const date = monday.plus({days: i});
        const key = date.toISODate();
        return {key, date, events: events.filter(event => event.startStr.slice(0, 10) === key)};
    });
    const current = days.find(day => day.key === selectedAgendaDay)
        || days.find(day => day.key === today) || days.find(day => day.events.length) || days[0];

    function chooseDay(event) {
        const button = event.currentTarget;
        selectedAgendaDay = button.dataset.day;
        const agenda = button.closest('.week-agenda');
        agenda.querySelectorAll('[data-day]').forEach(item =>
            item.setAttribute('aria-pressed', String(item === button)));
        agenda.querySelectorAll('[data-agenda-date]').forEach(list => {
            list.hidden = list.dataset.agendaDate !== selectedAgendaDay;
        });
    }
    function shift(event) {
        const props = event.extendedProps;
        const manager = props.type === 'manager_shift';
        const label = manager ? props.owner : event.title;
        const detail = props.hasConflict ? props.conflictReason : props.position;
        const edit = manager ? () => selectEmployee(props.employeeId, event.start, props.shiftId) : null;
        const status = props.isRequested || (props.status === 'offered' && props.type !== 'market_shift')
            ? 'offered' : props.type === 'market_shift' ? 'market' : 'assigned';
        return h('button', {key: event.id, type: 'button', className: 'agenda-shift border-transparent ' + status,
            onClick: () => openShiftModal(event, edit)},
            h('span', null, calendarSegmentLabel(props)),
            h('span', null, label, detail && h('small', null, detail)),
            h('span', {'aria-hidden': 'true'}, '›'));
    }
    return h('div', {className: 'week-agenda'},
        h('div', {className: 'agenda-days', role: 'group', 'aria-label': 'Den v týdnu'},
            days.map(day => h('button', {type: 'button', key: day.key, 'data-day': day.key,
                'aria-label': day.date.toFormat('cccc d. M.') + ', počet směn ' + day.events.length,
                'aria-current': day.key === today ? 'date' : undefined,
                'aria-pressed': day === current, onClick: chooseDay},
                day.date.toFormat('ccc'), h('strong', null, day.date.day),
                h('small', {'aria-hidden': 'true'}, day.events.length || '–')))),
        h('div', {'aria-live': 'polite'}, days.map(day =>
            h('div', {key: day.key, 'data-agenda-date': day.key, hidden: day !== current},
                h('h3', null, day.date.toFormat('cccc d. MMMM'),
                    day.events.length > 0 && h('span', null, ' (' + day.events.length + ')')),
                day.events.length ? day.events.map(shift) : h('p', null, 'Tento den nejsou žádné směny.')))));
}

function renderTeamWeek(h, calendar, employeeFilter, selectEmployee) {
    const zone = 'Europe/Prague';
    const monday = luxon.DateTime.fromJSDate(calendar.view.currentStart, {zone, locale: 'cs'});
    const today = luxon.DateTime.now().setZone(zone).toISODate();
    const days = Array.from({length: 7}, (_, index) => {
        const date = monday.plus({days: index});
        const key = date.toISODate();
        return {key, label: date.toFormat('ccc d. M.'), today: key === today, shifts: new Map()};
    });
    const employees = new Map();
    for (const option of employeeFilter.options) {
        if (option.value) employees.set(option.value, option.text);
    }
    const employeesWithFilter = new Set(employees.keys());

    // Both the month and the team week receive one segment per occupied day.
    for (const event of calendar.getEvents().sort((a, b) => a.start - b.start)) {
        const day = days.find(item => item.key === event.startStr.slice(0, 10));
        if (!day) continue;
        const id = String(event.extendedProps.employeeId);
        if (!employees.has(id)) employees.set(id, event.extendedProps.owner);
        if (!day.shifts.has(id)) day.shifts.set(id, []);
        day.shifts.get(id).push(event);
    }

    function dayHeader(day) {
        return h('th', {key: day.key, scope: 'col', 'aria-current': day.today ? 'date' : undefined},
            h('time', {dateTime: day.key}, day.label));
    }

    function shiftButton(event) {
        const props = event.extendedProps;
        const continuation = props.overnightSegment && !props.overnightFirstSegment;
        const offered = props.status === 'offered';
        const time = calendarSegmentLabel(props);
        const detail = props.position;
        const label = `${event.title} · ${props.dateStr} · ${props.statusLabel}`;
        const edit = employeesWithFilter.has(String(props.employeeId))
            ? () => selectEmployee(props.employeeId) : null;
        return h('button', {
            key: event.id, type: 'button', title: label, 'aria-label': label,
            className: 'team-shift' + (offered ? ' is-offered' : '') + (continuation ? ' is-continuation' : ''),
            onClick: () => openShiftModal(event, edit)
        }, h('span', null, time), !continuation && detail && h('small', null, detail));
    }

    function employeeRow([id, name]) {
        const label = `Zobrazit týden zaměstnance ${name}`;
        return h('tr', {key: id},
            h('th', {scope: 'row'}, employeesWithFilter.has(id)
                ? h('button', {type: 'button', 'aria-label': label, title: label, onClick: () => selectEmployee(id)},
                    name, h('span', {'aria-hidden': 'true'}, '›'))
                : name),
            days.map(day => h('td', {key: day.key, className: day.today ? 'is-today' : ''},
                day.shifts.get(id)?.map(shiftButton)))
        );
    }

    const rows = [...employees].sort((a, b) => a[1].localeCompare(b[1], 'cs'));
    const matches = rows.filter(([id, name]) =>
        (!rosterFilter.scheduled || days.some(day => day.shifts.has(id))) &&
        normalizeName(name).includes(rosterFilter.query));
    const count = document.getElementById('rosterMatches');
    const result = matches.length === rows.length ? '' : 'Zobrazeno ' + matches.length + ' z ' + rows.length;
    if (count && count.textContent !== result) count.textContent = result;
    return h('div', {className: 'team-week', role: 'region', 'aria-label': 'Týdenní rozvrh týmu', tabIndex: 0},
        h('table', {'aria-label': 'Směny podle zaměstnanců'},
            h('thead', null, h('tr', null,
                h('th', {scope: 'col'}, `Tým (${matches.length})`),
                days.map(dayHeader))),
            h('tbody', null, matches.length ? matches.map(employeeRow) :
                h('tr', null, h('td', {colSpan: 8}, 'Výběru neodpovídá žádný zaměstnanec.'))),
            matches.length > 0 && h('tfoot', null, h('tr', null,
                h('th', {scope: 'row'}, 'Počet lidí'),
                days.map(day => h('td', {key: day.key}, matches.filter(([id]) => day.shifts.has(id)).length || '–'))))
        )
    );
}

function closeShiftModal() {
    const shiftModal = document.getElementById('shiftDetailModal');
    const shiftModalCard = document.getElementById('shiftDetailModalCard');
    if (!shiftModal || !shiftModalCard) return;

    shiftModal.classList.remove('opacity-100');
    shiftModal.classList.add('opacity-0', 'pointer-events-none');
    shiftModalCard.classList.remove('scale-100');
    shiftModalCard.classList.add('scale-95');
    restoreDialogFocus(shiftModal);
}

function openConfirmModal(message, form) {
    const modal = document.getElementById('confirmActionModal');
    const card = document.getElementById('confirmActionModalCard');
    const msgEl = document.getElementById('confirmModalMessage');
    if (!modal || !card || !msgEl) {
        if (window.confirm(message)) {
            form.dataset.confirmed = 'true';
            form.submit();
        }
        return;
    }

    pendingConfirmForm = form;
    msgEl.textContent = message;
    msgEl.scrollTop = card.scrollTop = 0;
    document.getElementById('confirmModalSubmitBtn').textContent = form.dataset.confirmLabel || 'Potvrdit';
    modal.classList.remove('opacity-0', 'pointer-events-none');
    modal.classList.add('opacity-100');
    card.classList.remove('scale-95');
    card.classList.add('scale-100');
    focusDialog(modal);
}

function closeConfirmModal() {
    const modal = document.getElementById('confirmActionModal');
    const card = document.getElementById('confirmActionModalCard');
    if (!modal || !card) return;

    pendingConfirmForm = null;
    modal.classList.remove('opacity-100');
    modal.classList.add('opacity-0', 'pointer-events-none');
    card.classList.remove('scale-100');
    card.classList.add('scale-95');
    restoreDialogFocus(modal);
}

function revealPicker(panel) {
    if (window.matchMedia('(max-width: 700px)').matches) {
        requestAnimationFrame(() => {
            if (!panel.hidden) panel.scrollIntoView({block: 'nearest', behavior: 'instant'});
        });
    }
}

function initManagerShiftDateTime() {
    const form = document.getElementById('managerCreateShiftForm');
    if (!form) return;

    const start = form.querySelector('[data-manager-shift-datetime="start"]');
    const end = form.querySelector('[data-manager-shift-datetime="end"]');
    if (!start || !end) return;

    const maxShiftMs = 12 * 60 * 60 * 1000;
    const pad = value => String(value).padStart(2, '0');
    const parseDate = value => {
        const normalized = (value || '').trim();
        const isoMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(normalized);
        const euMatch = /^([0-3]\d)\.([01]\d)\.(\d{4})$/.exec(normalized);
        if (!isoMatch && !euMatch) return null;
        const parts = isoMatch
            ? {year: Number(isoMatch[1]), month: Number(isoMatch[2]), day: Number(isoMatch[3])}
            : {day: Number(euMatch[1]), month: Number(euMatch[2]), year: Number(euMatch[3])};
        const check = new Date(Date.UTC(parts.year, parts.month - 1, parts.day));
        if (check.getUTCFullYear() !== parts.year || check.getUTCMonth() !== parts.month - 1 || check.getUTCDate() !== parts.day) return null;
        parts.iso = `${parts.year}-${pad(parts.month)}-${pad(parts.day)}`;
        return parts;
    };
    const formatDate = parts => `${pad(parts.day)}.${pad(parts.month)}.${parts.year}`;
    // Prague switches at whole hours. Resolve each hour once per selected day
    // and omit missing or repeated hours that the local-time form cannot encode.
    const hourCache = new Map();
    const hourStart = (parts, hour) => {
        if (window.luxon && window.luxon.DateTime) {
            const value = window.luxon.DateTime.fromObject({
                year: parts.year, month: parts.month, day: parts.day,
                hour, minute: 0
            }, {zone: 'Europe/Prague'});
            if (!value.isValid || value.hour !== hour || value.getPossibleOffsets().length !== 1) return null;
            return value.toMillis();
        }
        const value = new Date(parts.year, parts.month - 1, parts.day, hour);
        return value.getHours() === hour ? value.getTime() : null;
    };
    const millisFor = (parts, hour, minute) => {
        if (!parts || hour === '' || minute === '') return null;
        if (!hourCache.has(parts.iso)) {
            if (hourCache.size >= 3) hourCache.delete(hourCache.keys().next().value);
            hourCache.set(parts.iso, Array.from({length: 24}, (_, h) => hourStart(parts, h)));
        }
        const base = hourCache.get(parts.iso)[Number(hour)];
        return base === null ? null : base + Number(minute) * 60000;
    };
    const isoDateForMillis = millis => {
        if (window.luxon && window.luxon.DateTime) {
            return window.luxon.DateTime.fromMillis(millis, {zone: 'Europe/Prague'}).toISODate();
        }
        const date = new Date(millis);
        return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
    };
    const todayParts = () => {
        if (window.luxon && window.luxon.DateTime) {
            const today = window.luxon.DateTime.now().setZone('Europe/Prague');
            return {year: today.year, month: today.month, day: today.day};
        }
        const today = new Date();
        return {year: today.getFullYear(), month: today.getMonth() + 1, day: today.getDate()};
    };
    const controls = section => {
        const month = todayParts();
        return {
            section,
            date: section.querySelector('[data-shift-date]'),
            display: section.querySelector('[data-shift-display]'),
            hour: section.querySelector('[data-shift-hour]'),
            minute: section.querySelector('[data-shift-minute]'),
            value: section.querySelector('[data-shift-value]'),
            panel: section.querySelector('[data-shift-picker]'),
            toggle: section.querySelector('[data-toggle-shift-picker]'),
            close: section.querySelector('[data-close-shift-picker]'),
            monthLabel: section.querySelector('[data-month-label]'),
            days: section.querySelector('[data-calendar-days]'),
            previous: section.querySelector('[data-month-prev]'),
            next: section.querySelector('[data-month-next]'),
            error: section.querySelector('[data-picker-error]'),
            committed: null,
            currentMonth: {year: month.year, month: month.month}
        };
    };
    const startFields = controls(start);
    const endFields = controls(end);
    const monthIndex = month => month.year * 12 + month.month - 1;
    const monthFromIndex = index => ({year: Math.floor(index / 12), month: index % 12 + 1});
    const dateTimeAllowed = (date, hour, minute, startInfo) => {
        const millis = millisFor(date, hour, minute);
        return millis !== null && millis > startInfo.millis && millis <= startInfo.maxMillis;
    };
    const dateAllowed = (date, startInfo, isEnd) => {
        if (!isEnd || !startInfo) return true;
        return date.iso >= startInfo.date.iso && date.iso <= isoDateForMillis(startInfo.maxMillis);
    };

    [startFields, endFields].forEach(fields => {
        for (let hour = 0; hour < 24; hour += 1) {
            const option = document.createElement('option');
            option.value = pad(hour);
            option.textContent = pad(hour);
            fields.hour.append(option);
        }
        for (let minute = 0; minute < 60; minute += 1) {
            const option = document.createElement('option');
            option.value = pad(minute);
            option.textContent = pad(minute);
            fields.minute.append(option);
        }
    });

    const currentStart = () => {
        const date = parseDate(startFields.date.value);
        const millis = date && millisFor(date, startFields.hour.value, startFields.minute.value);
        return millis === null ? null : {date, millis, maxMillis: millis + maxShiftMs};
    };
    const refreshEndChoices = startInfo => {
        let endDate = parseDate(endFields.date.value);
        if (endDate && startInfo && !dateAllowed(endDate, startInfo, true)) {
            endFields.date.value = '';
            endFields.hour.value = '';
            endFields.minute.value = '';
            endDate = null;
        }
        const validEndDate = Boolean(startInfo && endDate && dateAllowed(endDate, startInfo, true));
        endFields.hour.disabled = !validEndDate;
        endFields.minute.disabled = !validEndDate || !endFields.hour.value;

        Array.from(endFields.hour.options).forEach(option => {
            if (!option.value) return;
            const first = millisFor(endDate, option.value, 0);
            option.disabled = !validEndDate || first === null
                || first + 59 * 60000 <= startInfo.millis || first > startInfo.maxMillis;
        });
        if (endFields.hour.value && endFields.hour.selectedOptions[0]?.disabled) endFields.hour.value = '';

        Array.from(endFields.minute.options).forEach(option => {
            if (!option.value) return;
            option.disabled = !validEndDate || !endFields.hour.value
                || !dateTimeAllowed(endDate, Number(endFields.hour.value), Number(option.value), startInfo);
        });
        if (endFields.minute.value && endFields.minute.selectedOptions[0]?.disabled) endFields.minute.value = '';
        endFields.minute.disabled = !validEndDate || !endFields.hour.value;
    };
    const renderCalendar = (fields, startInfo) => {
        const selected = parseDate(fields.date.value);
        const isEnd = fields === endFields;
        if (isEnd && startInfo) {
            const minMonth = monthIndex(startInfo.date);
            const maxDate = parseDate(isoDateForMillis(startInfo.maxMillis));
            const maxMonth = monthIndex(maxDate);
            const currentIndex = monthIndex(fields.currentMonth);
            if (currentIndex < minMonth) fields.currentMonth = monthFromIndex(minMonth);
            if (currentIndex > maxMonth) fields.currentMonth = monthFromIndex(maxMonth);
        }

        const {year, month} = fields.currentMonth;
        const firstWeekday = (new Date(Date.UTC(year, month - 1, 1)).getUTCDay() + 6) % 7;
        const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
        fields.monthLabel.textContent = new Intl.DateTimeFormat('cs-CZ', {
            month: 'long', year: 'numeric', timeZone: 'UTC'
        }).format(new Date(Date.UTC(year, month - 1, 1)));
        fields.days.replaceChildren();
        for (let empty = 0; empty < firstWeekday; empty += 1) {
            const spacer = document.createElement('span');
            spacer.className = 'manager-calendar-empty';
            fields.days.append(spacer);
        }

        const today = todayParts();
        for (let day = 1; day <= daysInMonth; day += 1) {
            const parts = {year, month, day, iso: `${year}-${pad(month)}-${pad(day)}`};
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'manager-calendar-day';
            button.textContent = String(day);
            button.setAttribute('aria-label', formatDate(parts));
            button.disabled = !dateAllowed(parts, startInfo, isEnd);
            if (selected && selected.iso === parts.iso) button.classList.add('is-selected');
            if (today.year === year && today.month === month && today.day === day) button.classList.add('is-today');
            button.addEventListener('click', () => {
                fields.date.value = parts.iso;
                fields.currentMonth = {year, month};
                fields.error.hidden = true;
                update();
                fields.hour.focus();
            });
            fields.days.append(button);
        }

        const currentIndex = monthIndex(fields.currentMonth);
        if (isEnd && startInfo) {
            const minMonth = monthIndex(startInfo.date);
            const maxMonth = monthIndex(parseDate(isoDateForMillis(startInfo.maxMillis)));
            fields.previous.disabled = currentIndex <= minMonth;
            fields.next.disabled = currentIndex >= maxMonth;
        } else {
            fields.previous.disabled = false;
            fields.next.disabled = false;
        }
    };
    const updateDisplay = fields => {
        const date = parseDate(fields.date.value);
        const hasTime = Boolean(fields.hour.value && fields.minute.value);
        fields.display.textContent = date
            ? `${formatDate(date)} ${hasTime ? `${fields.hour.value}:${fields.minute.value}` : 'HH:mm'}`
            : 'DD.MM.RRRR HH:mm';
        fields.display.classList.toggle('is-placeholder', !date);
    };
    const writeCommittedValue = fields => {
        const saved = fields.committed;
        const date = saved && parseDate(saved.date);
        fields.value.value = date ? `${formatDate(date)} ${saved.hour}:${saved.minute}` : '';
    };
    const restoreFields = fields => {
        fields.date.value = fields.committed ? fields.committed.date : '';
        fields.hour.value = fields.committed ? fields.committed.hour : '';
        fields.minute.value = fields.committed ? fields.committed.minute : '';
        writeCommittedValue(fields);
        fields.error.hidden = true;
    };
    const update = () => {
        const startDate = parseDate(startFields.date.value);
        startFields.hour.disabled = !startDate;
        for (const option of startFields.hour.options) {
            if (option.value) option.disabled = millisFor(startDate, option.value, 0) === null;
        }
        if (startFields.hour.selectedOptions[0]?.disabled) startFields.hour.value = '';
        if (!startFields.hour.value) startFields.minute.value = '';
        startFields.minute.disabled = !startFields.hour.value;
        const startInfo = currentStart();
        refreshEndChoices(startInfo);
        updateDisplay(startFields);
        updateDisplay(endFields);
        [startFields, endFields].forEach(fields => {
            if (fields.value.value) fields.error.hidden = true;
        });
        const limitLabel = document.getElementById('managerShiftEndLimit');
        if (limitLabel && startInfo && window.luxon && window.luxon.DateTime) {
            limitLabel.textContent = `Nejpozději ${window.luxon.DateTime.fromMillis(startInfo.maxMillis, {zone: 'Europe/Prague'}).toFormat('dd.MM.yyyy HH:mm')} (max. 12 hodin).`;
        } else if (limitLabel) {
            limitLabel.textContent = 'Maximální délka směny je 12 hodin.';
        }
        renderCalendar(startFields, startInfo);
        renderCalendar(endFields, startInfo);
    };
    const closePicker = fields => {
        fields.panel.hidden = true;
        fields.toggle.setAttribute('aria-expanded', 'false');
    };
    const cancelPicker = fields => {
        if (fields.panel.hidden) return;
        restoreFields(fields);
        if (fields === startFields) restoreFields(endFields);
        closePicker(fields);
        update();
    };
    const openPicker = fields => {
        [startFields, endFields].filter(other => other !== fields).forEach(cancelPicker);
        restoreFields(fields);
        const selected = parseDate(fields.date.value);
        if (selected) fields.currentMonth = {year: selected.year, month: selected.month};
        fields.panel.hidden = false;
        fields.toggle.setAttribute('aria-expanded', 'true');
        update();
        revealPicker(fields.panel);
    };
    const commitPicker = fields => {
        const date = parseDate(fields.date.value);
        const millis = date && millisFor(date, fields.hour.value, fields.minute.value);
        let error = '';
        if (!date || !fields.hour.value || !fields.minute.value || millis === null) {
            error = 'Vyberte den, hodinu i minutu.';
        } else if (fields === endFields) {
            const startInfo = currentStart();
            if (!startInfo || !dateTimeAllowed(date, Number(fields.hour.value), Number(fields.minute.value), startInfo)) {
                error = 'Konec musí být po začátku a nejpozději 12 hodin od něj.';
            }
        }
        if (error) {
            fields.error.textContent = error;
            fields.error.hidden = false;
            return;
        }

        fields.committed = {
            date: date.iso,
            hour: fields.hour.value,
            minute: fields.minute.value
        };
        writeCommittedValue(fields);
        fields.error.hidden = true;
        closePicker(fields);

        if (fields === startFields && endFields.committed) {
            const endDate = parseDate(endFields.committed.date);
            const endMillis = endDate && millisFor(endDate, endFields.committed.hour, endFields.committed.minute);
            const startInfo = currentStart();
            if (!startInfo || endMillis === null || endMillis <= startInfo.millis || endMillis > startInfo.maxMillis) {
                endFields.committed = null;
            }
            restoreFields(endFields);
        }
        update();
    };
    [startFields, endFields].forEach(fields => {
        fields.previous.addEventListener('click', () => {
            fields.currentMonth = monthFromIndex(monthIndex(fields.currentMonth) - 1);
            update();
        });
        fields.next.addEventListener('click', () => {
            fields.currentMonth = monthFromIndex(monthIndex(fields.currentMonth) + 1);
            update();
        });
        fields.toggle.addEventListener('click', () => fields.panel.hidden ? openPicker(fields) : cancelPicker(fields));
        fields.close.addEventListener('click', () => commitPicker(fields));
        fields.hour.addEventListener('change', () => {
            const previousMinute = fields.minute.value;
            if (fields === startFields) {
                if (!fields.hour.value) fields.minute.value = '';
                else if (!previousMinute) fields.minute.value = '00';
            } else {
                update();
                const startInfo = currentStart();
                const date = parseDate(fields.date.value);
                const previousMinuteIsAllowed = fields.hour.value && previousMinute && date && startInfo
                    && dateTimeAllowed(date, Number(fields.hour.value), Number(previousMinute), startInfo);
                const allowedZero = fields.hour.value && date && startInfo
                    && dateTimeAllowed(date, Number(fields.hour.value), 0, startInfo);
                const firstAllowedMinute = fields.hour.value && date && startInfo
                    ? Array.from(fields.minute.options).find(option => option.value
                        && dateTimeAllowed(date, Number(fields.hour.value), Number(option.value), startInfo))
                    : null;
                fields.minute.value = previousMinuteIsAllowed
                    ? previousMinute
                    : allowedZero ? '00' : firstAllowedMinute ? firstAllowedMinute.value : '';
            }
            fields.error.hidden = true;
            update();
        });
        fields.minute.addEventListener('change', () => {
            fields.error.hidden = true;
            update();
        });
    });
    document.addEventListener('click', event => {
        const eventPath = typeof event.composedPath === 'function' ? event.composedPath() : [];
        [startFields, endFields].forEach(fields => {
            if (!eventPath.includes(fields.section) && !fields.section.contains(event.target)) cancelPicker(fields);
        });
    });
    form.addEventListener('submit', event => {
        [startFields, endFields].forEach(fields => cancelPicker(fields));
        update();
        const startInfo = currentStart();
        const endDate = parseDate(endFields.date.value);
        const endMillis = endDate && millisFor(endDate, endFields.hour.value, endFields.minute.value);
        let invalidFields = null;
        let message = '';
        if (!startFields.value.value) {
            invalidFields = startFields;
            message = 'V kalendáři vyberte datum a čas začátku směny.';
        } else if (!endFields.value.value) {
            invalidFields = endFields;
            message = 'V kalendáři vyberte datum a čas konce směny.';
        } else if (!startInfo || endMillis === null || endMillis <= startInfo.millis || endMillis > startInfo.maxMillis) {
            invalidFields = endFields;
            message = 'Konec směny musí být po začátku a nejpozději 12 hodin od něj.';
        }
        if (invalidFields) {
            event.preventDefault();
            openPicker(invalidFields);
            invalidFields.error.textContent = message;
            invalidFields.error.hidden = false;
            invalidFields.toggle.focus();
        }
    });
    update();
}

function initShiftTemplateTimePickers() {
    const pickers = Array.from(document.querySelectorAll('[data-template-time-picker]'));
    if (!pickers.length) return;
    const forms = new Set(pickers.map(picker => picker.closest('form')));
    const startPicker = pickers.find(picker => picker.dataset.templateTimeRole === 'start');
    const endPicker = pickers.find(picker => picker.dataset.templateTimeRole === 'end');
    const maxShiftMinutes = 12 * 60;

    const pad = value => String(value).padStart(2, '0');
    const selectedMinutes = picker => {
        if (!picker) return null;
        const hour = picker.querySelector('[data-template-hour]').value;
        const minute = picker.querySelector('[data-template-minute]').value;
        return hour && minute ? Number(hour) * 60 + Number(minute) : null;
    };
    const durationAllowed = (startMinutes, endMinutes) => {
        if (startMinutes === null || endMinutes === null) return true;
        let duration = endMinutes - startMinutes;
        if (duration <= 0) duration += 24 * 60;
        return duration > 0 && duration <= maxShiftMinutes;
    };
    const clampEndToLegalMaximum = () => {
        const startMinutes = selectedMinutes(startPicker);
        const endMinutes = selectedMinutes(endPicker);
        if (startMinutes === null || endMinutes === null || durationAllowed(startMinutes, endMinutes)) return false;
        const cappedMinutes = (startMinutes + maxShiftMinutes) % (24 * 60);
        const cappedHour = pad(Math.floor(cappedMinutes / 60));
        const cappedMinute = pad(cappedMinutes % 60);
        endPicker.querySelector('[data-template-hour]').value = cappedHour;
        endPicker.querySelector('[data-template-minute]').value = cappedMinute;
        const value = `${cappedHour}:${cappedMinute}`;
        endPicker.querySelector('input[type="hidden"]').value = value;
        const display = endPicker.querySelector('[data-template-time-display]');
        display.textContent = value;
        display.classList.remove('is-placeholder');
        endPicker.querySelector('[data-template-time-error]').hidden = true;
        return true;
    };
    const close = picker => {
        const panel = picker.querySelector('[data-template-time-panel]');
        if (panel.hidden) return;
        panel.hidden = true;
        picker.querySelector('[data-template-time-trigger]').setAttribute('aria-expanded', 'false');
        // Discard an unfinished selection when the user clicks outside.
        const [hour, minute] = picker.querySelector('input[type="hidden"]').value.split(':');
        picker.querySelector('[data-template-hour]').value = hour;
        picker.querySelector('[data-template-minute]').value = minute || '';
        picker.querySelector('[data-template-minute]').disabled = !hour;
        picker.querySelector('[data-template-time-error]').hidden = true;
        if (picker === endPicker) refreshEndChoices();
    };
    const refreshEndChoices = () => {
        if (!endPicker) return;
        const startMinutes = selectedMinutes(startPicker);
        const endHour = endPicker.querySelector('[data-template-hour]');
        const endMinute = endPicker.querySelector('[data-template-minute]');
        Array.from(endHour.options).forEach(option => {
            if (!option.value) return;
            const hour = Number(option.value);
            const hasValidMinute = Array.from({length: 60}, (_, minute) => minute).some(minute =>
                durationAllowed(startMinutes, hour * 60 + minute)
            );
            option.disabled = startMinutes !== null && !hasValidMinute;
        });
        endMinute.disabled = !endHour.value;
        for (const option of endMinute.options) {
            if (!option.value) continue;
            option.disabled = !endHour.value
                || !durationAllowed(startMinutes, Number(endHour.value) * 60 + Number(option.value));
        }
        if (endMinute.selectedOptions[0]?.disabled) endMinute.value = '';
    };
    const save = picker => {
        const hidden = picker.querySelector('input[type="hidden"]');
        const hour = picker.querySelector('[data-template-hour]').value;
        const minute = picker.querySelector('[data-template-minute]').value;
        const error = picker.querySelector('[data-template-time-error]');
        if (!hour || !minute) {
            error.textContent = 'Vyberte hodinu i minutu.';
            error.hidden = false;
            picker.querySelector('[data-template-time-panel]').hidden = false;
            picker.querySelector('[data-template-time-trigger]').setAttribute('aria-expanded', 'true');
            return false;
        }
        hidden.value = `${hour}:${minute}`;
        const display = picker.querySelector('[data-template-time-display]');
        display.textContent = hidden.value;
        display.classList.remove('is-placeholder');
        error.hidden = true;
        close(picker);
        if (picker === startPicker) {
            clampEndToLegalMaximum();
            refreshEndChoices();
        }
        return true;
    };

    pickers.forEach(picker => {
        const hidden = picker.querySelector('input[type="hidden"]');
        const trigger = picker.querySelector('[data-template-time-trigger]');
        const panel = picker.querySelector('[data-template-time-panel]');
        const hourSelect = picker.querySelector('[data-template-hour]');
        const minuteSelect = picker.querySelector('[data-template-minute]');
        const current = /^(\d{2}):(\d{2})$/.exec(hidden.value || '');
        for (let hour = 0; hour < 24; hour += 1) {
            const option = document.createElement('option');
            option.value = pad(hour);
            option.textContent = pad(hour);
            hourSelect.append(option);
        }
        for (let minute = 0; minute < 60; minute += 1) {
            const option = document.createElement('option');
            option.value = pad(minute);
            option.textContent = pad(minute);
            minuteSelect.append(option);
        }
        if (current) {
            hourSelect.value = current[1];
            minuteSelect.value = current[2];
            minuteSelect.disabled = false;
            const display = picker.querySelector('[data-template-time-display]');
            display.textContent = hidden.value;
            display.classList.remove('is-placeholder');
        }
        trigger.addEventListener('click', () => {
            pickers.filter(other => other !== picker).forEach(close);
            if (!panel.hidden) return close(picker);
            panel.hidden = false;
            trigger.setAttribute('aria-expanded', 'true');
            hourSelect.focus();
            revealPicker(panel);
        });
        picker.querySelector('[data-template-time-done]').addEventListener('click', () => save(picker));
        hourSelect.addEventListener('change', () => {
            minuteSelect.disabled = !hourSelect.value;
            if (hourSelect.value && !minuteSelect.value) minuteSelect.value = '00';
            picker.querySelector('[data-template-time-error]').hidden = true;
            if (picker === endPicker) refreshEndChoices();
        });
        minuteSelect.addEventListener('change', () => {
            picker.querySelector('[data-template-time-error]').hidden = true;
        });
    });

    refreshEndChoices();

    forms.forEach(form => form.addEventListener('submit', event => {
        const formPickers = Array.from(event.currentTarget.querySelectorAll('[data-template-time-picker]'));
        const invalidPicker = formPickers.find(item => !save(item));
        if (invalidPicker) {
            event.preventDefault();
            invalidPicker.querySelector('[data-template-time-trigger]').focus();
        }
    }));

    document.addEventListener('click', event => {
        pickers.forEach(picker => {
            if (!picker.contains(event.target)) close(picker);
        });
    });
}

function initEuropeanTemplateDatePickers() {
    const pickers = Array.from(document.querySelectorAll('[data-eu-date-picker]'));
    if (!pickers.length) return;

    const pad = value => String(value).padStart(2, '0');
    const parseIso = value => {
        const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || '');
        if (!match) return null;
        const parts = {year: Number(match[1]), month: Number(match[2]), day: Number(match[3])};
        const check = new Date(Date.UTC(parts.year, parts.month - 1, parts.day));
        if (check.getUTCFullYear() !== parts.year || check.getUTCMonth() !== parts.month - 1 || check.getUTCDate() !== parts.day) return null;
        parts.iso = `${parts.year}-${pad(parts.month)}-${pad(parts.day)}`;
        return parts;
    };
    const isoFor = parts => `${parts.year}-${pad(parts.month)}-${pad(parts.day)}`;
    const formatDate = parts => `${pad(parts.day)}.${pad(parts.month)}.${parts.year}`;
    const todayIso = () => {
        if (window.luxon && window.luxon.DateTime) return window.luxon.DateTime.now().setZone('Europe/Prague').toISODate();
        const values = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
            year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Europe/Prague'
        }).formatToParts(new Date()).map(part => [part.type, part.value]));
        return `${values.year}-${values.month}-${values.day}`;
    };
    const addDays = (iso, amount) => {
        const parts = parseIso(iso);
        if (!parts) return '';
        const date = new Date(Date.UTC(parts.year, parts.month - 1, parts.day + amount));
        return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}`;
    };
    const today = todayIso();
    const valueOf = picker => picker.querySelector('[data-eu-date-value]').value;
    const setValue = (picker, iso) => {
        picker.querySelector('[data-eu-date-value]').value = iso;
        const parts = parseIso(iso);
        picker.querySelector('[data-eu-date-display]').textContent = parts ? formatDate(parts) : 'DD.MM.RRRR';
    };
    const close = picker => {
        picker.querySelector('[data-eu-date-panel]').hidden = true;
        picker.querySelector('[data-eu-date-trigger]').setAttribute('aria-expanded', 'false');
    };
    const rangeGroup = picker => picker.closest('[data-template-date-range], [data-filter-date-range]');
    const isManagerDateFilter = picker => Boolean(picker.closest('[data-filter-date-range]'));
    const startFor = picker => rangeGroup(picker)?.querySelector('[data-date-role="start"]');
    const allowed = (picker, iso) => {
        const groupStart = startFor(picker);
        const role = picker.dataset.dateRole;
        const managerFilter = isManagerDateFilter(picker);
        if (role === 'start') return managerFilter || iso >= today;
        const start = groupStart ? valueOf(groupStart) : (managerFilter ? '' : today);
        if (managerFilter) return !start || iso >= start;
        return iso >= start && iso <= addDays(start, 83);
    };
    const monthIndex = parts => parts.year * 12 + parts.month - 1;
    const monthForIndex = index => ({year: Math.floor(index / 12), month: index % 12 + 1});

    pickers.forEach(picker => {
        const selected = parseIso(valueOf(picker)) || (isManagerDateFilter(picker) ? null : parseIso(today));
        const initialMonth = selected || parseIso(today);
        picker.dataset.currentYear = String(initialMonth.year);
        picker.dataset.currentMonth = String(initialMonth.month);
        setValue(picker, selected ? selected.iso : '');
    });

    const render = picker => {
        const panel = picker.querySelector('[data-eu-date-panel]');
        const year = Number(picker.dataset.currentYear);
        const month = Number(picker.dataset.currentMonth);
        const selected = parseIso(valueOf(picker));
        const label = panel.querySelector('[data-eu-month-label]');
        label.textContent = new Intl.DateTimeFormat('cs-CZ', {month: 'long', year: 'numeric', timeZone: 'UTC'})
            .format(new Date(Date.UTC(year, month - 1, 1)));
        const days = panel.querySelector('[data-eu-calendar-days]');
        days.replaceChildren();
        const firstWeekday = (new Date(Date.UTC(year, month - 1, 1)).getUTCDay() + 6) % 7;
        const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
        for (let empty = 0; empty < firstWeekday; empty += 1) {
            const spacer = document.createElement('span');
            spacer.className = 'manager-calendar-empty';
            days.append(spacer);
        }
        for (let day = 1; day <= daysInMonth; day += 1) {
            const parts = {year, month, day};
            parts.iso = isoFor(parts);
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'manager-calendar-day';
            button.textContent = String(day);
            button.setAttribute('aria-label', formatDate(parts));
            button.disabled = !allowed(picker, parts.iso);
            if (selected && selected.iso === parts.iso) button.classList.add('is-selected');
            if (parts.iso === today) button.classList.add('is-today');
            button.addEventListener('click', () => {
                setValue(picker, parts.iso);
                if (picker.dataset.dateRole === 'start') {
                    const endPicker = rangeGroup(picker).querySelector('[data-date-role="end"]');
                    const currentEnd = valueOf(endPicker);
                    if (isManagerDateFilter(picker)) {
                        if (currentEnd && currentEnd < parts.iso) setValue(endPicker, '');
                    } else {
                        if (currentEnd < parts.iso) setValue(endPicker, parts.iso);
                        else if (currentEnd > addDays(parts.iso, 83)) setValue(endPicker, addDays(parts.iso, 83));
                    }
                    render(endPicker);
                }
                close(picker);
                render(picker);
            });
            days.append(button);
        }

        const previous = panel.querySelector('[data-eu-month-prev]');
        const next = panel.querySelector('[data-eu-month-next]');
        const currentIndex = monthIndex({year, month});
        const managerFilter = isManagerDateFilter(picker);
        const selectedStart = startFor(picker) ? valueOf(startFor(picker)) : '';
        const minIso = picker.dataset.dateRole === 'start'
            ? (managerFilter ? '' : today)
            : (selectedStart || (managerFilter ? '' : today));
        const maxIso = picker.dataset.dateRole === 'start' || managerFilter ? '' : addDays(minIso, 83);
        const minParts = parseIso(minIso);
        const maxParts = maxIso ? parseIso(maxIso) : null;
        previous.disabled = minParts ? currentIndex <= monthIndex(minParts) : false;
        next.disabled = maxParts ? currentIndex >= monthIndex(maxParts) : false;
    };

    pickers.forEach(picker => {
        const trigger = picker.querySelector('[data-eu-date-trigger]');
        const panel = picker.querySelector('[data-eu-date-panel]');
        trigger.addEventListener('click', () => {
            pickers.filter(other => other !== picker).forEach(close);
            const selected = parseIso(valueOf(picker));
            let current = selected || parseIso(today);
            if (isManagerDateFilter(picker) && picker.dataset.dateRole === 'end') {
                const start = parseIso(valueOf(startFor(picker)));
                if (start && (!selected || selected.iso < start.iso)) current = start;
            }
            picker.dataset.currentYear = String(current.year);
            picker.dataset.currentMonth = String(current.month);
            panel.hidden = !panel.hidden;
            trigger.setAttribute('aria-expanded', String(!panel.hidden));
            if (!panel.hidden) {
                render(picker);
                revealPicker(panel);
            }
        });
        panel.querySelector('[data-eu-month-prev]').addEventListener('click', () => {
            const nextMonth = monthForIndex(monthIndex({year: Number(picker.dataset.currentYear), month: Number(picker.dataset.currentMonth)}) - 1);
            picker.dataset.currentYear = String(nextMonth.year);
            picker.dataset.currentMonth = String(nextMonth.month);
            render(picker);
        });
        panel.querySelector('[data-eu-month-next]').addEventListener('click', () => {
            const nextMonth = monthForIndex(monthIndex({year: Number(picker.dataset.currentYear), month: Number(picker.dataset.currentMonth)}) + 1);
            picker.dataset.currentYear = String(nextMonth.year);
            picker.dataset.currentMonth = String(nextMonth.month);
            render(picker);
        });
        panel.querySelector('[data-eu-date-clear]')?.addEventListener('click', () => {
            setValue(picker, '');
            close(picker);
            trigger.focus({preventScroll: true});
        });
        picker.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !panel.hidden) {
                close(picker);
                trigger.focus({preventScroll: true});
            }
        });
        panel.querySelector('[data-eu-date-done]').addEventListener('click', () => close(picker));
    });

    document.addEventListener('click', event => {
        pickers.forEach(picker => {
            if (!picker.contains(event.target)) close(picker);
        });
    });
}

function initRecipientPickers() {
    for (const form of document.querySelectorAll('.recipient-picker')) {
        const submit = form.querySelector('button[type=submit]');
        const search = form.querySelector('.recipient-search');
        const options = form.querySelectorAll('.recipient-option');
        const empty = form.querySelector('.recipient-empty');
        const updateChoice = () => {
            if (!submit) return;
            const names = [...form.querySelectorAll('input[name=target_user]:checked')]
                .map(item => item.closest('label').querySelector('span').textContent);
            submit.disabled = names.length === 0;
            form.querySelector('.recipient-selection').textContent = names.length ? 'Vybráno (' + names.length + ') · ' + names.join(', ') : '';
            form.dataset.confirm = 'Odeslat přímou nabídku směny?\n' + form.dataset.shiftTime + '\n' + names.join(', ');
        };
        form.addEventListener('change', updateChoice);
        search?.addEventListener('input', () => {
            const query = normalizeName(search.value);
            form.querySelector('.recipient-options').scrollTop = 0;
            let matches = 0;
            for (const option of options) {
                option.hidden = !normalizeName(option.querySelector('span').textContent).includes(query);
                if (!option.hidden) matches++;
            }
            empty.hidden = matches > 0;
            updateChoice();
        });
        updateChoice();
    }
}

function initDashboardReturn() {
    const main = document.getElementById('dashboardMain');
    if (!main) return;
    const key = 'shift_swap_dashboard_return';
    const panels = [...main.querySelectorAll('.manager-collapsible')];
    const search = document.getElementById('peopleSearch');
    function filterPeople() {
        const name = normalizeName(search.value);
        const people = main.querySelectorAll('[data-employee-name]');
        let visible = 0;
        people.forEach(row => {
            row.hidden = !normalizeName(row.dataset.employeeName).includes(name);
            if (!row.hidden) visible++;
        });
        document.getElementById('peopleEmpty').hidden = visible > 0;
    }
    search?.addEventListener('input', filterPeople);
    function remember(form) {
        const anchor = form.closest('.upcoming-row, .person-row, #market-filters, .manager-collapsible[id], #team-requests, section[id]') ||
            (form.closest('#shiftDetailModal') && document.getElementById('section-calendar'));
        const state = {
            time: Date.now(), path: location.pathname, y: window.scrollY,
            anchor: anchor?.id, top: anchor?.getBoundingClientRect().top,
            open: panels.map(panel => panel.open),
            moreExchanges: document.getElementById('more-exchanges')?.open,
            search: search?.value,
            roster: {...rosterFilter},
            view: location.hash,
            agendaDay: selectedAgendaDay,
            calendar: calendarInstance?.view.type,
            date: calendarInstance?.getDate().toISOString(),
            employee: document.getElementById('calendarEmployeeFilter')?.value
        };
        try { sessionStorage.setItem(key, JSON.stringify(state)); } catch {}
    }
    // Native formdata also fires for form.submit() after a confirmation dialog.
    document.addEventListener('formdata', event => {
        const counter = event.target.querySelector('select[name="offered_shift"]');
        if (counter?.value) event.formData.set('counter_revision', counter.selectedOptions[0].dataset.revision);
        if (event.target.closest('#dashboardMain, #shiftDetailModal, #drawerProfileForm, #shiftPreferences')) remember(event.target);
    });
    main.addEventListener('click', event => {
        const link = event.target.closest('[data-reset-filter]');
        if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey) remember(link);
    });
    let state;
    try {
        state = JSON.parse(sessionStorage.getItem(key));
        sessionStorage.removeItem(key);
    } catch { return; }
    if (!state || state.path !== location.pathname || Date.now() - state.time > 60000) return;
    const messages = document.getElementById('dashboard-messages');
    if (messages && state.y > 150) {
        messages.classList.add('return-messages');
        window.setTimeout(() => messages.classList.remove('return-messages'), 6500);
    }
    panels.forEach((panel, index) => {
        if (state.open[index]) panel.open = true;
    });
    const moreExchanges = document.getElementById('more-exchanges');
    if (moreExchanges && state.moreExchanges) moreExchanges.open = true;
    if (search && state.search) {
        search.value = state.search;
        filterPeople();
    }
    if (state.roster && document.getElementById('rosterSearch')) {
        rosterFilter.query = document.getElementById('rosterSearch').value = state.roster.query;
        rosterFilter.scheduled = document.getElementById('rosterScheduled').checked = state.roster.scheduled;
    }
    const anchor = document.getElementById(state.anchor);
    if (anchor?.matches('.upcoming-row')) anchor.open = true;
    if (anchor?.matches('.person-row') && anchor.querySelector('details')) {
        anchor.querySelector('details').open = true;
    }
    const restore = () => {
        const y = anchor?.getClientRects().length
            ? window.scrollY + anchor.getBoundingClientRect().top - state.top : state.y;
        window.scrollTo({top: y, behavior: 'instant'});
    };
    // The calendar above the form can grow after its shifts arrive.
    const observer = new ResizeObserver(restore);
    observer.observe(main);
    const input = new AbortController();
    const stop = () => { observer.disconnect(); input.abort(); };
    for (const type of ['wheel', 'touchstart', 'pointerdown', 'keydown']) {
        window.addEventListener(type, stop, {signal: input.signal, passive: true});
    }
    window.setTimeout(stop, 2500);
    requestAnimationFrame(restore);
    return state;
}

document.addEventListener('DOMContentLoaded', function() {
    initRecipientPickers();
    const filterToggle = document.getElementById('marketFilterToggle');
    if (filterToggle) {
        filterToggle.hidden = false;
        filterToggle.addEventListener('click', () => {
            filterToggle.setAttribute('aria-expanded', String(filterToggle.getAttribute('aria-expanded') !== 'true'));
        });
    }
    const dashboardReturn = initDashboardReturn();
    selectedAgendaDay = dashboardReturn?.agendaDay;
    initManagerShiftDateTime();
    document.getElementById('managerEmployee')?.addEventListener('change', event => {
        event.target.dataset.edited = 'true';
    });
    initShiftTemplateTimePickers();
    initEuropeanTemplateDatePickers();
    const drawerOverlay = document.getElementById('drawerOverlay');
    const drawerToggleBtn = document.getElementById('drawerToggleBtn');
    const drawerCloseBtn = document.getElementById('drawerCloseBtn');

    if (drawerToggleBtn) drawerToggleBtn.addEventListener('click', openDrawer);
    if (drawerCloseBtn) drawerCloseBtn.addEventListener('click', closeDrawer);
    if (drawerOverlay) drawerOverlay.addEventListener('click', closeDrawer);

    const shiftModal = document.getElementById('shiftDetailModal');
    if (shiftModal) {
        shiftModal.addEventListener('click', function(e) {
            if (e.target === shiftModal) closeShiftModal();
        });
    }

    const confirmModal = document.getElementById('confirmActionModal');
    const confirmSubmitBtn = document.getElementById('confirmModalSubmitBtn');
    if (confirmModal) {
        confirmModal.addEventListener('click', function(e) {
            if (e.target === confirmModal) closeConfirmModal();
        });
    }
    if (confirmSubmitBtn) {
        confirmSubmitBtn.addEventListener('click', function() {
            if (pendingConfirmForm) {
                const formToSubmit = pendingConfirmForm;
                formToSubmit.dataset.confirmed = 'true';
                closeConfirmModal();
                formToSubmit.submit();
            }
        });
    }

    // Intercept forms with data-confirm attribute
    document.addEventListener('submit', function(e) {
        const form = e.target;
        if (form && form.dataset && form.dataset.confirm && form.dataset.confirmed !== 'true') {
            e.preventDefault();
            const counter = form.querySelector('select[name="offered_shift"]');
            const detail = counter?.value ? '\nProtisměna – ' + counter.selectedOptions[0].textContent : '';
            openConfirmModal(form.dataset.confirm + detail, form);
        }
    });

    // Keyboard navigation (ESC = close modals/drawer, M = open menu)
    document.addEventListener('keydown', function(event) {
        if (['INPUT', 'TEXTAREA', 'SELECT'].includes(event.target.tagName) || event.target.isContentEditable) return;

        const dialog = pendingConfirmForm ? confirmModal :
            shiftModal?.classList.contains('opacity-100') ? shiftModal : null;
        if (dialog) {
            if (event.key === 'Escape') {
                if (pendingConfirmForm) closeConfirmModal();
                else closeShiftModal();
            } else if (event.key === 'Tab') {
                const controls = dialog.querySelectorAll('button:not(:disabled)');
                const first = controls[0], last = controls[controls.length - 1];
                if (event.target === (event.shiftKey ? first : last)) {
                    event.preventDefault();
                    (event.shiftKey ? last : first).focus();
                }
            }
            return;
        }
        if (event.key === 'Escape') {
            if (isDrawerOpen) closeDrawer();
        } else if ((event.key === 'm' || event.key === 'M') && !event.ctrlKey && !event.metaKey && !event.altKey && !isDrawerOpen) {
            openDrawer();
        }
    });

    // FullCalendar initialization with JSON endpoint
    const calendarEl = document.getElementById('calendar');
    if (calendarEl && typeof FullCalendar !== 'undefined') {
        const eventsUrl = calendarEl.dataset.eventsUrl || '/api/calendar-events/';
        const isManagerCalendar = calendarEl.dataset.managerCalendar === 'true';
        if (isManagerCalendar) {
            const calendarSection = calendarEl.closest('#section-calendar');
            const sectionStack = calendarSection && calendarSection.parentElement;
            if (sectionStack) sectionStack.prepend(calendarSection);
        }
        const moveUrlTemplate = calendarEl.dataset.moveUrlTemplate;
        const employeeFilter = document.getElementById('calendarEmployeeFilter');
        if (employeeFilter && dashboardReturn?.employee) employeeFilter.value = dashboardReturn.employee;
        const showTeam = document.getElementById('calendarShowTeam');
        const compactMonth = window.matchMedia('(max-width: 819px)');
        const mobileWeek = window.matchMedia('(max-width: 700px)');
        const weeklyView = () => {
            if (mobileWeek.matches) return 'agendaWeek';
            if (isManagerCalendar && employeeFilter.value) return 'timeGridWeek';
            return isManagerCalendar ? 'teamWeek' : 'timeGridWeek';
        };
        const toolbar = () => ({
            left: 'title',
            center: mobileWeek.matches ? 'prev,next mobileToday' : 'prev,next today',
            right: `dayGridMonth,${weeklyView()}`
        });
        let timelineTarget;
        const selectEmployee = (id, weekDate, shiftId) => {
            timelineTarget = shiftId;
            employeeFilter.value = String(id);
            showTeam.classList.toggle('hidden', !employeeFilter.value);
            calendarInstance.batchRendering(() => {
                calendarInstance.setOption('headerToolbar', toolbar());
                const current = calendarInstance.view.type;
                if (weekDate || (current !== 'dayGridMonth' && current !== weeklyView())) {
                    // The editable timeline fits one day on phones, the full week on desktop.
                    const timeline = weekDate && mobileWeek.matches;
                    calendarInstance.changeView(timeline ? 'timeGridDay' : weeklyView(), weekDate);
                } else {
                    calendarInstance.refetchEvents();
                }
            });
        };
        const moveShift = async function(info) {
            const shiftId = info.event.extendedProps.shiftId;
            const moveUrl = moveUrlTemplate.replace('/0/move/', `/${shiftId}/move/`);
            const formData = new FormData();
            formData.append('shift_revision', info.event.extendedProps.shiftRevision);
            formData.append('start', info.event.startStr);
            if (info.event.endStr) formData.append('end', info.event.endStr);
            try {
                const response = await fetch(moveUrl, {
                    method: 'POST',
                    headers: {'X-CSRFToken': getCsrfToken()},
                    body: formData,
                    credentials: 'same-origin'
                });
                const result = await response.json();
                if (!response.ok) {
                    info.revert();
                    if (response.status === 409) calendarInstance.refetchEvents();
                    window.alert(result.error || 'Směnu se nepodařilo přesunout.');
                } else {
                    calendarInstance.refetchEvents();
                }
            } catch (error) {
                info.revert();
                window.alert('Při ukládání směny došlo k chybě. Zkuste to znovu.');
            }
        };
        const monthView = dashboardReturn?.calendar
            ? dashboardReturn.calendar === 'dayGridMonth' : !isManagerCalendar;
        calendarInstance = new FullCalendar.Calendar(calendarEl, {
            initialView: monthView ? 'dayGridMonth' : weeklyView(),
            customButtons: {
                mobileToday: {
                    text: 'Dnes',
                    click() {
                        selectedAgendaDay = luxon.DateTime.now().setZone('Europe/Prague').toISODate();
                        const today = calendarEl.querySelector('.agenda-days [aria-current="date"]');
                        if (today) today.click();
                        else calendarInstance.today();
                    }
                }
            },
            dateClick(info) {
                if (mobileWeek.matches && info.view.type === 'dayGridMonth') {
                    selectedAgendaDay = info.dateStr;
                    calendarInstance.changeView('agendaWeek', selectedAgendaDay);
                }
            },
            datesSet(info) {
                if (info.view.type === 'timeGridDay') selectedAgendaDay = info.startStr.slice(0, 10);
            },
            initialDate: dashboardReturn?.date,
            views: {
                agendaWeek: {
                    duration: {weeks: 1}, buttonText: 'Týden',
                    content: (_, h) => renderAgendaWeek(h, calendarInstance, selectEmployee)
                },
                teamWeek: {
                    duration: {weeks: 1},
                    content: (_, h) => renderTeamWeek(h, calendarInstance, employeeFilter, selectEmployee)
                }
            },
            locale: 'cs',
            timeZone: 'Europe/Prague',
            firstDay: 1,
            height: 'auto',
            fixedWeekCount: false,
            dayMaxEvents: compactMonth.matches ? 0 : 2,
            moreLinkClick(info) {
                if (!mobileWeek.matches) return 'popover';
                selectedAgendaDay = luxon.DateTime.fromJSDate(info.date, {zone: 'Europe/Prague'}).toISODate();
                return 'agendaWeek';
            },
            moreLinkContent: ({num}, h) => compactMonth.matches
                ? h('span', {className: 'month-count'}, num,
                    h('span', {className: 'month-status-dots', 'aria-hidden': 'true'},
                        h('i', {className: 'assigned'}), h('i', {className: 'market'}), h('i', {className: 'offered'})))
                : `+${num} ${num < 5 ? 'další' : 'dalších'}`,
            moreLinkHint: () => 'Zobrazit všechny směny tohoto dne',
            closeHint: 'Zavřít',
            dayPopoverFormat: {weekday: 'long', day: 'numeric', month: 'long'},
            slotEventOverlap: false,
            allDaySlot: false,
            headerToolbar: toolbar(),
            buttonText: {
                today: 'Dnes',
                month: 'Měsíc',
                week: 'Týden'
            },
            editable: isManagerCalendar,
            eventStartEditable: isManagerCalendar,
            eventDurationEditable: isManagerCalendar,
            // A cached month contains read-only day segments, not the editable shifts of the time grid.
            lazyFetching: false,
            events: async function(fetchInfo) {
                const url = new URL(eventsUrl, window.location.origin);
                if (isManagerCalendar) {
                    url.searchParams.set('all', '1');
                    if (employeeFilter && employeeFilter.value) {
                        url.searchParams.set('employee', employeeFilter.value);
                    }
                }
                url.searchParams.set('start', fetchInfo.startStr);
                url.searchParams.set('end', fetchInfo.endStr);
                const response = await fetch(url, {credentials: 'same-origin'});
                if (!response.ok) throw new Error(`Kalendář se nepodařilo načíst (${response.status}).`);
                const events = await response.json();
                if (!Array.isArray(events)) throw new Error('Server vrátil neplatná data kalendáře.');
                const timedEvents = events.map(annotateCalendarEventTimes);
                return calendarInstance.view.type.startsWith('timeGrid')
                    ? timedEvents
                    : timedEvents.flatMap(splitMultiDayCalendarEvent);
            },
            eventSourceFailure: function(error) {
                console.error('Načtení kalendáře selhalo:', error);
                let message = calendarEl.querySelector('[data-calendar-error]');
                if (!message) {
                    message = document.createElement('p');
                    message.dataset.calendarError = 'true';
                    message.setAttribute('role', 'alert');
                    message.className = 'mb-3 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-200';
                    calendarEl.prepend(message);
                }
                message.textContent = `Kalendář se nepodařilo načíst: ${error.message || 'zkontrolujte připojení a zkuste to znovu.'}`;
            },
            eventSourceSuccess: function() {
                const message = calendarEl.querySelector('[data-calendar-error]');
                if (message) message.remove();
            },
            eventTimeFormat: {
                hour: '2-digit',
                minute: '2-digit',
                hour12: false
            },
            eventContent: function(arg, h) {
                if (arg.view.type === 'dayGridMonth') return renderMonthShift(h, arg.event);
                const content = document.createElement('span');
                content.className = 'calendar-week-content';
                const time = document.createElement('time');
                time.className = 'calendar-week-time';
                const formatDateTime = value => value
                    ? new Intl.DateTimeFormat('cs-CZ', {dateStyle: 'short', timeStyle: 'short', timeZone: 'Europe/Prague'}).format(value)
                    : '';
                const eventProps = arg.event.extendedProps;
                const overnight = Boolean(eventProps.calendarOvernight);
                const startsThisSegment = arg.isStart || arg.timeText.startsWith(eventProps.calendarStartTime || '');
                const endsThisSegment = arg.isEnd || arg.timeText.includes(eventProps.calendarEndTime || '\u0000');
                if (overnight && !startsThisSegment) {
                    time.textContent = endsThisSegment ? `↳ do ${eventProps.calendarEndTime}` : '↳ pokračuje';
                } else if (overnight) {
                    time.textContent = `${eventProps.calendarStartTime}–${eventProps.calendarEndTime}`;
                } else {
                    const timeRange = arg.timeText.match(/(\d{2}:\d{2})\D+(\d{2}:\d{2})/);
                    time.textContent = timeRange ? `${timeRange[1]}–${timeRange[2]}` : arg.timeText;
                }
                content.title = `${arg.event.title} · ${formatDateTime(arg.event.start)}–${formatDateTime(arg.event.end)}`;
                const title = document.createElement('span');
                title.className = 'calendar-week-title';
                title.textContent = arg.event.title;
                content.append(time);
                if (!overnight || startsThisSegment) content.append(title);
                return {domNodes: [content]};
            },
            displayEventEnd: true,
            eventDidMount(info) {
                if (info.view.type !== 'timeGridDay' || info.event.extendedProps.shiftId !== timelineTarget) return;
                requestAnimationFrame(() => {
                    const viewport = info.el.closest('.fc-view-harness');
                    if (!viewport) return;
                    viewport.scrollTop += info.el.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 45;
                    timelineTarget = null;
                });
            },
            eventClick: function(info) {
                const edit = isManagerCalendar && info.view.type === 'dayGridMonth'
                    ? () => selectEmployee(info.event.extendedProps.employeeId, info.event.start) : null;
                openShiftModal(info.event, edit);
            },
            eventDrop: moveShift,
            eventResize: moveShift
        });
        const filter = document.querySelector('.roster-filter');
        if (filter) {
            calendarInstance.on('datesSet', info => { filter.hidden = info.view.type !== 'teamWeek'; });
            filter.addEventListener('input', () => {
                rosterFilter.query = normalizeName(document.getElementById('rosterSearch').value);
                rosterFilter.scheduled = document.getElementById('rosterScheduled').checked;
                calendarInstance.render();
            });
        }
        calendarInstance.render();
        mobileWeek.addEventListener('change', () => {
            calendarInstance.batchRendering(() => {
                calendarInstance.setOption('headerToolbar', toolbar());
                if (calendarInstance.view.type !== 'dayGridMonth') calendarInstance.changeView(weeklyView());
            });
        });
        compactMonth.addEventListener('change', () => {
            calendarInstance.setOption('dayMaxEvents', compactMonth.matches ? 0 : 2);
        });
        if (employeeFilter) {
            showTeam.classList.toggle('hidden', !employeeFilter.value);
            showTeam.addEventListener('click', () => selectEmployee(''));
            employeeFilter.addEventListener('change', () => selectEmployee(employeeFilter.value));
        }
    }

    if (document.getElementById('section-shifts')) {
        const targetId = document.getElementById('dashboardMain').dataset.noticeTarget;
        const target = targetId && document.getElementById(targetId);
        if (target) {
            const view = targetId.startsWith('team-') ? 'manager' :
                targetId.startsWith('market-') ? 'market' : 'shifts';
            switchView(view, true);
            const panel = target.closest('details');
            if (panel) panel.open = true;
            target.tabIndex = -1;
            target.classList.add('notice-target');
            requestAnimationFrame(() => {
                target.focus({preventScroll: true});
                target.scrollIntoView({block: target.matches('.upcoming-row') ? 'start' : 'center'});
            });
        } else {
            showDashboard(dashboardReturn?.view || location.hash, true);
        }
        const url = new URL(location.href);
        if (url.searchParams.has('notice') || url.searchParams.has('my_shift')) {
            url.searchParams.delete('notice');
            url.searchParams.delete('my_shift');
            history.replaceState(null, '', url);
        }
        window.addEventListener('hashchange', () => showDashboard(location.hash));
    }
});
