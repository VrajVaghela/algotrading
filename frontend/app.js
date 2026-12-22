const API_BASE = window.location.origin;
const state = {
    token: localStorage.getItem('at_token') || null,
    user: null,
    currentSpec: null,
    nlText: '',
    paperSessionId: null,
    paperTimer: null,
    studioChart: null,
    equityChart: null,
    drawdownChart: null,
    paperChart: null,
    authMode: 'login',
};

const $ = (id) => document.getElementById(id);

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function authHeaders(hasJsonBody = true) {
    const h = {};
    if (hasJsonBody) h['Content-Type'] = 'application/json';
    if (state.token) h.Authorization = `Bearer ${state.token}`;
    return h;
}

async function api(path, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const hasJsonBody = method !== 'GET' && method !== 'HEAD';
    const res = await fetch(`${API_BASE}${path}`, {
        ...options,
        credentials: 'same-origin',
        headers: { ...authHeaders(hasJsonBody), ...(options.headers || {}) },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.success === false) {
        const error = new Error(data.error || data.errors?.join('; ') || `Request failed (${res.status})`);
        error.response = data;
        throw error;
    }
    return data;
}

function setLoading(on) {
    $('loadingOverlay').classList.toggle('hidden', !on);
}

function showMetrics(el, summary, metrics) {
    const ret = summary?.total_return_pct ?? metrics?.returns?.total_return_pct ?? 0;
    const sharpe = metrics?.risk?.sharpe_ratio ?? metrics?.sharpe_ratio ?? '—';
    const dd = metrics?.risk?.max_drawdown_pct ?? metrics?.max_drawdown_pct ?? '—';
    const wr = metrics?.trades?.win_rate ?? metrics?.win_rate ?? '—';
    const trades = metrics?.trades?.total_trades ?? metrics?.total_trades ?? summary?.trades ?? '—';
    el.innerHTML = [
        metric('Return', `${Number(ret).toFixed(2)}%`, ret >= 0),
        metric('Sharpe', sharpe === '—' ? '—' : Number(sharpe).toFixed(2)),
        metric('Max DD', dd === '—' ? '—' : `${Number(dd).toFixed(2)}%`, Number(dd) >= 0),
        metric('Win rate', wr === '—' ? '—' : `${Number(wr).toFixed(1)}%`),
        metric('Trades', trades),
        metric('Final', summary?.final_value != null ? `₹${Number(summary.final_value).toLocaleString()}` : '—'),
    ].join('');
    // Survey Contour raise: cascade cell updates like fixed flap cells
    requestAnimationFrame(() => {
        el.querySelectorAll('.metric-card').forEach((card, i) => {
            card.style.animationDelay = `${i * 45}ms`;
            card.classList.add('cascade');
        });
    });
}

function metric(label, value, positive, placeholder = false) {
    let cls = '';
    if (typeof positive === 'boolean') cls = positive ? 'pos' : 'neg';
    const ph = placeholder ? ' is-placeholder' : '';
    return `<div class="metric-card${ph}"><div class="label">${label}</div><div class="value ${cls}">${value}</div></div>`;
}

function showPlaceholderMetrics(el) {
    el.innerHTML = [
        metric('Return', '—.—%', false, true),
        metric('Sharpe', '—.—', false, true),
        metric('Max DD', '—.—%', false, true),
        metric('Win rate', '—.—%', false, true),
        metric('Trades', '—', false, true),
        metric('Final', '₹—', false, true),
    ].join('');
}

function renderTrades(tbody, trades) {
    tbody.innerHTML = (trades || []).slice(0, 40).map(t => `
        <tr>
            <td>${escapeHtml(t.entry_date || '')}</td>
            <td>${escapeHtml(t.exit_date || t.date || '')}</td>
            <td>${escapeHtml(t.side || t.symbol || '')}</td>
            <td class="${(t.pnl ?? t.gross_pnl ?? t.pnl_percent ?? 0) >= 0 ? 'pos' : 'neg'}">
                ${t.pnl != null ? `₹${Number(t.pnl).toFixed(2)}` : ''}
                ${t.pnl == null && t.gross_pnl != null ? `₹${Number(t.gross_pnl).toFixed(2)} gross` : ''}
                ${t.pnl_percent != null ? ` (${Number(t.pnl_percent).toFixed(2)}%)` : ''}
            </td>
        </tr>
    `).join('') || '<tr><td colspan="4">No trades</td></tr>';
    requestAnimationFrame(() => {
        tbody.querySelectorAll('tr').forEach((row, i) => {
            row.style.animationDelay = `${i * 30}ms`;
            row.classList.add('cascade');
        });
    });
}

function revealContourChart(emptyId, canvas) {
    const empty = emptyId ? $(emptyId) : null;
    if (empty) empty.classList.add('hidden');
    canvas.classList.remove('hidden');
}

function lineChart(canvas, labels, values, existing, color = '#dfdfdf') {
    if (existing) existing.destroy();
    const datasets = [{
        data: values, borderColor: color, borderWidth: 1.6, fill: true, pointRadius: 0,
        backgroundColor: ({chart}) => {
            const area = chart.chartArea;
            if (!area) return 'transparent';
            const gradient = chart.ctx.createLinearGradient(0,area.top,0,area.bottom);
            gradient.addColorStop(0,color+'40');
            gradient.addColorStop(1,color+'00');
            return gradient;
        }
    }];
    return new Chart(canvas, {
        type: 'line',
        data: { labels, datasets },
        options: {
            interaction: {mode:'index', intersect:false},
            plugins: { legend: { display: false } },
            scales: {
                x: {
                    ticks: { maxTicksLimit: 6, color: '#aaa', font: { family: 'Inter', weight: '600' } },
                    grid: { color: 'rgba(47, 74, 110, 0.08)' },
                    border: { color: '#303030' },
                },
                y: {
                    ticks: { color: '#aaa', font: { family: 'Inter', weight: '600' } },
                    grid: { color: 'rgba(255, 255, 255, 0.08)', lineWidth: 1 },
                    border: { color: '#303030' },
                },
            },
            animation: {
                duration: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 550,
                easing: 'easeOutQuart',
            },
        },
    });
}

function applyRiskToSpec(spec) {
    const out = JSON.parse(JSON.stringify(spec || {}));
    out.constraints = Object.assign({}, out.constraints || {}, {
        stop_loss_pct: parseFloat($('riskStop')?.value || '0') || null,
        take_profit_pct: parseFloat($('riskTake')?.value || '0') || null,
        max_drawdown_pct: parseFloat($('riskMaxDd')?.value || '0') || null,
    });
    return out;
}

const seasonalRules = ['january_reversal','monthly_momentum','april_reversal'];

function setSpec(spec, meta = {}) {
    state.currentSpec = spec;
    state.studioSheet = null;
    $('forecastCharts').hidden = true;
    $('forecastStatus').textContent = '';
    const intraday = spec?.execution?.execution_session === 'intraday_open_close';
    $('forecastProtection').value = spec?.protection ? JSON.stringify(spec.protection, null, 2) : '';
    $('forecastProtection').disabled = intraday;
    const seasonal = seasonalRules.includes(spec?.forecast?.rules[0]?.type);
    $('seasonalControls').hidden = !seasonal;
    $('seasonalResults').innerHTML = '';
    $('momentumSide').hidden = !spec?.forecast?.rules.some(r => ['xs_momentum','ts_momentum'].includes(r.type));
    $('momentumShort').checked = !$('momentumSide').hidden && !!spec?.constraints?.allow_short;
    $('gapControls').hidden = !intraday;
    for (const id of ['forecastWeights','forecastFdm','forecastCapital','forecastVol','estimateScalar']) {
        $(id).disabled = intraday;
    }
    if (intraday) {
        $('gapDeadline').value = spec.execution.deadline;
        $('gapEntry').value = spec.execution.open_impact * 10000;
        $('gapExit').value = spec.execution.close_impact * 10000;
        $('gapBudget').value = spec.sizing.value <= 1 ? spec.sizing.value * 100 : spec.sizing.value;
        $('gapShort').checked = !!spec.constraints.allow_short;
        $('gapShort').disabled = spec.forecast.rules[0].type === 'buy_on_gap';
    }
    if (spec?.forecast) {
        $('forecastSymbols').value = spec.universe.symbols.join(',');
        if (intraday || spec.universe.symbols.length > 1) $('forecastSource').value = 'yahoo';
        $('forecastRules').value = JSON.stringify(spec.forecast.rules, null, 2);
        $('forecastWeights').value = spec.forecast.weights_method ?? 'equal';
        $('forecastFdm').value = spec.forecast.fdm ?? 'auto';
        const vol = spec.sizing.target_annual_vol ?? spec.sizing.value ?? 20;
        $('forecastVol').value = vol <= 1 ? vol*100 : vol;
        $('forecastCapital').value = spec.execution.capital_mode ?? 'compounding';
        $('paperExecMode').value = 'paper';
    }
    $('fillTiming').disabled = !spec || intraday || seasonal;
    $('fillTiming').value = spec?.execution?.fill ?? (!spec || spec.version === 2 ? 'next_open' : 'same_close');
    $('fillWarning').hidden = $('fillTiming').value !== 'same_close';
    $('costPreset').disabled = !spec || intraday || $('fillTiming').value === 'same_close';
    $('costPreset').value = spec?.execution?.cost_preset || '';
    $('costPreview').hidden = !$('costPreset').value;
    $('costResult').textContent = '';
    $('fillSummary').textContent = '';
    $('specPreview').textContent = JSON.stringify(spec, null, 2);
    $('specExplanation').textContent = meta.explanation || '';
    $('specWarnings').innerHTML = (meta.warnings || []).map(w => `<li>${escapeHtml(w)}</li>`).join('');
    if (meta.llm_disclosure) {
        $('specWarnings').innerHTML += `<li class="muted">${escapeHtml(meta.llm_disclosure)}</li>`;
    }
    const ready = !!spec;
    $('studioBacktestBtn').disabled = !ready;
    $('studioReport').disabled = !ready || intraday || !!(spec?.forecast && spec.universe.symbols.length > 1);
    $('studioSaveBtn').disabled = !ready;
    const noPaper = !ready || (spec.forecast && spec.execution.capital_mode === 'fixed');
    $('studioPaperBtn').disabled = !!noPaper;
    $('paperStartBtn').disabled = !!noPaper;
}

function forecastData(spec) {
    if (!spec?.forecast) return {};
    const source = $('forecastSource').value;
    if (spec.execution?.execution_session === 'intraday_open_close') {
        if (source !== 'yahoo') throw new Error('Select Yahoo intraday history for MIS replay.');
        return {source, timeframe:spec.universe.timeframe, lookback:1500};
    }
    if (!source) throw new Error('Choose daily history under Forecast calibration & replay.');
    if (spec.universe.symbols.length > 1 && source === 'csv') throw new Error('Choose Yahoo for independent instruments.');
    if (seasonalRules.includes(spec.forecast.rules[0]?.type)) {
        const holidays = $('seasonalHolidays').value.split(',').map(d => d.trim()).filter(Boolean);
        return {source,timeframe:'1d',lookback:1250,portfolio:{holidays}};
    }
    return {source, timeframe:'1d', lookback:500, symbol:spec.universe.symbols[0]};
}

$('loadReversion').addEventListener('click', async () => {
    try {
        setLoading(true);
        const {builtin} = await api('/api/library?tag=forecast');
        const item = builtin.find(t => t.id === $('reversionTemplate').value);
        if (!item) throw new Error('Template unavailable');
        setSpec(item.spec, {explanation:item.description});
        $('forecastSource').value = 'yahoo';
        $('forecastStatus').textContent = `${item.name} loaded. Preview edits before running.`;
    } catch (e) {
        $('forecastStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

function showForecast(history) {
    if (!history?.length) return;
    const last = history.at(-1);
    $('forecastStatus').textContent = `${last.inputs.as_of} · Forecast ${reportNumber(last.forecast)} · ` +
        `Target ${last.target} shares · Delta ${last.delta} (${last.reason})`;
    $('forecastCharts').hidden = false;
    const labels = history.map(p => p.inputs.as_of.slice(0,10));
    state.forecastCurve = lineChart($('forecastCurve'), labels, history.map(p => p.forecast), state.forecastCurve);
    state.forecastTargets = lineChart($('forecastTargets'), labels, history.map(p => p.target), state.forecastTargets);
    $('forecastDecision').textContent = JSON.stringify(last, null, 2);
}

$('previewForecast').addEventListener('click', async () => {
    $('forecastCharts').hidden = true;
    $('seasonalResults').innerHTML = '';
    $('forecastStatus').textContent = 'Simulating daily targets…';
    try {
        setLoading(true);
        const symbols = $('forecastSymbols').value.split(',').map(s => s.trim());
        const fdm = $('forecastFdm').value.trim();
        const rules = JSON.parse($('forecastRules').value);
        const grouped = rules.some(r => ['xs_linear_mr','pair_spread',...seasonalRules].includes(r.type));
        const fill = $('fillTiming').value === 'next_close' ? 'next_close' : 'next_open';
        const spec = applyRiskToSpec({
            name:'Daily forecast', version:2, universe:{symbols, timeframe:'1d'},
            forecast:{rules, weights_method:$('forecastWeights').value, fdm:fdm === 'auto' ? fdm : Number(fdm)},
            constraints:{allow_short:grouped || (!$('momentumSide').hidden && !!$('momentumShort').checked)},
            sizing:{mode:'volatility_target', value:Number($('forecastVol').value)/100, max_leverage:1},
            execution:{fill, capital_mode:$('forecastCapital').value, cost_preset:$('costPreset').value || undefined},
        });
        const gap = rules.some(r => ['buy_on_gap','opening_momentum'].includes(r.type));
        if ($('forecastProtection').value.trim()) spec.protection = JSON.parse($('forecastProtection').value);
        if (gap) {
            if ($('gapControls').hidden) throw new Error('Load an intraday template to set costs and deadline.');
            spec.universe.timeframe = state.currentSpec.universe.timeframe;
            spec.forecast = {rules};
            spec.constraints.allow_short = !!$('gapShort').checked;
            spec.sizing = {mode:'percent_equity',value:Number($('gapBudget').value)/100};
            spec.execution = {...state.currentSpec.execution, deadline:$('gapDeadline').value,
                open_impact:Number($('gapEntry').value)/10000, close_impact:Number($('gapExit').value)/10000};
        }
        const data = await api(gap || symbols.length > 1 ? '/api/backtest/dsl' : '/api/forecast/preview', {
            method:'POST', body:JSON.stringify({spec,...forecastData(spec)}),
        });
        setSpec(data.spec, data);
        if (data.portfolio) {
            showFillSummary(data);
            $('forecastStatus').textContent = $('fillSummary').textContent;
        } else showForecast(data.history);
    } catch (e) {
        $('forecastStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

/* Shared strategy and simulated paper reports */
const reportNumber = (n, factor = 1) => Number.isFinite(n) ? (n * factor).toFixed(2) : '—';

let opsRequest = 0, accessRequest = 0, parityRequest = 0;
function clearOps() {
    opsRequest++;
    $('opsStatus').textContent = $('opsUnits').textContent = '';
    $('opsResults').innerHTML = '';
    state.opsChart?.destroy();
    state.opsChart = null;
}
function matchStatus(data) {
    if (data.cancel_pending) return 'Cancellation unconfirmed. Reconcile again; fills can still arrive.';
    return data.matched ? 'Matched' : `Check: ${data.issues.join(', ').replaceAll('_', ' ')}`;
}
async function inspectOps(action) {
    const session_id = Number($('opsSession').value);
    const order = $('opsOrder').value.trim();
    const cancel = action === 'cancel';
    if (cancel && (!order || !window.confirm(`Request cancellation of order ${order} in session ${session_id}?`))) return;
    clearOps();
    const request = opsRequest;
    $('opsStatus').textContent = 'Checking…';
    try {
        const path = cancel ? `orders/${encodeURIComponent(order)}/cancel` : 'reconcile';
        const data = action === 'compare' ? await api(`/api/ops/divergence/${session_id}`)
            : await api(`/api/ops/${path}`, {method:'POST',body:JSON.stringify(cancel ? {session_id,confirm_cancel:true} : {session_id})});
        if (opsRequest !== request) return;
        $('opsStatus').textContent = [matchStatus(data), ...(data.hypotheses || [])].join(' · ');
        const rows = data.history ? [
            ['Residual P&L (₹)', reportNumber(data.residual_pnl)],
            ...data.fills.slice(-50).map(f => [f.date, `${f.quantity}/${f.expected_quantity} shares · ${reportNumber(f.slippage_bps)} bps · ${f.fee_delta == null ? 'estimated fees' : 'fee difference'} ₹${reportNumber(f.fee_delta ?? f.fee_estimate)}`])
        ] : [
            ['Cash (broker / ledger)', `₹${reportNumber(data.cash)} / ₹${reportNumber(data.expected_cash)}`],
            ['Pending IDs', data.pending.join(', ') || 'None'],
            ...Array.from(new Set([...Object.keys(data.positions),...Object.keys(data.expected_positions)]))
                .map(s => [s, `${data.positions[s] || 0} broker / ${data.expected_positions[s] || 0} ledger · ${data.settled[s] || 0} settled available · ${data.unsettled[s] || 0} unsettled`])
        ];
        $('opsResults').innerHTML = `<table><tbody>${rows.map(([label,value]) =>
            `<tr><th>${escapeHtml(label)}</th><td>${escapeHtml(value)}</td></tr>`).join('')}</tbody></table>`;
        if (data.history?.length) {
            $('opsUnits').textContent = data.mode === 'paper' ? 'Equity difference (₹)' : 'Requested minus expected shares';
            state.opsChart = lineChart($('opsChart'),data.history.map(p=>p.date),data.history.map(p=>p.difference));
        }
    } catch (e) {
        if (opsRequest === request) $('opsStatus').textContent = e.message;
    }
}
$('opsSession').addEventListener('input',clearOps);
$('opsReconcile').addEventListener('click',()=>inspectOps('reconcile'));
$('opsCompare').addEventListener('click',()=>inspectOps('compare'));
$('opsCancel').addEventListener('click',()=>inspectOps('cancel'));
$('opsHealth').addEventListener('click',async ()=>{
    const request = ++accessRequest;
    try {
        const {brokers} = await api('/api/ops/health');
        if (request === accessRequest) $('opsAccess').textContent = Object.entries(brokers)
            .map(([name,info])=>`${name}: ${info.ok ? 'connected' : 'unavailable'}`).join(' · ') || 'No authorized broker.';
    } catch (e) {
        if (request === accessRequest) $('opsAccess').textContent = e.message;
    }
});
let dailyRequest = 0, dailyRunId = null;
function clearDaily() {
    dailyRequest++;
    dailyRunId = null;
    $('dailyStatus').textContent = $('dailyResults').innerHTML = '';
    $('dailyDecision').hidden = $('dailyExecute').hidden = true;
    $('dailyConfirmLive').checked = false;
}
function showDaily(run) {
    dailyRunId = run.id;
    const ticket = run.ticket;
    $('dailyStatus').textContent = [run.status, run.detail?.reason, ticket ? `Ticket ${ticket.status}` : 'No ticket']
        .filter(Boolean).join(' · ');
    const rows = [
        ...(run.steps || []).map(step => [step.name.replaceAll('_', ' '), JSON.stringify(step.result)]),
        ...(run.detail?.quality || []).flatMap(item => (item.warnings || []).map(warning => [`${item.symbol} warning`, warning])),
        ...(ticket ? [['Frozen ticket', JSON.stringify(ticket.intent)]] : []),
    ];
    $('dailyResults').innerHTML = `<table><tbody>${rows.map(([label, value]) =>
        `<tr><th>${escapeHtml(label)}</th><td>${escapeHtml(value)}</td></tr>`).join('')}</tbody></table>`;
    $('dailyDecision').hidden = !(ticket && ticket.status === 'proposed');
    $('dailyExecute').hidden = !(ticket && ticket.intent?.live && ['approved', 'proposed'].includes(ticket.status));
}
async function runDaily(scheduled) {
    const session_id = Number($('opsSession').value);
    const mode = $('dailyMode').value;
    clearDaily();
    const request = dailyRequest;
    $('dailyStatus').textContent = 'Planning…';
    try {
        const body = {session_id, mode};
        if (scheduled !== undefined) body.scheduled = scheduled;
        const data = await api('/api/ops/daily-run', {method:'POST', body: JSON.stringify(body)});
        if (dailyRequest !== request) return;
        if (data.skipped) {
            $('dailyStatus').textContent = 'Skipped: holiday, incomplete session, or ineligible strategy.';
            return;
        }
        showDaily(data.run);
    } catch (e) {
        if (dailyRequest === request) {
            $('dailyStatus').textContent = e.message;
            $('dailyResults').innerHTML = '';
        }
    }
}
async function decideDaily(approve) {
    if (!dailyRunId) return;
    const request = dailyRequest;
    try {
        const data = await api(`/api/ops/tickets/${dailyRunId}/${approve ? 'approve' : 'reject'}`,
            {method:'POST', body: '{}'});
        if (dailyRequest === request) showDaily(data.run);
    } catch (e) {
        if (dailyRequest === request) $('dailyStatus').textContent = e.message;
    }
}
$('opsSession').addEventListener('input', clearDaily);
$('dailyRun').addEventListener('click', () => runDaily());
$('dailySchedule').addEventListener('click', () => runDaily(true));
$('dailyDisable').addEventListener('click', () => runDaily(false));
$('dailyApprove').addEventListener('click', () => decideDaily(true));
$('dailyReject').addEventListener('click', () => decideDaily(false));
$('dailySend').addEventListener('click', async () => {
    if (!dailyRunId) return;
    const request = dailyRequest;
    try {
        const data = await api(`/api/ops/tickets/${dailyRunId}/execute`,
            {method:'POST', body: JSON.stringify({confirm_live: $('dailyConfirmLive').checked === true})});
        if (dailyRequest === request) showDaily(data.run);
    } catch (e) {
        if (dailyRequest === request) $('dailyStatus').textContent = e.message;
    }
});
$('dailyArm').addEventListener('click', async () => {
    const session_id = Number($('opsSession').value);
    try {
        await api('/api/ops/arm', {method:'POST', body: JSON.stringify({
            session_id, confirm_live: $('dailyConfirmLive').checked === true,
        })});
        $('dailyStatus').textContent = 'Session armed for the next execution window.';
    } catch (e) {
        $('dailyStatus').textContent = e.message;
    }
});
$('dailyHistory').addEventListener('click', async () => {
    const request = ++dailyRequest;
    $('dailyStatus').textContent = 'Loading…';
    try {
        const [history, inbox] = await Promise.all([api('/api/ops/runs'), api('/api/ops/alerts')]);
        if (dailyRequest !== request) return;
        const rows = [
            ...history.runs.map(run => [`Run ${run.id} · ${run.session_date}`, `Session ${run.session_id} · ${run.status}`]),
            ...inbox.alerts.map(alert => [alert.acknowledged ? 'Acknowledged' : alert.severity, alert.message]),
        ];
        $('dailyStatus').textContent = `${history.runs.length} runs · ${inbox.alerts.length} alerts`;
        $('dailyResults').innerHTML = `<table><tbody>${rows.map(([label, value]) =>
            `<tr><th>${escapeHtml(label)}</th><td>${escapeHtml(value)}</td></tr>`).join('')}</tbody></table>`;
        $('dailyDecision').hidden = true;
    } catch (e) {
        if (dailyRequest === request) {
            $('dailyStatus').textContent = e.message;
            $('dailyResults').innerHTML = '';
        }
    }
});
$('paperParity').addEventListener('click',async ()=>{
    const request = ++parityRequest;
    try {
        const data = await api(`/api/ops/divergence/${state.paperSessionId}`);
        if (request === parityRequest) $('paperParityStatus').textContent = matchStatus(data);
    } catch (e) {
        if (request === parityRequest) $('paperParityStatus').textContent = e.message;
    }
});

function riskMessage(event) {
    const info = event.detail ?? event;
    return [info.date, info.stage, event.kind, info.reasons?.join(', ') || info.reason]
        .filter(Boolean).join(' · ').replaceAll('_',' ');
}
let limitRequest = 0;
function resetLimits() {
    limitRequest++;
    state.limitVersion = null;
    $('limitValues').value = '';
    $('limitStatus').textContent = '';
    $('limitEvents').innerHTML = '';
    $('saveLimits').disabled = true;
}
async function riskLimits(save) {
    const scope = $('limitScope').value;
    const scope_id = scope === 'account' ? 0 : Number($('limitId').value);
    const query = `?scope=${scope}&scope_id=${scope_id}`;
    if (save && state.limitVersion == null) return;
    if (!save) resetLimits();
    const request = ++limitRequest;
    $('saveLimits').disabled = true;
    try {
        const options = save ? {method:'PUT',body:JSON.stringify({scope,scope_id,version:state.limitVersion,
            limits:JSON.parse($('limitValues').value)})} : {};
        const data = await api('/api/risk/limits'+(save?'':query),options);
        if (request !== limitRequest) return;
        state.limitVersion = data.version;
        $('limitValues').value = JSON.stringify(data.version ? data.limits : data.effective,null,2);
        $('limitStatus').textContent = `${save?'Saved':'Loaded'} version ${data.version} · ${data.version?'Effective':'Inherited or preset'}: ${JSON.stringify(data.effective)}`;
        $('saveLimits').disabled = false;
        $('limitEvents').innerHTML = '';
        const {events} = await api('/api/risk/events'+query);
        if (request !== limitRequest) return;
        $('limitEvents').innerHTML = events.length ? events.map(e =>
            `<p>Session ${escapeHtml(String(e.detail.session_id))} · ${escapeHtml(riskMessage(e))}</p>`).join('') : 'No risk events.';
    } catch (e) {
        if (request !== limitRequest) return;
        $('limitStatus').textContent = e.message;
        $('saveLimits').disabled = state.limitVersion == null;
    }
}
$('limitScope').addEventListener('change',resetLimits);
$('limitId').addEventListener('input',resetLimits);
$('loadLimits').addEventListener('click',() => riskLimits(false));
$('saveLimits').addEventListener('click',() => riskLimits(true));

let adviceRequest = 0;
function resetAdvice() {
    adviceRequest++;
    state.volTarget = null;
    $('useAdvice').disabled = true;
    $('adviceStatus').textContent = '';
    $('stopGuidance').textContent = '';
}
$('adviceFields').addEventListener('input', resetAdvice);
$('getAdvice').addEventListener('click', async () => {
    resetAdvice();
    const request = adviceRequest;
    try {
        const body = {profile:$('volProfile').value, negative_skew:!!$('volSkew').checked,
            personal_cap:Number($('volCap').value)/100};
        if ($('volRun').value) {
            body.significance_id = Number($('volRun').value);
            body.shrinkage = $('volShrink').value;
        } else body.expected_sr = Number($('volSharpe').value);
        const data = await api('/api/risk/vol-target-advice', {method:'POST',body:JSON.stringify(body)});
        if (request !== adviceRequest) return;
        $('adviceStatus').textContent = `Annual target ${reportNumber(data.target,100)}% at net Sharpe ${reportNumber(data.expected_sr)}. ${data.adjustments.join(' ')}`;
        $('stopGuidance').textContent = 'Table 38 · stop distance in daily volatility units → approximate round trips/year: ' +
            Object.entries(data.turnover).map(([x,n]) => `${x}× → ${n}`).join(' · ');
        state.volTarget = data.target;
        $('useAdvice').disabled = !(data.target > 0);
    } catch (e) {
        if (request === adviceRequest) $('adviceStatus').textContent = e.message;
    }
});
$('useAdvice').addEventListener('click', () => {
    if (!(state.volTarget > 0)) return;
    $('forecastVol').value = Number((state.volTarget * 100).toPrecision(12));
    $('useAdvice').disabled = true;
    $('adviceStatus').textContent += ' Copied. Preview a daily forecast in Studio to use it.';
});

$('previewCppi').addEventListener('click', async () => {
    $('cppiResults').innerHTML = '';
    $('cppiStatus').textContent = '';
    try {
        const body = {returns:JSON.parse($('cppiReturns').value), drawdown:Number($('cppiDrawdown').value)/100,
            multiplier:Number($('cppiMultiplier').value), leverage:Number($('cppiLeverage').value)};
        const data = await api('/api/risk/cppi-preview', {method:'POST',body:JSON.stringify(body)});
        $('cppiStatus').textContent = `Final equity ₹${reportNumber(data.final.equity)}. ${data.warnings.join(' ')}`;
        const rows = [...data.history, data.final].map((p,i) => `<tr><th>${i}</th>
            <td>${reportNumber(p.equity)}</td><td>${reportNumber(p.peak)}</td><td>${reportNumber(p.floor)}</td>
            <td>${reportNumber(p.exposure)}</td><td>${p.breached ? 'Breach' : '—'}</td></tr>`).join('');
        $('cppiResults').innerHTML = `<table><thead><tr><th>Step</th><th>Equity</th><th>Peak</th>
            <th>Floor</th><th>Next exposure</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table>`;
    } catch (e) {
        $('cppiStatus').textContent = e.message;
    }
});

function clearRiskScenario() {
    $('riskStatus').textContent = '';
    $('riskNotes').textContent = '';
    $('riskResults').innerHTML = '';
    $('growthPlot').hidden = true;
    state.growthChart?.destroy();
    state.growthChart = null;
}

function showAllocation(data) {
    const choices = {Unconstrained:data.unconstrained, Constrained:data.constrained, ...data.alternatives};
    const rows = Object.entries(choices).map(([label,a]) => `<tr>
        <th>${escapeHtml(label.replaceAll('_',' '))}</th>
        <td>${a.weights.map(w => reportNumber(w)).join(', ')}</td><td>${reportNumber(a.gross)}×</td>
        <td>${reportNumber(a.idle_cash,100)}%</td><td>${reportNumber(a.volatility,100)}%</td>
        <td>${reportNumber(a.growth,100)}%</td></tr>`).join('');
    $('riskResults').innerHTML = `<table><thead><tr><th>Method</th><th>Weights</th><th>Gross</th>
        <th>Idle</th><th>Volatility</th><th>Quadratic growth</th></tr></thead><tbody>${rows}</tbody></table>`;
    $('riskStatus').textContent += ` ${data.penalty === 2 ? 'Half' : 'Full'} Kelly · ${data.iterations} iterations` +
        ` · residual ${data.residual.toExponential(2)} · condition ${reportNumber(data.condition)} · ridge ${data.ridge.toPrecision(3)}.`;
}

function showGrowth(data) {
    $('riskStatus').textContent += ` Best historical ${reportNumber(data.best.historical)}× · ` +
        `resampled ${reportNumber(data.best.empirical)}× · one-period bound ${reportNumber(data.one_period_bound)}×.`;
    const rows = data.curve.map(c => `<tr><th>${reportNumber(c.factor)}×</th>
        <td>${reportNumber(c.historical,100)}</td><td>${reportNumber(c.empirical,100)}</td>
        <td>${reportNumber(c.max_drawdown,100)}</td><td>${reportNumber(c.p95_drawdown,100)}</td>
        <td>${escapeHtml(c.violations.join(', ').replaceAll('_',' ') || 'Eligible')}</td></tr>`).join('');
    $('riskResults').innerHTML = `<table><thead><tr><th>Gross</th><th>Log growth %</th><th>Resampled %</th>
        <th>Max DD %</th><th>95th DD %</th><th>Limits</th></tr></thead><tbody>${rows}</tbody></table>`;
    $('growthPlot').hidden = false;
    state.growthChart = new Chart($('growthChart'), {type:'line',data:{datasets:
        [['historical','#dfdfdf'],['empirical','#34d3a1']].map(([key,borderColor]) => ({
            label:`${key} log growth (%)`,borderColor,
            data:data.curve.map(p => ({x:p.factor,y:p[key] == null ? null : p[key]*100})),
        }))},options:{scales:{x:{type:'linear',title:{display:true,text:'Gross leverage (×)'}}}}});
}

async function riskScenario(kind) {
    clearRiskScenario();
    $('riskStatus').textContent = 'Evaluating training observations…';
    try {
        setLoading(true);
        const body = {period:$('riskPeriod').value, returns:JSON.parse($('riskReturns').value),
            cap:Number($('riskGross').value)};
        if ($('riskTrain').value) body.train_bars = Number($('riskTrain').value);
        if (kind === 'leverage') {
            body.weights = JSON.parse($('riskCandidate').value);
            body.seed = Number($('riskSeed').value);
            body.budget = Number($('riskBudget').value)/100;
        } else {
            body.long_only = $('riskLongOnly').checked;
            body.half = $('riskHalf').checked;
        }
        const data = await api(`/api/risk/${kind}`, {method:'POST',body:JSON.stringify(body)});
        $('riskStatus').textContent = `${data.train_bars} ${data.period} rows · ${data.excluded} excluded.`;
        if (kind === 'leverage') showGrowth(data); else showAllocation(data);
        $('riskNotes').textContent = `Binding limits: ${data.binding.join(', ').replaceAll('_',' ') || 'none'}. ${data.warnings.join(' ')}`;
    } catch (e) {
        clearRiskScenario();
        $('riskStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
}
$('solveKelly').addEventListener('click', () => riskScenario('kelly'));
$('compareRisk').addEventListener('click', () => riskScenario('allocate'));
$('stressRisk').addEventListener('click', () => riskScenario('leverage'));

$('estimateScalar')?.addEventListener('click', async () => {
    $('scalarResults').innerHTML = '';
    $('scalarStatus').textContent = 'Calculating prior-only scalars…';
    try {
        setLoading(true);
        let rules;
        try { rules = JSON.parse($('forecastRules').value); } catch { throw new Error('Invalid forecast rules JSON'); }
        const symbols = $('forecastSymbols').value.split(',').map(s => s.trim()).filter(Boolean);
        if (!$('forecastSource').value) throw new Error('Choose a daily history source.');
        const data = await api('/api/forecast/scalar-estimate', {
            method: 'POST',
            body: JSON.stringify({rules, symbols, source:$('forecastSource').value, timeframe:'1d', lookback:500}),
        });
        $('scalarStatus').textContent = `As of ${data.as_of} · ${data.forecast_units}. ${data.warnings.join(' ')}`;
        const rows = data.rules.flatMap(rule => Object.entries(rule.symbols).map(([symbol, v]) => {
            const fit = rule.method === 'auto' ? `${rule.prior_count} prior · ${rule.fit_start?.slice(0,10) ?? '—'} to ${rule.fit_end?.slice(0,10) ?? '—'}` : rule.method;
            return `<tr><td>${escapeHtml(symbol)} · ${escapeHtml(rule.id)}</td>
                <td>${reportNumber(v.raw)} ${escapeHtml(rule.units)}</td>
                <td>${reportNumber(v.scalar)} · ${escapeHtml(fit)}</td>
                <td>${v.blocked ? escapeHtml(v.blocked) : reportNumber(v.capped)}</td></tr>`;
        }));
        $('scalarResults').innerHTML = `<table><thead><tr><th>Rule</th><th>Raw</th><th>Scalar / fit</th>
            <th>Capped or blocked</th></tr></thead><tbody>${rows.join('')}</tbody></table>`;
    } catch (e) {
        $('scalarStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

$('previewTarget')?.addEventListener('click', async () => {
    $('targetDetail').textContent = '';
    $('targetStatus').textContent = 'Calculating weights…';
    try {
        setLoading(true);
        let scenario;
        try { scenario = JSON.parse($('targetScenario').value); } catch { throw new Error('Invalid scenario JSON'); }
        const data = await api('/api/forecast/handcraft', {method:'POST', body:JSON.stringify(scenario)});
        const weights = data.weights.map(w => `${reportNumber(100*w)}%`).join(', ');
        const target = data.target;
        $('targetStatus').textContent = `Weights ${weights} · FDM ${reportNumber(data.fdm)}` +
            (data.combined == null ? '' : ` · Forecast ${reportNumber(data.combined)}`) +
            (target ? ` · Target ${target.target} shares · Delta ${target.delta} (${target.reason})` : '') +
            ` ${data.warnings.join(' ')}`;
        $('targetDetail').textContent = JSON.stringify(data, null, 2);
    } catch (e) {
        $('targetStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

function portfolioSymbols() {
    return $('portfolioSymbols').value.split(',').map(s => s.trim().toUpperCase()).filter(Boolean);
}

function instrumentRows() {
    return (state.portfolioRows || []).map((symbol,i) => ({
        symbol, group:$(`group${i}`).value.trim(), start:$(`start${i}`).value || null,
        end:$(`end${i}`).value || null, weight:$(`weight${i}`).value,
    }));
}

function editInstruments(previous = instrumentRows()) {
    state.portfolioRows = portfolioSymbols();
    const rows = state.portfolioRows.map((symbol,i) => {
        const item = previous.find(r => r.symbol === symbol) || {};
        const field = (key,type='text') => `<td><input type="${type}" id="${key}${i}" ` +
            `aria-label="${escapeHtml(symbol)} ${key}" value="${escapeHtml(item[key] ?? '')}"></td>`;
        return `<tr><th>${escapeHtml(symbol)}</th>${field('group')}${field('start','date')}` +
            `${field('end','date')}${field('weight','number')}</tr>`;
    });
    $('portfolioEditor').innerHTML = `<table><thead><tr><th>Symbol</th><th>Group</th><th>From</th>` +
        `<th>Until</th><th>Weight</th></tr></thead><tbody>${rows.join('')}</tbody></table>`;
}

$('portfolioSymbols').addEventListener('change', () => editInstruments());
editInstruments();

function portfolioInputs() {
    const symbols = portfolioSymbols();
    const strategy = $('portfolioSystem').value;
    if (strategy === 'studio' && !state.currentSpec?.forecast) {
        throw new Error('Select a forecast in Studio first.');
    }
    if (strategy === 'saved' && !state.loadedPortfolio) throw new Error('Load a saved forecast first.');
    const saved = strategy === 'saved' ? state.loadedPortfolio.request : null;
    return {
        ...(saved || {}),
        symbols, seed:Number($('portfolioSeed').value), method:$('portfolioMethod').value,
        source:saved?.source || 'yahoo', timeframe:'1d', lookback:Number($('portfolioBars').value),
        ...(saved ? {} : strategy === 'studio' ? {spec:applyRiskToSpec(state.currentSpec)} : {builtin_id:strategy}),
    };
}

function renderWeights(data) {
    const {fit} = data;
    const heads = fit.symbols.map(s => `<th>${escapeHtml(s)}</th>`).join('');
    const rows = fit.symbols.map((s,i) => {
        const cells = (fit.correlations?.[i] || fit.symbols.map(() => null)).map(v =>
            `<td class="${v > .95 ? 'loss' : v < .3 ? 'gain' : ''}">${reportNumber(v)}</td>`).join('');
        return `<tr><th>${escapeHtml(s)}</th><td>${reportNumber(fit.weights[s],100)}%</td>${cells}</tr>`;
    }).join('');
    $('portfolioMatrix').innerHTML = `<table class="heatmap"><thead><tr>
        <th>Symbol</th><th>Weight</th>${heads}</tr></thead><tbody>${rows}</tbody></table>`;
    $('portfolioStatus').textContent = `IDM ${reportNumber(fit.idm)} · ${fit.source} · ` +
        `${fit.observations} observations through ${fit.fit_end?.slice(0,10) ?? '—'}. ${fit.warnings.join(' ')}`;
    $('portfolioDetails').textContent = JSON.stringify(data, null, 2);
}

$('previewWeights').addEventListener('click', async () => {
    $('portfolioStatus').textContent = 'Fitting prior daily returns…';
    clearPortfolioReport();
    try {
        setLoading(true);
        if ($('portfolioMethod').value === 'explicit') {
            throw new Error('Explicit weights are supplied directly. Test current inputs to see the allocation.');
        }
        renderWeights(await api('/api/portfolios/preview-weights', {
            method:'POST', body:JSON.stringify(portfolioInputs()),
        }));
    } catch (e) {
        $('portfolioStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

function portfolioRequest() {
    const {seed, method, ...data} = portfolioInputs();
    const holidays = $('portfolioHolidays').value.split(',').map(s => s.trim()).filter(Boolean);
    if (data.symbols.join() !== state.portfolioRows.join()) editInstruments();
    const rows = instrumentRows();
    const instruments = rows.map(({symbol,group,start,end}) => ({symbol,group,start,end}));
    const weights = method === 'explicit' ? Object.fromEntries(rows.map(r => [r.symbol, Number(r.weight)])) : undefined;
    return {...data, initial_capital:Number($('portfolioCapital').value),
        portfolio:{...data.portfolio, seed, method, preset:$('portfolioPreset').value, holidays, instruments, weights}};
}

function clearPortfolioReport() {
    $('portfolioMatrix').innerHTML = '';
    $('portfolioDetails').textContent = '';
    $('portfolioAttribution').innerHTML = '';
    $('portfolioRisk').textContent = '';
    $('portfolioReport').disabled = true;
    state.portfolioSheet = null;
}

function renderPortfolio(data) {
    const {history, refits, checks} = data.portfolio;
    const last = history.at(-1), fit = refits.at(-1);
    renderWeights({fit});
    $('portfolioStatus').textContent = `Equity ₹${reportNumber(last.equity)} · cash ₹${reportNumber(last.cash)} · ` +
        `gross exposure ${reportNumber(last.gross_exposure,100)}%. ${data.warnings.join(' ')}`;
    $('portfolioRisk').textContent = `IDM ${reportNumber(fit.idm)} · annual risk requested ` +
        `${reportNumber(last.requested_risk,100)}% · effective target ${reportNumber(last.effective_target,100)}% · ` +
        `realized ${reportNumber(data.tearsheet?.risk.volatility,100)}%`;
    const rows = Object.entries(checks || {}).map(([s,c]) => {
        const a = last.attribution[s];
        return `<tr><th>${escapeHtml(s)}</th><td>${last.positions[s]}</td><td>${reportNumber(a.pnl)}</td>` +
            `<td>${reportNumber(a.cost)}</td><td>${reportNumber(a.turnover)}</td>` +
            `<td>${reportNumber(c.minimum_capital)}</td><td>${reportNumber(c.round_trips)} / ${reportNumber(c.max_round_trips)}</td>` +
            `<td class="${c.warnings.length ? 'loss' : ''}">${escapeHtml(c.warnings.join(' ') || '—')}</td></tr>`;
    });
    $('portfolioAttribution').innerHTML = `<table><thead><tr><th>Symbol</th><th>Shares</th><th>Net ₹</th>` +
        `<th>Cost ₹</th><th>Turnover ₹</th><th>Min ₹</th><th>Actual / max RT/year</th><th>Flags</th></tr></thead>` +
        `<tbody>${rows.join('')}</tbody></table>`;
    $('portfolioDetails').textContent = JSON.stringify(data.portfolio, null, 2);
    state.portfolioSheet = data.tearsheet;
    $('portfolioReport').disabled = !state.portfolioSheet;
}

function portfolioAction(id, action) {
    $(id).addEventListener('click', async () => {
        clearPortfolioReport();
        $('portfolioStatus').textContent = 'Working…';
        try {
            setLoading(true);
            await action();
        } catch (e) {
            $('portfolioStatus').textContent = e.message;
        } finally {
            setLoading(false);
        }
    });
}

const portfolioApi = '/api/portfolios';
function loadedPath() {
    if (!state.loadedPortfolio) throw new Error('Load a saved portfolio first.');
    return `${portfolioApi}/${state.loadedPortfolio.id}`;
}

function selectRows(id, rows) {
    $(id).innerHTML = `<option value="">Select…</option>` + rows.map(r =>
        `<option value="${r.id}">${escapeHtml(r.name || `${r.kind} #${r.id}`)}</option>`).join('');
}

function loadPortfolio({portfolio, runs = []}) {
    state.loadedPortfolio = portfolio;
    state.portfolioRuns = runs;
    selectRows('portfolioRuns',runs);
    $('portfolioLoaded').textContent = portfolio ? `Loaded: ${portfolio.name}` : 'New portfolio';
    if (!portfolio) return;
    const data = portfolio.request, options = data.portfolio;
    $('portfolioName').value = portfolio.name;
    $('portfolioSystem').value = 'saved';
    $('portfolioSymbols').value = data.spec.universe.symbols.join(', ');
    $('portfolioMethod').value = options.method;
    $('portfolioSeed').value = options.seed;
    $('portfolioBars').value = data.lookback;
    $('portfolioCapital').value = data.initial_capital;
    $('portfolioPreset').value = options.preset;
    $('portfolioHolidays').value = options.holidays.join(', ');
    editInstruments(options.instruments.map(r => ({...r, weight:options.weights?.[r.symbol]})));
    $('portfolioStatus').textContent = `Loaded ${portfolio.name}.`;
}

portfolioAction('refreshPortfolios', async () => {
    const [saved,watch] = await Promise.all([api(portfolioApi),api('/api/watchlists')]);
    selectRows('portfolioSaved',saved.portfolios);
    selectRows('portfolioWatch',watch.watchlists);
    $('portfolioStatus').textContent = `${saved.portfolios.length} portfolios · ${watch.watchlists.length} watchlists.`;
});
portfolioAction('loadPortfolio', async () => {
    if (!$('portfolioSaved').value) throw new Error('Select a portfolio to load.');
    loadPortfolio(await api(`${portfolioApi}/${$('portfolioSaved').value}`));
});
portfolioAction('convertPortfolio', async () => {
    const id = $('portfolioWatch').value;
    if (!id) throw new Error('Select a watchlist to convert.');
    const data = portfolioRequest();
    delete data.symbols;
    delete data.portfolio.instruments;
    loadPortfolio(await api(`/api/watchlists/${id}/to-portfolio`, {method:'POST',body:JSON.stringify(data)}));
});
for (const update of [false,true]) {
    portfolioAction(update ? 'updatePortfolio' : 'savePortfolio', async () => {
        const data = await api(update ? loadedPath() : portfolioApi, {method:update ? 'PUT' : 'POST',
            body:JSON.stringify({...portfolioRequest(),name:$('portfolioName').value})});
        loadPortfolio({...data,runs:update ? state.portfolioRuns : []});
    });
}
portfolioAction('deletePortfolio', async () => {
    const path = loadedPath();
    if (!window.confirm(`Delete ${state.loadedPortfolio.name}? Archived runs are retained.`)) {
        $('portfolioStatus').textContent = 'Deletion cancelled.';
        return;
    }
    await api(path,{method:'DELETE'});
    loadPortfolio({});
    $('portfolioStatus').textContent = 'Deleted. Refresh saved lists to reload.';
});
portfolioAction('runPortfolio', async () => renderPortfolio(await api('/api/backtest/dsl',
    {method:'POST',body:JSON.stringify(portfolioRequest())})));
function selectedRun() {
    const id = Number($('portfolioRuns').value);
    if (!id) throw new Error('Select an archived run first.');
    return id;
}
portfolioAction('viewPortfolioRun', async () => renderPortfolio(await api(`${portfolioApi}/runs/${selectedRun()}`)));
for (const [id,kind] of [['backtestSaved','backtest'],['checkSaved','checks'],['replayPortfolio','checks']]) {
    portfolioAction(id, async () => {
        const params = id === 'replayPortfolio' ? {run_id:selectedRun()} : {};
        const data = await api(`${loadedPath()}/${kind}`, {method:'POST',body:JSON.stringify(params)});
        state.portfolioRuns.unshift({kind,id:data.run_id});
        selectRows('portfolioRuns',state.portfolioRuns);
        $('portfolioRuns').value = data.run_id;
        renderPortfolio(data);
    });
}
function openPortfolioReport(sheet) {
    state.reportRequest = (state.reportRequest || 0) + 1;
    $('reportTitle').textContent = 'Portfolio tearsheet';
    $('reportStatus').textContent = 'Matched gross and net on the same fills.';
    $('reportControls').hidden = $('refreshReport').hidden = true;
    $('reportDrawer').showModal();
    renderReport(sheet);
}
$('portfolioReport').addEventListener('click', () => openPortfolioReport(state.portfolioSheet));

function renderReport(sheet) {
    const rows = [
        ['CAGR %', 'cagr', 100], ['Volatility %', 'volatility', 100],
        ['Sharpe', 'sharpe'], ['Sortino', 'sortino'], ['Skew', 'skew'],
        ['Excess kurtosis', 'excess_kurtosis'], ['95:5 tail ratio', 'tail_ratio'],
    ];
    $('reportRisk').innerHTML = `<table><thead><tr><th>Risk</th><th>Net</th><th>Matched gross</th></tr></thead>
        <tbody>${rows.map(([label, key, factor]) => `<tr><td>${label}</td>
        <td>${reportNumber(sheet.risk[key], factor)}</td>
        <td>${reportNumber(sheet.gross_risk?.[key], factor)}</td></tr>`).join('')}</tbody></table>`;
    const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const cell = v => `<td class="${v > 0 ? 'gain' : v < 0 ? 'loss' : ''}">${reportNumber(v, 100)}</td>`;
    $('reportCalendar').innerHTML = `<table class="heatmap"><thead><tr><th>Year</th>
        ${months.map(m => `<th>${m}</th>`).join('')}<th>Total</th></tr></thead>
        <tbody>${Object.entries(sheet.yearly).map(([year, total]) =>
        `<tr><th>${escapeHtml(year)}</th>${months.map((_, i) =>
            cell(sheet.monthly[`${year}-${String(i + 1).padStart(2, '0')}`])).join('')}${cell(total)}</tr>`
        ).join('')}</tbody></table>`;
    const b = sheet.benchmark;
    $('reportDetails').textContent = [
        `Worst drawdown ${reportNumber(sheet.risk.max_drawdown_pct)}%`,
        `Longest underwater ${sheet.risk.longest_underwater} sessions`,
        `Positive months ${reportNumber(sheet.monthly_hit_rate, 100)}%`,
        `Positive years ${reportNumber(sheet.yearly_hit_rate, 100)}%`,
        ...Object.entries(sheet.symbols).map(([symbol, s]) =>
            `${symbol}: ${reportNumber(s.turnover)} round trips/year, SR drag ${reportNumber(s.annual_sr_drag)}`),
        b && `NIFTY 50: β ${reportNumber(b.beta)}, annual α ${reportNumber(b.alpha, 100)}%, ` +
            `correlation ${reportNumber(b.correlation)}, tracking error ${reportNumber(b.tracking_error, 100)}%, ` +
            `information ratio ${reportNumber(b.information_ratio)}`,
    ].filter(Boolean).join(' · ');
    $('reportWarnings').innerHTML = sheet.warnings.map(w => `<li>${escapeHtml(w)}</li>`).join('');
    $('reportBody').hidden = false;
    const labels = sheet.daily.map(p => p.date);
    state.ddChart = lineChart($('reportDrawdown'), labels, sheet.daily.map(p => p.drawdown_pct), state.ddChart);
    state.srChart = lineChart($('reportSharpe'), labels, sheet.daily.map(p => p.rolling_sharpe), state.srChart);
}

async function refreshReport() {
    $('reportBody').hidden = true;
    $('reportStatus').textContent = 'Calculating…';
    const requestId = state.reportRequest = (state.reportRequest || 0) + 1;
    const settings = { financing: $('reportPolicy').value };
    if ($('reportRate').value !== '') settings.annual_rate = Number($('reportRate').value) / 100;
    if ($('reportBenchmark').checked) settings.benchmark = 'NIFTY 50';
    try {
        const data = await api('/api/analytics/tearsheet', {
            method: 'POST', body: JSON.stringify({ ...state.reportSource, ...settings }),
        });
        if (requestId !== state.reportRequest) return;
        renderReport(data.tearsheet);
        $('reportStatus').textContent = `${data.tearsheet.daily.length} sessions · ` +
            `Annualized cash deduction ${reportNumber(data.tearsheet.rate.daily_deduction * 252, 100)}%`;
    } catch (e) {
        if (requestId === state.reportRequest) $('reportStatus').textContent = e.message;
    }
}

function openReport(paper) {
    $('reportControls').hidden = $('refreshReport').hidden = false;
    try {
        state.reportSource = paper ? {paper_session_id: state.paperSessionId}
            : {spec: applyRiskToSpec(state.currentSpec), ...forecastData(state.currentSpec)};
    } catch (e) { alert(e.message); return; }
    $('reportTitle').textContent = paper ? 'Paper tearsheet' : 'Strategy tearsheet';
    $('reportDrawer').showModal();
    return refreshReport();
}

$('refreshReport').addEventListener('click', refreshReport);
$('studioReport').addEventListener('click', () => state.studioSheet ? openPortfolioReport(state.studioSheet) : openReport(false));
$('paperReport').addEventListener('click', () => openReport(true));

/* Navigation */
function revealActiveTab() {
    const nav = $('navTabs');
    const tab = nav.querySelector('.active');
    if (!tab) return;
    const bounds = nav.getBoundingClientRect();
    const active = tab.getBoundingClientRect();
    if (active.right > bounds.right) nav.scrollLeft += active.right - bounds.right;
    else if (active.left < bounds.left) nav.scrollLeft -= bounds.left - active.left;
}
window.addEventListener?.('resize', revealActiveTab);

document.querySelectorAll('.nav-tab').forEach(btn => {
    btn.addEventListener('click', () => {
        document.querySelectorAll('.nav-tab').forEach(b => b.classList.remove('active'));
        document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
        btn.classList.add('active');
        revealActiveTab();
        $(`view-${btn.dataset.view}`).classList.add('active');
        if (btn.dataset.view === 'library') loadLibrary();
        if (btn.dataset.view === 'research' && !state.currentSpec) {
            // keep research usable after compiling in studio
        }
    });
});

/* Auth */
function refreshAuthUI() {
    $('authStatus').textContent = state.user ? state.user.display_name || state.user.email : 'Guest';
    $('authToggleBtn').textContent = state.user ? 'Sign out' : 'Sign in';
}

async function loadMe() {
    if (!state.token) return;
    try {
        const data = await api('/api/auth/me');
        state.user = data.user;
    } catch {
        state.token = null;
        localStorage.removeItem('at_token');
        state.user = null;
    }
    refreshAuthUI();
}

$('authToggleBtn').addEventListener('click', () => {
    if (state.user) {
        state.token = null;
        state.user = null;
        localStorage.removeItem('at_token');
        loadPortfolio({});
        clearRiskScenario();
        resetAdvice();
        resetLimits();
        clearOps();
        clearDaily();
        clearJournal();
        accessRequest++;
        parityRequest++;
        $('opsSession').value = $('opsOrder').value = '';
        $('opsAccess').textContent = $('paperParityStatus').textContent = '';
        $('paperParity').disabled = true;
        $('paperRisk').textContent = '';
        $('cppiResults').innerHTML = '';
        $('cppiStatus').textContent = '';
        for (const el of document.querySelectorAll('#view-risk textarea, #view-risk input')) el.value = el.defaultValue;
        clearPortfolioReport();
        selectRows('portfolioSaved', []);
        selectRows('portfolioWatch', []);
        $('portfolioStatus').textContent = '';
        for (const input of document.querySelectorAll('#view-portfolio input')) input.value = input.defaultValue;
        $('portfolioSystem').value = 'builtin_ewmac_trend';
        editInstruments([]);
        refreshAuthUI();
        return;
    }
    state.authMode = 'login';
    $('authTitle').textContent = 'Sign in';
    $('authNameWrap').classList.add('hidden');
    $('authError').textContent = '';
    $('authModal').classList.remove('hidden');
});
$('authCloseBtn').addEventListener('click', () => $('authModal').classList.add('hidden'));
$('authModeBtn').addEventListener('click', () => {
    state.authMode = state.authMode === 'login' ? 'register' : 'login';
    $('authTitle').textContent = state.authMode === 'login' ? 'Sign in' : 'Create account';
    $('authNameWrap').classList.toggle('hidden', state.authMode === 'login');
    $('authModeBtn').textContent = state.authMode === 'login' ? 'Need an account?' : 'Have an account?';
});
$('authSubmitBtn').addEventListener('click', async () => {
    try {
        setLoading(true);
        const body = {
            email: $('authEmail').value,
            password: $('authPassword').value,
            display_name: $('authName').value,
        };
        const path = state.authMode === 'login' ? '/api/auth/login' : '/api/auth/register';
        const data = await api(path, { method: 'POST', body: JSON.stringify(body) });
        state.token = data.token;
        state.user = data.user;
        localStorage.setItem('at_token', state.token);
        $('authModal').classList.add('hidden');
        refreshAuthUI();
    } catch (e) {
        $('authError').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

/* Studio */
$('fillTiming').addEventListener('change', () => {
    const spec = state.currentSpec;
    const fill = $('fillTiming').value;
    if (!spec || !['next_open', 'next_close'].includes(fill)) return;
    spec.execution = { ...spec.execution, fill };
    $('specPreview').textContent = JSON.stringify(spec, null, 2);
    $('fillWarning').hidden = true;
    $('costPreset').disabled = false;
    $('fillSummary').textContent = '';
});

$('costPreset').addEventListener('change', () => {
    const spec = state.currentSpec;
    if (!spec || $('costPreset').disabled) return;
    const preset = $('costPreset').value;
    spec.execution ??= {};
    if (preset) spec.execution.cost_preset = preset;
    else delete spec.execution.cost_preset;
    $('costPreview').hidden = !preset;
    $('costResult').textContent = '';
    $('specPreview').textContent = JSON.stringify(spec, null, 2);
    $('fillSummary').textContent = '';
});

$('previewFees').addEventListener('click', async () => {
    const product = $('costPreset').value;
    const spec = state.currentSpec;
    const result = $('costResult');
    result.textContent = 'Estimating…';
    try {
        const data = await api('/api/research/cost-estimate', {
            method: 'POST',
            body: JSON.stringify({
                product, buy: Number($('costBuy').value), sell: Number($('costSell').value),
                qty: Number($('costQty').value),
                half_spread: spec.sizing?.half_spread ?? spec.constraints?.half_spread ?? 0,
            }),
        });
        if (spec !== state.currentSpec || product !== $('costPreset').value) return;
        const detail = data.costs.detail;
        result.textContent = `₹${detail.cash.toFixed(2)} total (${detail.bps.toFixed(2)} bps) · ` +
            Object.entries(detail.breakdown).map(([key, amount]) =>
                `${key.replace('_', ' ')} ₹${amount.toFixed(2)}`).join(' · ');
    } catch (error) {
        if (spec === state.currentSpec && product === $('costPreset').value) result.textContent = error.message;
    }
});

function intradayFill(fill) {
    const cost = Object.values(fill.costs).reduce((a,b) => a+b,0);
    return `${fill.symbol} ${fill.action}: observed ${fill.decision_date.slice(0,16).replace('T',' ')} IST → ` +
        `filled ${fill.date.slice(0,16).replace('T',' ')} IST · costs ₹${reportNumber(cost)}`;
}

function showFillSummary(data) {
    if (data.portfolio) {
        const last = data.portfolio.history.at(-1);
        const detail = Object.values(last.detail)[0] || {};
        const gap = data.spec.execution.execution_session === 'intraday_open_close';
        state.studioSheet = data.tearsheet;
        if (data.seasonal) {
            const rows = data.seasonal.decisions.map(d => `<tr><td>${escapeHtml(d.next_session)}</td>` +
                `<td>${escapeHtml(d.start)} – ${escapeHtml(d.end)}</td><td>${escapeHtml(d.ranks.join(', '))}</td>` +
                `<td>${escapeHtml(d.outcome)}</td></tr>`).join('');
            $('seasonalResults').innerHTML = `<table><thead><tr><th>Planned open</th><th>Return dates</th>` +
                `<th>Buy to short</th><th>Decision</th></tr></thead><tbody>${rows}</tbody></table>`;
        }
        $('studioReport').disabled = !data.tearsheet;
        $('fillSummary').textContent = [
            `${data.spec.execution.fill.replace('_', ' ')} · ${data.fills.length} fills`,
            `Gross exposure ${reportNumber(last.gross_exposure,100)}%`,
            detail.residual != null && `Target net ₹${reportNumber(detail.residual)}`,
            detail.units != null && `Spread ${reportNumber(detail.units)} units · z ${reportNumber(detail.z)} · daily ₹/unit σ ${reportNumber(detail.unit_vol)}`,
            detail.units != null && Object.entries(last.detail).map(([s,d]) => `${s}: ${d.position} → ${d.target}`).join(', '),
            detail.reason, detail.fill_status,
            data.seasonal && `Net ${reportNumber(data.seasonal.net_return,100)}% · costs ₹${reportNumber(data.seasonal.cost_inr)} · ${data.seasonal.sparse} sparse periods`,
            ...(gap ? data.fills.slice(-2).map(intradayFill) : []),
            `${Object.keys(last.pending_intent).length} pending legs`, ...(data.warnings || [])
        ].filter(Boolean).join(' · ');
        return;
    }
    $('fillSummary').textContent = [
        `${data.fill.replace('_', ' ')} · ${data.fills.length} fills`,
        data.position ? `Open: ${data.position.side} ${Number(data.position.shares).toFixed(2)} shares` : 'Flat',
        data.pending_intent && `Pending: ${data.pending_intent.action} (no later bar)`,
        ...(data.warnings || []),
    ].filter(Boolean).join(' · ');
}

$('compileBtn').addEventListener('click', async () => {
    try {
        setLoading(true);
        state.nlText = $('nlInput').value;
        const data = await api('/api/strategies/compile-nl', {
            method: 'POST',
            body: JSON.stringify({
                text: state.nlText,
                // LLM spend requires sign-in; guests always get the rule-based compiler.
                use_llm: !!state.token,
            }),
        });
        setSpec(data.spec, data);
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

$('studioBacktestBtn').addEventListener('click', async () => {
    if (!state.currentSpec) return;
    try {
        setLoading(true);
        const data = await api('/api/backtest/dsl', {
            method: 'POST',
            body: JSON.stringify({
                spec: applyRiskToSpec(state.currentSpec),
                ...forecastData(state.currentSpec),
                initial_capital: 100000,
            }),
        });
        showMetrics($('studioMetrics'), data.summary, data.metrics);
        showFillSummary(data);
        showForecast(data.forecast_history);
        renderTrades($('studioTrades'), data.trades);
        const labels = (data.equity_curve || []).map(p => p.date);
        const values = (data.equity_curve || []).map(p => p.equity);
        revealContourChart('studioContourEmpty', $('studioEquityChart'));
        state.studioChart = lineChart($('studioEquityChart'), labels, values, state.studioChart);
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

$('studioSaveBtn').addEventListener('click', async () => {
    if (!state.token) {
        $('authToggleBtn').click();
        return;
    }
    try {
        setLoading(true);
        await api('/api/strategies', {
            method: 'POST',
            body: JSON.stringify({
                spec: state.currentSpec,
                natural_language: state.nlText || $('nlInput').value,
                source: 'nl',
                is_public: $('sharePublic').checked,
            }),
        });
        alert('Strategy saved');
        loadLibrary();
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

$('studioPaperBtn').addEventListener('click', () => {
    document.querySelector('[data-view="paper"]').click();
    $('paperStartBtn').click();
});

/* Library */
async function loadLibrary() {
    try {
        const q = $('libraryQuery')?.value || '';
        const tag = $('libraryTag')?.value || '';
        const qs = new URLSearchParams({ ...(q ? { q } : {}), ...(tag ? { tag } : {}) }).toString();
        const data = await api(`/api/library${qs ? `?${qs}` : ''}`);
        const items = [...(data.builtin || []), ...(data.mine || []), ...(data.community || [])];
        $('libraryGrid').innerHTML = items.map(item => `
            <article class="strategy-card">
                <h3>${escapeHtml(item.name)}</h3>
                <div class="tags">${(item.tags || []).map(t => `<span class="tag">${escapeHtml(t)}</span>`).join('')}
                    <span class="tag">♥ ${escapeHtml(String(item.likes || 0))}</span>
                </div>
                <p class="muted">${escapeHtml(item.description || '')}</p>
                <div class="row-actions">
                    <button class="btn-secondary" data-use="${escapeHtml(encodeURIComponent(JSON.stringify(item)))}">Use</button>
                    <button class="btn-primary" data-bt="${escapeHtml(encodeURIComponent(JSON.stringify(item)))}">Backtest</button>
                    <button class="btn-ghost" data-fork="${escapeHtml(item.id)}">Fork</button>
                    <button class="btn-ghost" data-like="${escapeHtml(item.id)}">Like</button>
                </div>
            </article>
        `).join('');

        $('libraryGrid').querySelectorAll('[data-use]').forEach(btn => {
            btn.addEventListener('click', () => {
                const item = JSON.parse(decodeURIComponent(btn.dataset.use));
                setSpec(item.spec, { explanation: item.description });
                document.querySelector('[data-view="studio"]').click();
            });
        });
        $('libraryGrid').querySelectorAll('[data-bt]').forEach(btn => {
            btn.addEventListener('click', async () => {
                const item = JSON.parse(decodeURIComponent(btn.dataset.bt));
                setSpec(item.spec, { explanation: item.description });
                document.querySelector('[data-view="studio"]').click();
                $('studioBacktestBtn').click();
            });
        });
        $('libraryGrid').querySelectorAll('[data-fork]').forEach(btn => {
            btn.addEventListener('click', async () => {
                if (!state.token) return $('authToggleBtn').click();
                try {
                    setLoading(true);
                    await api(`/api/library/${btn.dataset.fork}/fork`, { method: 'POST', body: '{}' });
                    alert('Forked into your library');
                    loadLibrary();
                } catch (e) { alert(e.message); }
                finally { setLoading(false); }
            });
        });
        $('libraryGrid').querySelectorAll('[data-like]').forEach(btn => {
            btn.addEventListener('click', async () => {
                if (!state.token) return $('authToggleBtn').click();
                try {
                    await api(`/api/library/${btn.dataset.like}/like`, { method: 'POST', body: '{}' });
                    loadLibrary();
                } catch (e) { alert(e.message); }
            });
        });
    } catch (e) {
        $('libraryGrid').innerHTML = `<p class="muted">${escapeHtml(e.message)}</p>`;
    }
}

$('libraryRefreshBtn')?.addEventListener('click', loadLibrary);

/* Classic backtest (preserved) */
const backtestForm = $('backtestForm');
const csvUpload = $('csvUpload');
const uploadBtn = $('uploadBtn');
const rsiPeriodSlider = $('rsiPeriod');

if (rsiPeriodSlider) {
    rsiPeriodSlider.addEventListener('input', e => { $('rsiPeriodValue').textContent = e.target.value; });
}
if (csvUpload) {
    csvUpload.addEventListener('change', () => {
        $('fileName').textContent = csvUpload.files[0]?.name || 'Upload CSV (optional)';
        uploadBtn.disabled = !csvUpload.files.length;
    });
}
if (uploadBtn) {
    uploadBtn.addEventListener('click', async () => {
        if (!csvUpload.files.length) return;
        const fd = new FormData();
        fd.append('file', csvUpload.files[0]);
        if ($('csvTimeframe').value) fd.append('timeframe', $('csvTimeframe').value);
        setLoading(true);
        try {
            const headers = {};
            if (state.token) headers.Authorization = `Bearer ${state.token}`;
            const res = await fetch(`${API_BASE}/api/upload`, {
                method: 'POST',
                body: fd,
                headers,
                credentials: 'same-origin',
            });
            const data = await res.json();
            if (!data.success) throw new Error(data.error || 'Upload failed');
            $('uploadStatus').textContent = `Using: ${data.data_info.filename} (${data.data_info.rows} rows)`;
        } catch (e) {
            alert(e.message);
        } finally {
            setLoading(false);
        }
    });
}
if (backtestForm) {
    backtestForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const fd = new FormData(backtestForm);
        const params = Object.fromEntries(fd.entries());
        params.commission = parseFloat(params.commission) / 100;
        params.initial_capital = parseFloat(params.initial_capital);
        params.fast_period = parseInt(params.fast_period, 10);
        params.slow_period = parseInt(params.slow_period, 10);
        params.rsi_period = parseInt(params.rsi_period, 10);
        setLoading(true);
        try {
            const data = await api('/api/run-backtest', { method: 'POST', body: JSON.stringify(params) });
            showMetrics($('classicMetrics'), data.summary, data.metrics);
            const tbody = $('tradesTableBody');
            tbody.innerHTML = (data.trades || []).slice(0, 50).map(t => `
                <tr>
                    <td>${escapeHtml(t.entry_date)}</td><td>${escapeHtml(t.exit_date)}</td><td>${escapeHtml(t.side)}</td>
                    <td class="${t.pnl_percent >= 0 ? 'pos' : 'neg'}">${Number(t.pnl_percent).toFixed(2)}%</td>
                </tr>`).join('');
            const labels = (data.equity_curve || []).map(p => p.date);
            const values = (data.equity_curve || []).map(p => p.equity);
            state.equityChart = lineChart($('equityChart'), labels, values, state.equityChart);
            const ddLabels = (data.drawdown || []).map(p => p.date);
            const ddValues = (data.drawdown || []).map(p => p.drawdown_pct);
            state.drawdownChart = lineChart($('drawdownChart'), ddLabels, ddValues, state.drawdownChart, '#ff7586');
        } catch (err) {
            alert(err.message);
        } finally {
            setLoading(false);
        }
    });
}

/* Paper / live broker */
function syncPaperExecModeUI() {
    const live = ($('paperExecMode')?.value || 'paper') === 'live';
    $('paperConfirmLiveWrap')?.classList.toggle('hidden', !live);
    $('paperLiveWarning')?.classList.toggle('hidden', !live);
    if (!live && $('paperConfirmLive')) $('paperConfirmLive').checked = false;
    const source = $('paperDataSource');
    if (live && source) {
        source.dataset.paperSource ??= source.value;
        source.value = 'live';
        [...source.options].forEach((opt) => {
            opt.disabled = opt.value === 'csv';
        });
    } else if (source) {
        [...source.options].forEach((opt) => { opt.disabled = false; });
        if (source.dataset.paperSource) source.value = source.dataset.paperSource;
        delete source.dataset.paperSource;
    }
}

function renderBrokerStatus(payload) {
    const dot = $('brokerStatusDot');
    const text = $('brokerStatusText');
    if (!dot || !text) return;
    const liveOn = !!payload.live_enabled;
    const ready = (payload.brokers || []).filter(b => b.ready);
    const selected = payload.selected_broker;
    let stateName = 'paper';
    let label = 'Execution: Paper (default). Live routing disabled on server.';
    if (liveOn && !payload.durable_storage) {
        stateName = 'warn';
        label = 'Live routing blocked: durable PostgreSQL storage required.';
    } else if (liveOn && ready.length) {
        stateName = 'live-ready';
        label = `Broker configured: ${selected || ready.map(b => b.id).join('/')}. Live orders require authorization and confirmation.`;
    } else if (liveOn) {
        stateName = 'warn';
        label = 'BROKER_LIVE_ENABLED is on, but no broker credentials are configured.';
    } else if (ready.length) {
        stateName = 'creds';
        label = `Credentials present (${ready.map(b => b.id).join(', ')}); set BROKER_LIVE_ENABLED=1 to allow live.`;
    }
    dot.dataset.state = stateName;
    text.textContent = label;
}

async function refreshBrokerStatus() {
    try {
        const data = await api('/api/broker/status');
        renderBrokerStatus(data);
        return data;
    } catch (e) {
        const dot = $('brokerStatusDot');
        const text = $('brokerStatusText');
        if (dot) dot.dataset.state = 'error';
        if (text) text.textContent = `Broker status unavailable: ${e.message}`;
        return null;
    }
}

$('paperExecMode')?.addEventListener('change', syncPaperExecModeUI);
syncPaperExecModeUI();
refreshBrokerStatus();

document.querySelector('[data-view="paper"]')?.addEventListener('click', () => {
    refreshBrokerStatus();
});

function renderPaper(session) {
    parityRequest++;
    $('paperParityStatus').textContent = '';
    $('paperParity').disabled = !session.bar_index;
    if (String(session.id) !== $('opsSession').value) {
        clearOps();
        $('opsSession').value = session.id;
        $('opsOrder').value = '';
    }
    $('paperRisk').textContent = (session.market_data?.risk_events || []).map(riskMessage).join(' · ');
    $('paperReport').disabled = session.execution_mode !== 'paper' || !session.equity_curve?.length;
    const stoppedPending = session.status === 'stopped' && !!session.pending_order;
    showMetrics($('paperMetrics'), {
        total_return_pct: session.return_pct,
        final_value: session.equity,
    }, { trades: { total_trades: (session.fills || []).length, win_rate: 0 } });
    $('paperLog').textContent = JSON.stringify({
        id: session.id,
        status: session.status,
        execution_mode: session.execution_mode,
        broker: session.broker,
        bar_index: session.bar_index,
        total_bars: session.total_bars ?? session.market_data?.bars ?? session.market_data?.bars_at_start,
        position: session.position,
        market_data: session.market_data,
        waiting_for_bar: session.waiting_for_bar,
        alerts: session.market_data?.alerts,
        pending_intent: session.pending_intent,
        pending_order: session.pending_order,
        reconciliation_error: session.reconciliation_error,
        warning: stoppedPending
            ? 'Trading stopped. The broker order may still fill. Reconcile order to update the ledger.'
            : undefined,
        broker_errors: session.broker_errors,
        broker_rejection: (session.broker_errors && session.broker_errors.length)
            ? 'Broker rejected or failed a live order. Session is ' + session.status + '.'
            : null,
    }, null, 2);
    $('paperFills').innerHTML = (session.fills || []).slice().reverse().slice(0, 40).map(f => `
        <tr>
            <td>${escapeHtml(f.date || '')}</td>
            <td>${escapeHtml(f.product === 'MIS' && f.exit_at ? intradayFill(f) : f.action || '')}${f.broker?.order_id ? ` · ${escapeHtml(f.broker.order_id)}` : ''}</td>
            <td>${(f.price ?? f.close) != null ? Number(f.price ?? f.close).toFixed(2) : ''}</td>
            <td>${f.equity != null ? Number(f.equity).toFixed(2) : ''}</td>
        </tr>
    `).join('') || '<tr><td colspan="4">No fills yet</td></tr>';
    requestAnimationFrame(() => {
        $('paperFills').querySelectorAll('tr').forEach((row, i) => {
            row.style.animationDelay = `${i * 30}ms`;
            row.classList.add('cascade');
        });
    });
    const curve = session.equity_curve || [];
    $('paperEquityChart').classList.remove('hidden');
    state.paperChart = lineChart(
        $('paperEquityChart'),
        curve.map(p => p.date),
        curve.map(p => p.equity),
        state.paperChart,
        '#34d3a1'
    );
    const active = session.status === 'active';
    const live = session.execution_mode === 'live';
    $('paperStepBtn').disabled = !active || (live && !session.pending_order);
    $('paperStepBtn').textContent = live ? 'Reconcile order' : 'Step 1 bar';
    $('paperStep10Btn').disabled = !active || live;
    $('paperRunBtn').disabled = !active || live;
    $('paperStopBtn').textContent = stoppedPending ? 'Reconcile order' : 'Stop';
    $('paperStopBtn').disabled = !active && !stoppedPending;
}

$('paperStartBtn').addEventListener('click', async () => {
    if (!state.token) {
        $('authToggleBtn').click();
        return;
    }
    if (!state.currentSpec) {
        alert('Compile or select a strategy Spec first');
        return;
    }
    const executionMode = $('paperExecMode')?.value || 'paper';
    const confirmLive = !!$('paperConfirmLive')?.checked;
    if (executionMode === 'live' && !confirmLive) {
        alert('Check “I understand real orders will be placed” to start a live session.');
        return;
    }
    try {
        setLoading(true);
        if (state.paperTimer) {
            clearInterval(state.paperTimer);
            state.paperTimer = null;
        }
        const daily = executionMode === 'live' ? {} : forecastData(state.currentSpec);
        const data = await api('/api/paper/start', {
            method: 'POST',
            body: JSON.stringify({
                spec: applyRiskToSpec(state.currentSpec),
                initial_capital: 100000,
                execution_mode: executionMode,
                confirm_live: confirmLive === true,
                broker: $('paperBroker')?.value || 'auto',
                data_source: executionMode === 'live' ? 'live' : ($('paperDataSource')?.value || 'csv'),
                symbol: ($('paperSymbol')?.value || 'RELIANCE').trim(),
                provider: $('paperProvider')?.value || 'auto',
                timeframe: executionMode === 'live' || $('paperDataSource')?.value === 'live'
                    ? state.currentSpec.universe?.timeframe || '1d' : undefined,
                lookback: executionMode === 'live' || $('paperDataSource')?.value === 'live' ? 180 : undefined,
                ...(daily.source ? {...daily, data_source:daily.source, provider:daily.source} : {}),
                ...(executionMode === 'paper' && ($('paperDataSource').value === 'live' || daily.source === 'yahoo')
                    ? {adjusted:false} : {}),
            }),
        });
        state.paperSessionId = data.session.id;
        $('reviewForm').reset();
        $('reviewSession').value = $('opsSession').value = state.paperSessionId;
        $('readinessResult').replaceChildren();
        $('startWarnings').textContent = data.warnings?.length ? 'Readiness gaps · ' + data.warnings.join(', ') : '';
        clearDaily();
        renderPaper(data.session);
        refreshBrokerStatus();
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

async function paperStep(bars) {
    if (!state.paperSessionId) return;
    const data = await api(`/api/paper/${state.paperSessionId}/step`, {
        method: 'POST',
        body: JSON.stringify({ bars }),
    });
    renderPaper(data.session);
    if (data.session.status !== 'active' && state.paperTimer) {
        clearInterval(state.paperTimer);
        state.paperTimer = null;
    }
    const rejection = (data.session.broker_errors || [])[0];
    if (rejection) {
        const detail = rejection.error || rejection.message || rejection.status || 'broker rejection';
        alert('Live order failed: ' + detail + '. Session status: ' + data.session.status + '.');
    }
}

$('paperStepBtn').addEventListener('click', async () => {
    try { await paperStep(1); } catch (e) { alert(e.message); }
});
$('paperStep10Btn').addEventListener('click', async () => {
    try { setLoading(true); await paperStep(10); } catch (e) { alert(e.message); } finally { setLoading(false); }
});
$('paperRunBtn').addEventListener('click', () => {
    if (state.paperTimer) return;
    state.paperTimer = setInterval(async () => {
        try { await paperStep(5); } catch (e) {
            clearInterval(state.paperTimer);
            state.paperTimer = null;
            alert(e.message);
        }
    }, 700);
});
$('paperStopBtn').addEventListener('click', async () => {
    if (state.paperTimer) {
        clearInterval(state.paperTimer);
        state.paperTimer = null;
    }
    if (!state.paperSessionId) return;
    try {
        const data = await api(`/api/paper/${state.paperSessionId}/stop`, { method: 'POST', body: JSON.stringify({reason: $('stopReason').value}) });
        renderPaper(data.session);
    } catch (e) {
        alert(e.message);
    }
});

function renderResearchTable(rows, notice = '') {
    $('watchNotice').textContent = notice;
    $('watchNotice').hidden = !notice;
    $('researchTable').innerHTML = (rows || []).map(r => {
        const name = escapeHtml(r.name || JSON.stringify(r.params || {}));
        const m = r.metrics || {};
        if (r.error) {
            return `<tr><td colspan="5">${name}: ${escapeHtml(r.error)}</td></tr>`;
        }
        return `<tr>
            <td>${name}</td>
            <td>${m.sharpe_ratio == null ? '—' : Number(m.sharpe_ratio).toFixed(2)}</td>
            <td>${Number(m.total_return_pct || 0).toFixed(2)}</td>
            <td>${Number(m.max_drawdown_pct || 0).toFixed(2)}</td>
            <td>${escapeHtml(m.total_trades ?? '—')}</td>
        </tr>`;
    }).join('') || '<tr><td colspan="5">No results</td></tr>';
}

$('optimizeBtn')?.addEventListener('click', async () => {
    if (!state.currentSpec) {
        alert('Compile a Spec in Strategy Studio first');
        return;
    }
    try {
        setLoading(true);
        let grid = {};
        try { grid = JSON.parse($('optGrid').value || '{}'); } catch { throw new Error('Invalid param grid JSON'); }
        const data = await api('/api/research/optimize', {
            method: 'POST',
            body: JSON.stringify({
                ...forecastData(state.currentSpec),
                spec: applyRiskToSpec(state.currentSpec),
                param_grid: grid,
                objective: 'sharpe_ratio',
            }),
        });
        $('researchOut').textContent = JSON.stringify({
            best: data.best,
            candidates_tested: data.candidates_tested,
        }, null, 2);
        renderResearchTable((data.results || []).map(r => ({
            name: JSON.stringify(r.params),
            metrics: r.metrics,
            error: r.error,
            objective_value: r.objective_value,
        })));
        if (data.best_spec) setSpec(data.best_spec, { explanation: 'Best Spec from grid search' });
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

$('walkForwardBtn')?.addEventListener('click', async () => {
    if (!state.currentSpec) {
        alert('Compile a Spec in Strategy Studio first');
        return;
    }
    $('wfResults').hidden = true;
    $('holdoutResult').textContent = '';
    $('wfStatus').textContent = 'Evaluating development windows…';
    $('researchTable').innerHTML = '';
    $('researchOut').textContent = '';
    try {
        setLoading(true);
        let grid;
        try { grid = JSON.parse($('optGrid').value || '{}'); } catch { throw new Error('Invalid param grid JSON'); }
        const data = await api('/api/research/walk-forward-v2', {
            method: 'POST',
            body: JSON.stringify({
                ...forecastData(state.currentSpec),
                spec: applyRiskToSpec(state.currentSpec),
                param_grid: grid,
                train_bars: Number($('wfTrain').value),
                folds: Number($('wfFolds').value),
                mode: $('wfMode').value,
                objective: $('wfObjective').value,
            }),
        });
        const { holdout, stitched_equity: curve } = data;
        state.holdoutId = holdout?.id;
        $('wfStatus').textContent = holdout
            ? `Holdout ${holdout.state}: ${holdout.first_date.slice(0,10)} – ${holdout.last_date.slice(0,10)} · ${data.trial_count} family trials. ${(data.warnings || []).join(' ')}`
            : 'Anonymous exploration · no locked holdout or private trial history.';
        $('wfResults').hidden = false;
        $('claimHoldout').hidden = holdout?.state !== 'locked';
        $('claimHoldout').disabled = false;
        state.wfChart = lineChart($('wfCurve'), curve.map(p => p.date), curve.map(p => p.equity), state.wfChart);
        $('researchOut').textContent = JSON.stringify({ ...data.summary, holdout }, null, 2);
        renderResearchTable(data.windows.map(w => ({
            name: `Test ${w.window} · ${JSON.stringify(w.optimization.best.params)}`,
            metrics: w.out_of_sample,
        })));
    } catch (e) {
        $('wfStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

$('claimHoldout')?.addEventListener('click', async () => {
    if (!window.confirm('Reveal the reserved results for the frozen strategy? This uses its one blind test.')) return;
    $('claimHoldout').disabled = true;
    try {
        const data = await api('/api/research/holdout-test', {
            method: 'POST', body: JSON.stringify({ holdout_id: state.holdoutId }),
        });
        $('wfStatus').textContent = $('wfStatus').textContent.replace('Holdout locked:', 'Holdout used:');
        $('holdoutResult').textContent = `Frozen test · ${data.bars} bars · ${data.metrics.total_return_pct.toFixed(2)}% net return`;
        $('researchOut').textContent = JSON.stringify(data, null, 2);
    } catch (e) {
        $('holdoutResult').textContent = e.message;
        $('claimHoldout').disabled = false;
    }
});

$('trialHistoryBtn')?.addEventListener('click', async () => {
    const out = $('trialHistory');
    out.hidden = false;
    try {
        const { trials } = await api('/api/research/trials');
        out.textContent = trials.map(t =>
            `#${t.id} ${t.family.slice(0,8)} · ${t.kind} ${JSON.stringify(t.params)} · ${t.objective}: ${t.error ?? t.value ?? 'undefined'}`
        ).join('\n') || 'No trials yet.';
    } catch (e) {
        out.textContent = e.message;
    }
});

function renderSignificance(data) {
    const { n, annual_sr, z, p, years } = data.gaussian;
    const prob = v => Number.isFinite(v) ? v.toPrecision(3) : '—';
    const rows = [
        ['Daily observations', n], ['Annual Sharpe', reportNumber(annual_sr)],
        ['Gaussian z · one-sided p', `${reportNumber(z)} · ${prob(p)}`],
        ['Rough years at this Sharpe', reportNumber(years)],
    ];
    for (const [name, test] of Object.entries(data.simulations)) {
        const label = `${name} · ${test.valid} valid, ${test.failed} failed`;
        if (name === 'bootstrap') {
            rows.push([`${label} · 95% SR interval`, test.ci95?.map(v => reportNumber(v)).join(' to ') ?? '—'],
                ['Bootstrap probability SR ≤ 0', prob(test.probability_nonpositive)]);
        } else {
            rows.push([`${label} · p`, prob(test.p)]);
        }
    }
    for (const [name, row] of Object.entries(data.shrinkage)) {
        rows.push([`${name.replaceAll('_', ' ')} × ${row.factor}`, reportNumber(row.annual_sr)]);
    }
    $('robustTable').innerHTML = `<table><tbody>${rows.map(([label, v]) =>
        `<tr><th>${escapeHtml(label)}</th><td>${escapeHtml(v)}</td></tr>`).join('')}</tbody></table>`;
}

function renderSensitivity(data) {
    const x = data.axes.at(-1), y = data.axes.length === 2 ? data.axes[0] : null;
    const headers = x.values.map(v => `<th>${escapeHtml(v)}</th>`).join('');
    const body = data.matrix.map((row, i) => `<tr><th>${escapeHtml(y?.values[i] ?? data.objective)}</th>` +
        row.map((v, j) => {
            const selected = data.selected[0] === i && data.selected[1] === j;
            const color = v > 0 ? 'gain' : v < 0 ? 'loss' : '';
            return `<td class="${color}">${selected ? '✓ ' : ''}${reportNumber(v)}</td>`;
        }).join('') + '</tr>').join('');
    $('robustTable').innerHTML = `<table class="heatmap"><thead><tr>
        <th>${escapeHtml(y ? `${y.key} / ${x.key}` : x.key)}</th>${headers}</tr></thead><tbody>${body}</tbody></table>`;
    $('robustStatus').textContent += ` ${data.train_bars} training bars · plateau ${reportNumber(data.plateau)} (${data.label}) · ${data.members.length} forecast member(s) · ${data.errors.length} failed cells.`;
    $('directionPreview').hidden = false;
    state.directionChart = lineChart($('robustCurve'), data.forecast.map(p => p.date),
        data.forecast.map(p => p.forecast), state.directionChart);
}

async function runRobustness(kind) {
    $('robustResults').hidden = false;
    $('directionPreview').hidden = true;
    $('robustTable').innerHTML = '';
    $('robustStatus').textContent = 'Analyzing development data…';
    $('robustNotes').textContent = '';
    try {
        if (!state.currentSpec) throw new Error('Compile a Spec in Strategy Studio first.');
        setLoading(true);
        const body = { spec: applyRiskToSpec(state.currentSpec), ...forecastData(state.currentSpec) };
        if (kind === 'significance') {
            body.draws = Number($('robustDraws').value);
            body.seed = Number($('robustSeed').value);
            body.block_length = Number($('robustBlock').value);
            body.nulls = ['bootstrap'];
            if ($('priceNull').checked) body.nulls.push('prices');
            if ($('entryNull').checked) body.nulls.push('entries');
        } else {
            try { body.param_grid = JSON.parse($('optGrid').value); } catch { throw new Error('Invalid param grid JSON'); }
            body.selection = $('gridSelection').value;
            body.objective = $('wfObjective').value;
            body.ensemble = $('gridEnsemble').checked;
        }
        const data = await api(`/api/research/${kind}`, {method:'POST', body:JSON.stringify(body)});
        $('robustStatus').textContent = data.holdout
            ? `${data.trial_count} family trials · holdout ${data.holdout.state}, excluded.`
            : 'Anonymous · no locked holdout.';
        $('robustNotes').textContent = [...data.assumptions, ...(data.warnings || [])].join(' ');
        if (kind === 'significance') renderSignificance(data);
        else renderSensitivity(data);
    } catch (e) {
        $('robustStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
}

$('significanceBtn')?.addEventListener('click', () => runRobustness('significance'));
$('sensitivityBtn')?.addEventListener('click', () => runRobustness('sensitivity'));

function renderPairLab(data) {
    const {start, end, bars, gaps, dropped} = data.sample;
    const fmt = n => Number.isFinite(n) ? n.toFixed(3) : '—';
    const columns = data.tests.map((t, i) => [
        `${i ? 'Comparison' : 'Primary'} · ${t.y}${t.x ? ` on ${t.x}` : ''}`,
        t.reject_5pct ? 'Reject at 5%' : 'Do not reject at 5%',
        `${fmt(t.statistic)} · ${t.lag} · ${t.nobs}`,
        ['1%', '5%', '10%'].map(key => fmt(t.critical[key])).join(' / '),
        `${fmt(t.beta)} / ${fmt(t.intercept)}`,
        `${fmt(t.half_life)} / ${fmt(t.hurst)}`,
        `${fmt(t.variance_ratio.ratio)} / ${fmt(t.variance_ratio.z)}`
    ]);
    const rows = ['Direction', 'Unit root', 'Statistic · lag · n', '1% / 5% / 10%', 'β / intercept',
        'Half-life (bars) / Hurst', `VR(${data.tests[0].variance_ratio.k}) / z`];
    $('pairStatus').textContent = `${data.method.toUpperCase()} · ${data.transform} · ${bars} matched bars, ${start} to ${end}. ${dropped} excluded (${gaps} gaps).`;
    $('pairTable').innerHTML = '<table><tbody>' + rows.map((name, i) =>
        `<tr><th scope="row">${name}</th>${columns.map(col => `<td>${escapeHtml(col[i])}</td>`).join('')}</tr>`
    ).join('') + '</tbody></table>';
    $('pairNotes').textContent = 'Non-rejection does not prove a unit root. A shorter sample has less power. ' +
        'The variance-ratio z assumes homoskedastic increments. Half-life is unavailable for a nonnegative slope.';
}

function renderHedges(data) {
    const {start, end, bars, dropped} = data.sample;
    const fmt = x => Number(x).toFixed(4);
    const rows = [];
    const series = [['Spread', p => p.spread]];
    $('pairStatus').textContent = `${data.method} · ${data.mode || data.transform} · ${bars} matched bars, ${start} to ${end}. ${dropped} excluded.`;
    if (data.method === 'kalman') {
        const last = data.history.at(-1);
        rows.push(['Predicted β', fmt(last.predicted_beta)], ['Updated β', fmt(last.beta)],
            ['Innovation z', fmt(last.z)], ['Prediction variance Q', fmt(last.q)]);
        series.push(['Pre-update z', p => p.z], ['Predicted hedge (shares)', p => p.predicted_beta],
            ['Updated hedge (shares)', p => p.beta]);
        $('pairNotes').textContent = `${data.symbols[0]} on ${data.symbols[1]}. Spread in ₹ uses the prior hedge. ` +
            `δ = ${data.delta}, measurement variance = ${data.ve}. ` +
            (data.mode === 'raw' ? 'Raw estimates depend on price units.' : 'Each price is scaled by its initial close.');
    } else {
        $('pairStatus').textContent += ` Trace rank at 5%: ${data.rank} · lag ${data.lag}.`;
        rows.push(['Null rank', 'Trace / 95%', 'Max eigen / 95%']);
        data.tests.forEach(t => rows.push([t.rank, `${fmt(t.trace)} / ${fmt(t.trace_critical[1])}`,
            `${fmt(t.max_eigen)} / ${fmt(t.max_critical[1])}`]));
        rows.push(['Leg', 'First vector', '']);
        data.symbols.forEach((s, i) => {
            rows.push([s, fmt(data.vectors[0][i]), '']);
            if (i !== data.anchor) series.push([`Weight · ${s}`, p => p.vector[i]]);
        });
        series.push(['Trace rank at 5%', p => p.rank]);
        $('pairNotes').textContent = `Full-sample vector normalized to ${data.symbols[data.anchor]}. ` +
            `History uses ${data.window} prior bars every ${data.stride} sessions. ` +
            (data.history.length ? 'A vector alone does not imply cointegration.' : 'Request more bars to see rolling fits.');
    }
    $('pairTable').innerHTML = '<table><tbody>' + rows.map(row =>
        '<tr>' + row.map(cell => `<td>${escapeHtml(cell)}</td>`).join('') + '</tr>').join('') + '</tbody></table>';
    if (!data.history.length) return;
    $('hedgePlot').hidden = false;
    const selector = $('hedgeSeries');
    selector.innerHTML = series.map(([label],i) => `<option value="${i}">${escapeHtml(label)}</option>`).join('');
    selector.value = '0';
    selector.onchange = () => {
        state.hedgeChart = lineChart($('hedgeChart'), data.history.map(p => p.date),
            data.history.map(series[selector.value][1]), state.hedgeChart);
    };
    selector.onchange();
}

$('pairMethod')?.addEventListener('change', () => {
    const mode = $('pairMethod').value;
    $('spreadRatio').disabled = mode !== 'unit';
    $('spreadRatio').checked = false;
    const kalman = ['raw', 'normalized'].includes(mode);
    $('pairTransform').disabled = $('pairLag').disabled = kalman;
    $('pairTransform').value = mode === 'unit' ? 'log' : 'levels';
    $('pairLag').value = mode === 'johansen' ? '1' : '';
    $('pairLag').placeholder = mode === 'unit' ? 'Auto (AIC)' : '—';
});

$('saveSpread').addEventListener('click', async () => {
    try {
        setLoading(true);
        if (!state.token) throw new Error('Sign in to save a private strategy.');
        const symbols = $('pairSymbols').value.split(',').map(s => s.trim()).filter(Boolean);
        const mode = $('pairMethod').value;
        if (mode === 'raw') throw new Error('Choose normalized Kalman for simulation.');
        const method = mode === 'normalized' ? 'kalman' : mode === 'johansen' ? 'johansen'
            : $('spreadRatio').checked ? 'ratio' : 'ols';
        const transform = method === 'ratio' ? 'ratio' : $('pairTransform').value === 'log' ? 'log' : 'price';
        const params = {method, transform, window:Number($('spreadWindow').value)};
        if (method === 'johansen') params.lag = Number($('pairLag').value || '1');
        const spec = {version:2, name:`${method.toUpperCase()} spread · ${symbols.join(' / ')}`,
            universe:{symbols, timeframe:'1d'}, constraints:{allow_short:true},
            forecast:{rules:[{type:'pair_spread',params}]}};
        const {strategy} = await api('/api/strategies', {method:'POST', body:JSON.stringify({
            spec, source:'pair_lab', tags:['forecast','pairs'], is_public:false,
        })});
        setSpec(strategy.spec, {explanation:strategy.description});
        $('spreadStatus').textContent = `${strategy.name} saved privately and loaded. Open Studio to backtest.`;
    } catch (e) {
        $('spreadStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

function renderMomentum(data) {
    const best = data.selected;
    const rows = data.horizons.map(lag => `<tr><th>${lag}</th>` +
        data.cells.filter(c => c.lookback === lag).map(c => {
            const chosen = best?.lookback === lag && best.hold === c.hold;
            const color = c.r > 0 ? 'gain' : c.r < 0 ? 'loss' : '';
            return `<td class="${color}">${chosen ? '✓ ' : ''}${reportNumber(c.r)}<br>` +
                `<small>n ${c.n} · p ${Number.isFinite(c.p) ? c.p.toPrecision(2) : '—'}</small></td>`;
        }).join('') + '</tr>').join('');
    $('momentumTable').innerHTML = `<table class="heatmap"><thead><tr><th>Lookback / hold</th>` +
        data.horizons.map(h => `<th>${h}</th>`).join('') + `</tr></thead><tbody>${rows}</tbody></table>`;
    $('momentumStatus').textContent += best
        ? ` Highest positive correlation: ${best.lookback}/${best.hold} · r ${reportNumber(best.r)}.`
        : ' No positive correlation with a defined p-value.';
}

function renderRegime(data) {
    const last = data.history.at(-1);
    $('momentumStatus').textContent += ` Latest 126-session Sharpe: reversal ${reportNumber(last.mr_sr)}, ` +
        `momentum ${reportNumber(last.momentum_sr)} · underlying volatility ${reportNumber(last.vol_proxy,100)}%.`;
    $('regimePlot').hidden = false;
    state.regimeChart?.destroy();
    state.regimeChart = new Chart($('regimeChart'), {type:'line', data:{
        labels:data.history.map(x => x.date.slice(0,10)),
        datasets:[['Reversal','mr_sr','#dfdfdf'],['Momentum','momentum_sr','#34d3a1']].map(
            ([label,key,borderColor]) => ({label,borderColor,data:data.history.map(x => x[key]),pointRadius:0})),
    }});
}

async function momentumReport(scan) {
    $('regimePlot').hidden = true;
    $('momentumTable').innerHTML = '';
    $('momentumNotes').textContent = '';
    $('momentumStatus').textContent = 'Checking the training sample…';
    try {
        setLoading(true);
        const body = {source:'yahoo', adjusted:true, timeframe:'1d', symbol:$('momentumSymbol').value.trim(),
            lookback:Number($('momentumBars').value), strict:$('momentumStride').value === 'strict'};
        const path = scan ? 'momentum-scan' : 'regime-report';
        const data = await api(`/api/research/${path}`, {method:'POST',body:JSON.stringify(body)});
        $('momentumStatus').textContent = `${data.train_bars} sessions through ${data.through.slice(0,10)} · ${data.excluded} excluded.`;
        if (scan) renderMomentum(data); else renderRegime(data);
        $('momentumNotes').textContent = data.warnings.join(' ');
    } catch (error) {
        $('momentumStatus').textContent = error.message;
    } finally {
        setLoading(false);
    }
}
$('runMomentum').addEventListener('click', () => momentumReport(true));
$('runRegime').addEventListener('click', () => momentumReport(false));

$('runPairLab')?.addEventListener('click', async () => {
    $('pairStatus').textContent = 'Matching daily observations…';
    $('pairTable').innerHTML = '';
    $('pairNotes').textContent = '';
    $('hedgePlot').hidden = true;
    try {
        setLoading(true);
        const symbols = $('pairSymbols').value.split(',').map(s => s.trim()).filter(Boolean);
        const mode = $('pairMethod').value;
        const kalman = ['raw', 'normalized'].includes(mode);
        const path = kalman ? 'kalman' : mode === 'johansen' || symbols.length !== 1 ? 'cointegration' : 'stationarity';
        const body = {symbols, source:'yahoo', timeframe:'1d', adjusted:true,
            transform:$('pairTransform').value, lookback:Number($('pairBars').value),
            lag:$('pairLag').value === '' ? null : Number($('pairLag').value)};
        if (kalman) body.mode = mode;
        if (mode === 'johansen') body.method = mode;
        const data = await api(`/api/research/${path}`, {method:'POST', body:JSON.stringify(body)});
        if (kalman || mode === 'johansen') renderHedges(data);
        else renderPairLab(data);
    } catch (e) {
        $('pairStatus').textContent = e.message;
    } finally {
        setLoading(false);
    }
});

$('compareBtn')?.addEventListener('click', async () => {
    try {
        setLoading(true);
        const data = await api('/api/research/compare', {
            method: 'POST',
            body: JSON.stringify({
                ...forecastData(state.currentSpec),
                strategies: [
                    { builtin_id: 'builtin_rsi_mean_reversion' },
                    { builtin_id: 'builtin_ema_trend' },
                    { builtin_id: 'builtin_macd_momentum' },
                    ...(state.currentSpec ? [{ name: 'Current Spec', spec: applyRiskToSpec(state.currentSpec) }] : []),
                ],
            }),
        });
        $('researchOut').textContent = JSON.stringify({ ranked_by_sharpe: data.ranked_by_sharpe }, null, 2);
        renderResearchTable(data.results || []);
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

async function saveWatchlist() {
    const symbols = $('watchSymbols').value.split(',').map(s => s.trim()).filter(Boolean);
    const data = await api('/api/watchlists', {
        method: 'POST',
        body: JSON.stringify({ name: 'India watchlist', symbols }),
    });
    state.watchlistId = data.watchlist.id;
    return data.watchlist;
}

function renderWatchlist(data) {
    $('researchOut').textContent = JSON.stringify(data, null, 2);
    const notice = [...(data.warnings || []), data.error].filter(Boolean).join(' ');
    renderResearchTable((data.results || []).map(r => ({
        name: `${r.symbol} · ${r.provider}`,
        metrics: r.metrics,
        error: r.error,
    })), notice);
}

$('watchSymbols')?.addEventListener('input', () => { state.watchlistId = null; });

$('createWatchBtn')?.addEventListener('click', async () => {
    if (!state.token) return $('authToggleBtn').click();
    try {
        setLoading(true);
        $('researchOut').textContent = JSON.stringify(await saveWatchlist(), null, 2);
    } catch (e) {
        alert(e.message);
    } finally {
        setLoading(false);
    }
});

$('runWatchBtn')?.addEventListener('click', async () => {
    if (!state.token) return $('authToggleBtn').click();
    if (!state.currentSpec) {
        alert('Compile a Spec first');
        return;
    }
    try {
        setLoading(true);
        if (!state.watchlistId) await saveWatchlist();
        const provider = $('watchProvider').value;
        const data = await api(`/api/watchlists/${state.watchlistId}/run`, {
            method: 'POST',
            body: JSON.stringify({
                spec: applyRiskToSpec(state.currentSpec),
                source: provider === 'csv' ? 'csv' : 'live',
                provider,
            }),
        });
        renderWatchlist(data);
    } catch (e) {
        renderWatchlist(e.response?.error ? e.response : { error: e.message });
    } finally {
        setLoading(false);
    }
});

document.addEventListener('DOMContentLoaded', async () => {
    await loadMe();
    refreshAuthUI();
    showPlaceholderMetrics($('studioMetrics'));
    showPlaceholderMetrics($('classicMetrics'));
    showPlaceholderMetrics($('paperMetrics'));
    // Seed a default example Spec so paper/backtest buttons can work after compile
    $('nlInput').value = 'Buy BANKNIFTY when RSI is below 30 and price is above VWAP. Exit when RSI is above 65 or stop-loss hits 1.5%.';
});
