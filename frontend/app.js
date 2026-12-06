/**
 * AlgoTrader Board — Frontend Application
 * Split-flap concourse visual language · API + charts
 */

const API_BASE = window.location.origin;

const BOARD = {
    void: '#0d0d0d',
    face: '#141414',
    rule: 'rgba(255, 255, 255, 0.06)',
    ink: '#f5f5f0',
    inkDim: '#a8a89e',
    inkMute: '#6e6e66',
    amber: '#f5a623',
    green: '#2ecc71',
    red: '#e23b3b',
};

let equityChart = null;
let drawdownChart = null;

const backtestForm = document.getElementById('backtestForm');
const runBtn = document.getElementById('runBtn');
const loadingOverlay = document.getElementById('loadingOverlay');
const rsiPeriodSlider = document.getElementById('rsiPeriod');
const rsiPeriodValue = document.getElementById('rsiPeriodValue');
const csvUpload = document.getElementById('csvUpload');
const uploadBtn = document.getElementById('uploadBtn');
const fileName = document.getElementById('fileName');
const uploadStatus = document.getElementById('uploadStatus');

document.addEventListener('DOMContentLoaded', () => {
    initializeForm();
    initializeCharts();
});

/**
 * Initialize form event handlers
 */
function initializeForm() {
    // Form submission
    if (backtestForm) {
        backtestForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            await runBacktest();
        });
    }

    // RSI slider value display
    if (rsiPeriodSlider) {
        rsiPeriodSlider.addEventListener('input', (e) => {
            rsiPeriodValue.textContent = e.target.value;
        });
    }

    // File selection
    if (csvUpload) {
        const dropZone = document.getElementById('dropZone');

        // Standard input change
        csvUpload.addEventListener('change', (e) => {
            handleFileSelect(e.target.files[0]);
        });

        // Drag and drop events
        if (dropZone) {
            ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
                dropZone.addEventListener(eventName, preventDefaults, false);
            });

            ['dragenter', 'dragover'].forEach(eventName => {
                dropZone.addEventListener(eventName, highlight, false);
            });

            ['dragleave', 'drop'].forEach(eventName => {
                dropZone.addEventListener(eventName, unhighlight, false);
            });

            dropZone.addEventListener('drop', handleDrop, false);
        }
    }

    function preventDefaults(e) {
        e.preventDefault();
        e.stopPropagation();
    }

    function highlight(e) {
        document.getElementById('dropZone').classList.add('drag-over');
    }

    function unhighlight(e) {
        document.getElementById('dropZone').classList.remove('drag-over');
    }

    function handleDrop(e) {
        const dt = e.dataTransfer;
        const files = dt.files;
        handleFileSelect(files[0]);
    }

    function handleFileSelect(file) {
        if (file) {
            fileName.textContent = file.name;
            fileName.classList.add('selected-file-name');
            uploadBtn.disabled = false;
            // Update input files if came from drop
            if (csvUpload.files[0] !== file) {
                const dataTransfer = new DataTransfer();
                dataTransfer.items.add(file);
                csvUpload.files = dataTransfer.files;
            }
        } else {
            fileName.textContent = 'Select CSV File';
            fileName.classList.remove('selected-file-name');
            uploadBtn.disabled = true;
        }
    }

    // Upload button
    if (uploadBtn) {
        uploadBtn.addEventListener('click', async () => {
            await uploadData();
        });
    }
}

/**
 * Initialize empty charts
 */
