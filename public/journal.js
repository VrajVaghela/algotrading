/* Diary data belongs to the current sign-in only. */
let journalOffset = 0, editingNote = null, journalRequest = 0;

function clearJournal() {
    journalRequest++;
    $('fitForm').reset();
    $('reviewForm').reset();
    $('readinessResult').replaceChildren();
    $('fitResult').textContent = $('startWarnings').textContent = '';
    $('fitExample').hidden = true;
    $('fitSymbol').value = 'RELIANCE';
    $('journalEditor').reset();
    $('journalTimeline').replaceChildren();
    $('journalMore').hidden = true;
    $('journalStatus').textContent = $('stopReason').value = '';
}

function diaryAction(handler) {
    return async event => {
        event.preventDefault();
        const token = state.token;
        if (!token) return $('authToggleBtn').click();
        $('journalStatus').textContent = '';
        try {
            await handler(event, token);
        } catch (error) {
            if (token === state.token) $('journalStatus').textContent = error.message;
        }
    };
}

function entryCard(entry) {
    const card = document.createElement('article');
    const when = new Date(entry.created_at).toLocaleString('en-IN', {timeZone:'Asia/Kolkata'});
    card.innerHTML = `<small>#${entry.id} · ${escapeHtml(entry.source)} · ${when} IST</small>
        <h3>${escapeHtml(entry.title)}</h3><p>${escapeHtml(entry.body)}</p>
        <small>${entry.tags.map(escapeHtml).join(' · ')}</small>`;
    if (entry.kind !== 'note') {
        const details = document.createElement('details');
        details.innerHTML = '<summary>View record</summary><pre class="spec-box"></pre>';
        details.querySelector('pre').textContent = JSON.stringify(entry.detail, null, 2);
        card.append(details);
        return card;
    }
    const buttons = document.createElement('div');
    buttons.className = 'row-actions';
    buttons.innerHTML = '<button class="btn-secondary">Edit</button><button class="btn-ghost">Delete</button>';
    buttons.firstChild.onclick = () => {
        editingNote = entry.id;
        $('noteTitle').value = entry.title;
        $('noteBody').value = entry.body;
        $('noteTags').value = entry.tags.join(', ');
        $('noteTitle').focus();
    };
    buttons.lastChild.onclick = diaryAction(async (_, token) => {
        if (!confirm('Delete this note?')) return;
        await api('/api/journal/' + entry.id, {method:'DELETE'});
        if (token !== state.token) return;
        if (editingNote === entry.id) $('journalEditor').reset();
        await timeline();
    });
    card.append(buttons);
    return card;
}

async function timeline(append = false) {
    const sequence = ++journalRequest;
    const token = state.token;
    const start = append ? journalOffset : 0;
    if (!append) $('journalTimeline').replaceChildren();
    $('journalMore').hidden = true;
    if (!token) {
        $('journalStatus').textContent = 'Sign in to open your private journal.';
        return;
    }
    const data = await api('/api/journal?' + new URLSearchParams({kind:$('journalKind').value, offset:start}));
    if (token !== state.token || sequence !== journalRequest) return;
    $('journalStatus').textContent = '';
    journalOffset = start + data.entries.length;
    $('journalTimeline').append(...data.entries.map(entryCard));
    if (!journalOffset) $('journalTimeline').textContent = 'No entries yet.';
    $('journalMore').hidden = !data.more;
}

$('journalEditor').onreset = () => editingNote = null;
$('journalEditor').onsubmit = diaryAction(async (_, token) => {
    const data = {title:$('noteTitle').value, body:$('noteBody').value,
        tags:$('noteTags').value.split(',').map(t => t.trim()).filter(Boolean)};
    await api('/api/journal' + (editingNote ? '/' + editingNote : ''), {
        method:editingNote ? 'PUT' : 'POST', body:JSON.stringify(data)
    });
    if (token !== state.token) return;
    $('journalEditor').reset();
    $('journalKind').value = '';
    await timeline();
});
$('journalKind').onchange = $('journalRefresh').onclick = diaryAction(() => timeline());
$('journalMore').onclick = diaryAction(() => timeline(true));
document.querySelector('[data-view="journal"]').addEventListener('click', () => {
    timeline().catch(error => $('journalStatus').textContent = error.message);
});
$('reportPeriod').value = new Date(Date.now() + 330 * 60000).toISOString().slice(0,7);
document.querySelectorAll('[data-export]').forEach(button => {
    button.onclick = diaryAction(async (_, token) => {
        const format = button.dataset.export;
        const period = $('reportPeriod').value.trim();
        const response = await fetch('/api/journal/report?' + new URLSearchParams({period,format}),
            {headers:authHeaders(false)});
        if (!response.ok) throw new Error((await response.json()).error);
        const url = URL.createObjectURL(await response.blob());
        if (state.token === token) {
            const link = document.createElement('a');
            link.href = url;
            link.download = 'journal-' + period + '.' + format;
            link.click();
        }
        setTimeout(() => URL.revokeObjectURL(url), 2000);
    });
});

