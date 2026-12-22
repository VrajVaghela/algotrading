/* Diary data belongs to the current sign-in only. */
let journalOffset = 0, editingNote = null, journalRequest = 0;

function clearJournal() {
    journalRequest++;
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