function initializeCharts() {
    if (typeof Chart === 'undefined') return;

    const chartOptions = {
        responsive: true,
        maintainAspectRatio: false,
        interaction: {
            mode: 'index',
            intersect: false,
        },
        plugins: {
            legend: {
                display: false
            },
            tooltip: {
                backgroundColor: BOARD.face,
                titleColor: BOARD.ink,
                bodyColor: BOARD.inkDim,
                borderColor: 'rgba(255, 255, 255, 0.1)',
                borderWidth: 1,
                cornerRadius: 2,
                padding: 10,
                displayColors: false,
                titleFont: { family: "'Barlow Condensed', sans-serif", weight: '700' },
                bodyFont: { family: "'JetBrains Mono', monospace" }
            }
        },
        scales: {
            x: {
                grid: {
                    color: BOARD.rule,
                    drawBorder: false
                },
                ticks: {
                    color: BOARD.inkMute,
                    maxTicksLimit: 8,
                    font: { family: "'JetBrains Mono', monospace", size: 10 }
                }
            },
            y: {
                grid: {
                    color: BOARD.rule,
                    drawBorder: false
                },
                ticks: {
                    color: BOARD.inkMute,
                    font: { family: "'JetBrains Mono', monospace", size: 10 },
                    callback: function (value) {
                        return '₹' + value.toLocaleString();
                    }
                }
            }
        }
    };

    const equityCanvas = document.getElementById('equityChart');
    if (equityCanvas) {
        const equityCtx = equityCanvas.getContext('2d');
        equityChart = new Chart(equityCtx, {
            type: 'line',
            data: {
                labels: [],
                datasets: [{
                    label: 'Portfolio Value',
                    data: [],
                    borderColor: BOARD.amber,
                    backgroundColor: createGradient(equityCtx, BOARD.amber),
                    borderWidth: 1.75,
                    fill: true,
                    tension: 0.25,
                    pointRadius: 0,
                    pointHoverRadius: 4,
                    pointHoverBackgroundColor: BOARD.amber
                }]
            },
            options: chartOptions
        });
    }

    const drawdownCanvas = document.getElementById('drawdownChart');
    if (drawdownCanvas) {
        const drawdownCtx = drawdownCanvas.getContext('2d');
        const drawdownOptions = { ...chartOptions };
        drawdownOptions.scales = {
            ...chartOptions.scales,
            y: {
                ...chartOptions.scales.y,
                ticks: {
                    color: BOARD.inkMute,
                    font: { family: "'JetBrains Mono', monospace", size: 10 },
                    callback: function (value) {
                        return value.toFixed(1) + '%';
                    }
                }
            }
        };

        drawdownChart = new Chart(drawdownCtx, {
            type: 'line',
            data: {
                labels: [],
                datasets: [{
                    label: 'Drawdown',
                    data: [],
                    borderColor: BOARD.red,
                    backgroundColor: createGradient(drawdownCtx, BOARD.red),
                    borderWidth: 1.75,
                    fill: true,
                    tension: 0.25,
                    pointRadius: 0,
                    pointHoverRadius: 4,
                    pointHoverBackgroundColor: BOARD.red
                }]
            },
            options: drawdownOptions
        });
    }
}

/**
 * Create gradient for chart backgrounds
 */
function createGradient(ctx, color) {
    const gradient = ctx.createLinearGradient(0, 0, 0, 280);
    gradient.addColorStop(0, color + '40');
    gradient.addColorStop(1, color + '00');
    return gradient;
}

async function runBacktest() {
    setLoading(true);
    setFeedStatus('running', 'Running');

    try {
        const formData = new FormData(backtestForm);
        const params = {};

        formData.forEach((value, key) => {
            params[key] = value;
        });

        params.commission = parseFloat(params.commission) / 100;

        const response = await fetch(`${API_BASE}/api/run-backtest`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(params)
        });

        const data = await response.json();

        if (!data.success) {
            throw new Error(data.error || 'Backtest failed');
        }

        updateMetrics(data.metrics, data.summary);
        updateCharts(data.equity_curve, data.drawdown);
        updateTradesTable(data.trades);

        const boardHint = document.getElementById('boardHint');
        if (boardHint) boardHint.hidden = true;

        const viewGraphBtn = document.getElementById('viewGraphBtn');
        if (viewGraphBtn) {
            viewGraphBtn.style.display = 'inline-flex';
        }

        setFeedStatus('ready', 'Ready');
    } catch (error) {
        console.error('Backtest error:', error);
        setFeedStatus('error', 'Error');
        alert('Error running backtest: ' + error.message);
    } finally {
        setLoading(false);
    }
}

/**
 * Upload CSV data
 */
async function uploadData() {
    const file = csvUpload.files[0];
    if (!file) return;

    // Show uploading state
    uploadBtn.innerHTML = '<span class="btn-loader"></span> Uploading...';
    uploadBtn.disabled = true;

    try {
        const formData = new FormData();
        formData.append('file', file);

        const response = await fetch(`${API_BASE}/api/upload`, {
            method: 'POST',
            body: formData
        });

        const data = await response.json();

        if (!data.success) {
            throw new Error(data.error || 'Upload failed');
        }

        // Success
        uploadStatus.textContent = `Using: ${data.data_info.filename}`;
        uploadStatus.classList.add('success');

        // Trigger backtest to refresh view with new data
        // We can pass a flag or just let runBacktest use the updated backend state
        await runBacktest();

        alert('Data uploaded successfully!');

    } catch (error) {
        console.error('Upload error:', error);
        alert('Error uploading data: ' + error.message);
        uploadStatus.textContent = 'Upload failed';
        uploadStatus.classList.add('error');
    } finally {
        uploadBtn.innerHTML = 'Upload Data';
        uploadBtn.disabled = false;
    }
}