$('fitForm').onsubmit = diaryAction(async (_, token) => {
    const data = Object.fromEntries(new FormData($('fitForm')));
    for (const input of $('fitForm').querySelectorAll('input')) data[input.name] = input.valueAsNumber;
    data.drawdown_tolerance /= 100;
    const result = await api('/api/journal/fit-questionnaire', {method:'POST', body:JSON.stringify(data)});
    if (token !== state.token) return;
    $('fitResult').textContent = [result.families.join(' · '), 'Illustrative annual target ' +
        (result.band.target * 100).toFixed(1) + '%', 'Minimum capital ₹' +
        Math.ceil(result.minimum_capital).toLocaleString('en-IN'), ...result.warnings, result.assumptions].join('. ');
    $('fitExample').hidden = false;
    $('fitTemplate').onclick = diaryAction(async () => {
        const field = $('fitSymbol');
        if (!field.reportValidity()) return;
        const symbol = field.value.toUpperCase();
        const {builtin} = await api('/api/library');
        const template = builtin.find(item => item.id === result.template);
        if (!template || token !== state.token) return;
        template.spec.universe.symbols = [symbol];
        $('paperSymbol').value = symbol;
        setSpec(template.spec, {explanation:template.description});
        document.querySelector('[data-view="studio"]').click();
        window.scrollTo(0, 0);
    });
    await timeline();
});

const evidenceNames = {
    eligible_daily_CNC: 'Eligible daily CNC strategy', account_binding: 'Matched broker account',
    four_weeks_forward_paper: 'Four weeks of forward paper trading', clean_divergence: 'Matching decisions and fills',
    one_clean_holdout: 'Uncontaminated holdout', significance_review: 'Significance review',
    current_costs: 'Verified costs', speed_limit: 'Trading frequency', minimum_capital: 'Minimum capital',
    risk_limits: 'Risk limits', broker_health: 'Broker identity', broker_terms: 'Broker terms',
    connectivity: 'Connectivity', backup: 'Backup access', recovery: 'Recovery drill', discipline: 'Drawdown plan'
};

function reviewAction(save) {
    return diaryAction(async (_, token) => {
        const session_id = $('reviewSession').valueAsNumber;
        if (!$('reviewSession').reportValidity()) return;
        const path = '/api/journal/go-live-checklist';
        const input = {session_id, reason:$('reviewForm').elements.reason.value};
        for (const box of $('reviewForm').querySelectorAll('[type=checkbox]')) input[box.name] = box.checked;
        const output = $('readinessResult');
        output.textContent = 'Checking…';
        try {
            const result = await (save ? api(path, {method:'POST', body:JSON.stringify(input)})
                : api(path + '?session_id=' + session_id));
            if (token !== state.token || session_id !== $('reviewSession').valueAsNumber) return;
            output.innerHTML = '<h3>' + (result.ready ? 'Evidence complete' : result.gaps.length + ' gaps') +
                ' · ' + result.forward_days + ' forward days</h3>' +
                Object.entries(result.checks).map(([key, pass]) =>
                    `<div class="evidence"><span>${escapeHtml(evidenceNames[key] || key)}</span><b class="${pass ? 'pos' : 'neg'}">${pass ? 'Met' : 'Missing'}</b></div>`).join('');
            if (save) await timeline();
        } catch (error) {
            if (token === state.token) output.textContent = error.message;
        }
    });
}
$('reviewSession').oninput = () => {
    $('readinessResult').replaceChildren();
    for (const box of $('reviewForm').querySelectorAll('[type=checkbox]')) box.checked = false;
    $('reviewForm').elements.reason.value = '';
};
$('reviewForm').onsubmit = reviewAction(true);
$('checkReadiness').onclick = reviewAction(false);