/**
 * Split-flap cascade: scramble digits then settle on final value
 */
function renderFlapRow(el, text) {
    const row = document.createElement('span');
    row.className = 'flap-row';
    for (const ch of String(text)) {
        if (ch === ' ') {
            const gap = document.createElement('span');
            gap.style.width = '0.35em';
            row.appendChild(gap);
            continue;
        }
        const cell = document.createElement('span');
        cell.className = 'flap-digit';
        cell.textContent = ch;
        row.appendChild(cell);
    }
    el.replaceChildren(row);
    el.classList.add('flap-mounted');
}

function cascadeText(el, finalText, options = {}) {
    if (!el) return;
    const duration = options.duration ?? 720;
    const chars = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ₹+-%.,∞';
    const target = String(finalText);
    const start = performance.now();
    el.classList.remove('positive', 'negative');
    el.classList.add('cascading', 'flap-mounted');

    function paint(str) {
        renderFlapRow(el, str);
    }

    function frame(now) {
        const t = Math.min(1, (now - start) / duration);
        if (t < 1) {
            let out = '';
            for (let i = 0; i < target.length; i++) {
                const settleAt = (i + 1) / target.length;
                if (t >= settleAt) {
                    out += target[i];
                } else if (/\s/.test(target[i])) {
                    out += target[i];
                } else {
                    out += chars[Math.floor(Math.random() * chars.length)];
                }
            }
            paint(out);
            requestAnimationFrame(frame);
        } else {
            paint(target);
            el.classList.remove('cascading');
            if (options.settleClass) {
                el.classList.add(options.settleClass);
            }
        }
    }

    requestAnimationFrame(frame);
}

function updateMetrics(metrics, summary) {
    const totalReturn = document.getElementById('totalReturn');
    const totalReturnPct = document.getElementById('totalReturnPct');
    const returnClass = summary.total_return_pct >= 0 ? 'positive' : 'negative';

    cascadeText(totalReturn, formatCurrency(summary.total_return), {
        settleClass: returnClass,
        duration: 780
    });
    totalReturnPct.textContent = formatPercentage(summary.total_return_pct);
    totalReturnPct.className = 'metric-sub ' + returnClass;

    const sharpe = metrics.risk.sharpe_ratio;
    cascadeText(document.getElementById('sharpeRatio'), sharpe.toFixed(2), {
        settleClass: sharpe >= 0 ? 'positive' : 'negative',
        duration: 640
    });
    cascadeText(document.getElementById('maxDrawdown'), formatPercentage(metrics.risk.max_drawdown_pct), {
        settleClass: 'negative',
        duration: 700
    });
    const winRate = metrics.trades.win_rate;
    cascadeText(document.getElementById('winRate'), formatPercentage(winRate), {
        settleClass: winRate >= 0 ? 'positive' : 'negative',
        duration: 660
    });
    cascadeText(document.getElementById('totalTrades'), String(metrics.trades.total_trades), { duration: 560 });

    const pf = metrics.trades.profit_factor;
    const pfText = pf === Infinity ? '∞' : pf.toFixed(2);
    cascadeText(document.getElementById('profitFactor'), pfText, {
        settleClass: pf === Infinity || pf >= 1 ? 'positive' : 'negative',
        duration: 620
    });
}

/**
 * Update charts with new data
 */
function updateCharts(equityCurve, drawdown) {
    // Prepare data
    const labels = equityCurve.map(d => formatDate(d.date));
    const equityData = equityCurve.map(d => d.equity);
    const drawdownData = drawdown.map(d => d.drawdown_pct);

    // Update Equity Chart
    equityChart.data.labels = labels;
    equityChart.data.datasets[0].data = equityData;
    equityChart.update('none');

    // Update Drawdown Chart
    drawdownChart.data.labels = labels;
    drawdownChart.data.datasets[0].data = drawdownData;
    drawdownChart.update('none');
}

/**
 * Render detailed chart with indicators and signals
 */
/**
 * Render interactive trading chart using Lightweight Charts
 */
function renderTradingChart(data) {
    const container = document.getElementById('chartContainer');
    // Clear previous
    container.innerHTML = '';

    // Create Chart
    const chart = LightweightCharts.createChart(container, {
        layout: {
            background: { type: 'solid', color: BOARD.void },
            textColor: BOARD.inkDim,
            fontFamily: "'JetBrains Mono', ui-monospace, monospace",
        },
        grid: {
            vertLines: { color: BOARD.rule },
            horzLines: { color: BOARD.rule },
        },
        crosshair: {
            mode: LightweightCharts.CrosshairMode.Normal,
        },
        rightPriceScale: {
            borderColor: 'rgba(255, 255, 255, 0.12)',
        },
        leftPriceScale: {
            visible: true,
            borderColor: 'rgba(255, 255, 255, 0.12)',
        },
        timeScale: {
            borderColor: 'rgba(255, 255, 255, 0.12)',
            timeVisible: true,
        },
    });

    // Handle resizing
    window.addEventListener('resize', () => {
        chart.resize(container.clientWidth, container.clientHeight);
    });

    // 1. Candlestick Series (OHLC)
    // Map data to LWC format
    // data.ohlc contains { time (unix), open, high, low, close }
    const candleData = data.ohlc.map(d => ({
        time: d.time + 19800, // Shift for IST (UTC+5:30) if desired, or just use d.time for UTC. Let's keep IST shift for now as requested context implies Indian user.
        open: d.open,
        high: d.high,
        low: d.low,
        close: d.close,
    }));

    // Sort items by time to prevent LWC errors
    candleData.sort((a, b) => a.time - b.time);

    // Remove duplicates if any
    const uniqueCandleData = [];
    let lastTime = null;
    for (const item of candleData) {
        if (item.time !== lastTime) {
            uniqueCandleData.push(item);
            lastTime = item.time;
        }
    }

    const mainSeries = chart.addCandlestickSeries({
        upColor: BOARD.green,
        downColor: BOARD.red,
        borderVisible: false,
        wickUpColor: BOARD.green,
        wickDownColor: BOARD.red,
    });

    mainSeries.setData(uniqueCandleData);

    // 2. Indicators
    const indicators = data.indicators || {};
    const colors = [BOARD.amber, '#5dade2', '#af7ac5', '#48c9b0', '#f5c542'];
    let colorIdx = 0;

    const overlaySeriesMap = new Map(); // name -> series

    const overlaysList = document.getElementById('overlaysList');
    overlaysList.innerHTML = ''; // Clear list

    Object.keys(indicators).forEach(key => {
        // Skip if data is empty or all null
        if (!indicators[key] || indicators[key].length === 0) return;

        // Determine series type
        let series;
        let color = colors[colorIdx % colors.length];

        let label = key.replace(/_/g, ' ').toUpperCase();

        // BB logic: Upper/Lower usually share color
        if (key === 'bb_upper' || key === 'bb_lower') {
            color = 'rgba(16, 185, 129, 0.5)';
            label = key === 'bb_upper' ? 'BB Upper' : 'BB Lower';
        }

        const oscillators = ['rsi', 'adx'];
        const isOscillator = oscillators.includes(key);

        series = chart.addLineSeries({
            color: color,
            lineWidth: 1,
            title: label,
            priceScaleId: isOscillator ? 'left' : 'right',
        });

        const lineData = data.dates.map((ts, i) => ({
            time: ts + 19800,
            value: indicators[key][i]
        })).filter(d => d.value !== null && d.value !== undefined) // Filter nulls
            .sort((a, b) => a.time - b.time);

        // Remove duplicates for lineData
        const uniqueLineData = [];
        let lastLineTime = null;
        for (const item of lineData) {
            if (item.time !== lastLineTime) {
                uniqueLineData.push(item);
                lastLineTime = item.time;
            }
        }

        series.setData(uniqueLineData);

        // Store for toggling
        overlaySeriesMap.set(key, series);

        if (key !== 'bb_upper' && key !== 'bb_lower') {
            colorIdx++;
        }

        // Add Toggle UI
        const toggleItem = document.createElement('label');
        toggleItem.className = 'toggle-item';
        toggleItem.innerHTML = `
            <span class="toggle-label">
                <span class="color-dot" style="background-color: ${color};"></span>
                ${label}
            </span>
            <input type="checkbox" class="toggle-checkbox" checked data-key="${key}">
        `;

        // Event listener
        toggleItem.querySelector('input').addEventListener('change', (e) => {
            const isVisible = e.target.checked;
            series.applyOptions({ visible: isVisible });
        });

        overlaysList.appendChild(toggleItem);
    });

    // 3. Markers (Buy/Sell)
    const markers = [];

    try {
        // Process Buy Signals
        if (data.signals.buy) {
            data.signals.buy.forEach(sig => {
                // Backend now sends timestamps (floats) or strings. Handle both.
                let timeVal = sig.date;
                if (typeof timeVal === 'string') {
                    // Fallback if backend not updated or cached data
                    timeVal = new Date(timeVal).getTime() / 1000;
                }

                if (!isNaN(timeVal)) {
                    markers.push({
                        time: timeVal + 19800,
                        position: 'belowBar',
                        color: BOARD.green,
                        shape: 'arrowUp',
                        text: 'BUY',
                    });
                }
            });
        }

        // Process Sell Signals
        if (data.signals.sell) {
            data.signals.sell.forEach(sig => {
                let timeVal = sig.date;
                if (typeof timeVal === 'string') {
                    timeVal = new Date(timeVal).getTime() / 1000;
                }

                if (!isNaN(timeVal)) {
                    markers.push({
                        time: timeVal + 19800,
                        position: 'aboveBar',
                        color: BOARD.red,
                        shape: 'arrowDown',
                        text: 'SELL',
                    });
                }
            });
        }

        // Sort markers by time
        markers.sort((a, b) => a.time - b.time);
        mainSeries.setMarkers(markers);

    } catch (err) {
        console.error("Error setting markers:", err);
    }

    // Toggle Markers
    const toggleBuy = document.getElementById('toggleBuy');
    const toggleSell = document.getElementById('toggleSell');

    const updateMarkers = () => {
        const activeMarkers = markers.filter(m => {
            if (m.text === 'BUY' && !toggleBuy.checked) return false;
            if (m.text === 'SELL' && !toggleSell.checked) return false;
            return true;
        });
        mainSeries.setMarkers(activeMarkers);
    };

    if (toggleBuy) toggleBuy.addEventListener('change', updateMarkers);
    if (toggleSell) toggleSell.addEventListener('change', updateMarkers);

    // Fit content
    try {
        chart.timeScale().fitContent();
    } catch (e) {
        console.warn("Fit content failed:", e);
    }
}


/**
 * Update trades table
 */
function updateTradesTable(trades) {
    const tbody = document.getElementById('tradesTableBody');
    const tradesCount = document.getElementById('tradesCount');

    tradesCount.textContent = `${trades.length} trades`;

    if (trades.length === 0) {
        tbody.innerHTML = `
            <tr class="empty-row">
                <td colspan="8">No trades executed</td>
            </tr>
        `;
        return;
    }

    tbody.innerHTML = trades.map(trade => `
        <tr>
            <td>${formatDate(trade.entry_date)}</td>
            <td>${formatCurrency(trade.entry_price)}</td>
            <td>${formatDate(trade.exit_date)}</td>
            <td>${formatCurrency(trade.exit_price)}</td>
            <td><span class="trade-side ${trade.side.toLowerCase()}">${trade.side}</span></td>
            <td class="${trade.pnl >= 0 ? 'pnl-positive' : 'pnl-negative'}">${formatCurrency(trade.pnl)}</td>
            <td class="${trade.pnl_percent >= 0 ? 'pnl-positive' : 'pnl-negative'}">${formatPercentage(trade.pnl_percent)}</td>
            <td>${trade.duration_days}d</td>
        </tr>
    `).join('');
}

function setLoading(isLoading) {
    if (!runBtn || !loadingOverlay) return;
    if (isLoading) {
        runBtn.classList.add('loading');
        loadingOverlay.classList.add('active');
    } else {
        runBtn.classList.remove('loading');
        loadingOverlay.classList.remove('active');
    }
}

function setFeedStatus(state, label) {
    const feed = document.getElementById('feedStatus');
    const dot = document.getElementById('statusDot');
    if (feed) {
        feed.textContent = label;
        feed.className = 'value ' + (state === 'running' ? 'running' : state === 'error' ? 'error' : 'ready');
    }
    if (dot) {
        dot.classList.toggle('amber', state === 'running');
    }
}

/**
 * Format currency
 */
function formatCurrency(value) {
    const abs = Math.abs(value);
    const formatted = abs >= 1000
        ? '₹' + (abs / 1000).toFixed(1) + 'K'
        : '₹' + abs.toFixed(0);
    return value < 0 ? '-' + formatted : formatted;
}

/**
 * Format percentage
 */
function formatPercentage(value) {
    const sign = value >= 0 ? '+' : '';
    return sign + value.toFixed(2) + '%';
}

/**
 * Format date
 */
function formatDate(dateStr) {
    const date = new Date(dateStr);
    return date.toLocaleDateString('en-IN', {
        day: '2-digit',
        month: 'short',
        year: '2-digit'
    });
}
