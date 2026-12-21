"""
API Server Module
Flask REST API for backtesting service and frontend.
"""

from __future__ import annotations

from dataclasses import asdict
from flask import Flask, g, has_request_context, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix
import os
import re
import secrets
import pandas as pd
from pathlib import Path
import traceback
from typing import Optional

from .data_loader import DataLoader, load_sample_data
from .strategy import get_strategy, MACrossoverRSIStrategy
from .backtest_engine import run_backtest, BacktestResult
from .performance import calculate_metrics, metrics_to_dict, PerformanceAnalyzer
from .platform.web import SafeJSONProvider, json_safe


# Prefer public/ (Vercel static convention) then frontend/ for local + publish packs.
_ROOT = Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "public" if (_ROOT / "public" / "index.html").is_file() else _ROOT / "frontend"

# Initialize Flask app
app = Flask(__name__, static_folder=str(_STATIC))
app.json = SafeJSONProvider(app)
# Grok Build / Vercel terminate TLS; honor X-Forwarded-* so secure cookies work.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_BYTES", str(5 * 1024 * 1024)))

# Same-origin by default; set CORS_ORIGINS=https://a.com,https://b.com only when needed.
_cors_origins = [
    o.strip() for o in (os.environ.get("CORS_ORIGINS") or "").split(",") if o.strip()
]
if _cors_origins:
    from flask_cors import CORS

    CORS(app, origins=_cors_origins, supports_credentials=False)

MAX_BACKTEST_ROWS = int(os.environ.get("MAX_BACKTEST_ROWS", "100000"))
_DATA_SESSION_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")

# Per-scope data caches (never share one upload across all visitors)
_data_cache_by_key: dict = {}
_uploaded_path_by_key: dict = {}
_dataset_timeframe_by_key: dict = {}
_builtin_dataset_timeframe = None
_default_data_cache = None
_last_backtest_by_key: dict = {}
# Opaque folder tokens so filesystem paths never embed sequential user IDs
_upload_dir_token_by_scope: dict = {}


def _issue_data_session() -> str:
    return secrets.token_urlsafe(18)


def _data_scope_key() -> str:
    """Isolate market data / uploads per authenticated user or anonymous session."""
    user = getattr(g, "user", None)
    if user is not None and getattr(user, "id", None) is not None:
        return f"user:{user.id}"
    sid = getattr(g, "data_session_id", None) or ""
    if sid and _DATA_SESSION_RE.fullmatch(sid):
        return f"anon:{sid}"
    return "default"


def _ensure_scoped_session() -> str:
    """Never keep anonymous traffic on the shared 'default' cache key."""
    key = _data_scope_key()
    if key != "default":
        return key
    sid = _issue_data_session()
    g.data_session_id = sid
    g.new_data_session = sid
    return f"anon:{sid}"


def _opaque_upload_dir(scope_key: str) -> Path:
    from .platform.paths import writable_uploads_dir

    token = _upload_dir_token_by_scope.get(scope_key)
    if not token:
        token = secrets.token_urlsafe(24)
        _upload_dir_token_by_scope[scope_key] = token
    path = writable_uploads_dir() / token
    path.mkdir(parents=True, exist_ok=True)
    return path


def _set_data_session_cookie(resp, sid: str):
    resp.set_cookie(
        "data_session",
        sid,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        max_age=60 * 60 * 24 * 30,
    )
    return resp


@app.before_request
def _load_optional_user_for_data_scope():
    """Attach bearer user and ensure every visitor has a data session."""
    g.user = None
    g.new_data_session = None
    header = (request.headers.get("X-Data-Session") or "").strip()
    cookie = (request.cookies.get("data_session") or "").strip()
    sid = header or cookie
    if sid and _DATA_SESSION_RE.fullmatch(sid):
        g.data_session_id = sid
    else:
        g.data_session_id = None

    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            from .platform.db import get_session
            from .platform.auth import get_bearer_user

            db = get_session()
            try:
                g.user = get_bearer_user(db)
            finally:
                db.close()
        except Exception:
            g.user = None

    # Assign anonymous session before any data/upload/backtest work (not only on upload).
    if g.user is None and not g.data_session_id and request.path.startswith("/api/"):
        if request.path.rstrip("/") not in ("/api/health",):
            g.data_session_id = _issue_data_session()
            g.new_data_session = g.data_session_id


@app.after_request
def _persist_data_session_cookie(resp):
    sid = getattr(g, "new_data_session", None)
    if sid:
        _set_data_session_cookie(resp, sid)
    return resp


def serialize_backtest_result(result: BacktestResult, metrics, initial_capital: float) -> dict:
    """Shared JSON serializer for classic and DSL backtests."""
    equity_data = result.equity_curve[['date', 'equity']].copy()
    equity_data['date'] = equity_data['date'].astype(str)
    equity_records = equity_data.to_dict('records')

    analyzer = PerformanceAnalyzer()
    drawdown_data = analyzer.get_drawdown_series(result.equity_curve)
    drawdown_data['date'] = drawdown_data['date'].astype(str)
    drawdown_records = drawdown_data.to_dict('records')

    trades_data = [
        {
            'entry_date': str(t.entry_date),
            'entry_price': round(t.entry_price, 2),
            'exit_date': str(t.exit_date),
            'exit_price': round(t.exit_price, 2),
            'side': t.side,
            'pnl': round(t.pnl, 2),
            'pnl_percent': round(t.pnl_percent, 2),
            'duration_days': t.duration_days
        }
        for t in result.trades
    ]

    signals_df = result.signals_df[['date', 'close', 'signal']].copy()
    signals_df['date'] = signals_df['date'].apply(lambda x: x.timestamp())
    buy_signals = signals_df[signals_df['signal'] == 1][['date', 'close']].to_dict('records')
    sell_signals = signals_df[signals_df['signal'] == -1][['date', 'close']].to_dict('records')

    indicators = {}
    target_columns = ['fast_ma', 'slow_ma', 'rsi', 'bb_upper', 'bb_middle', 'bb_lower', 'vwap', 'adx']
    for col in target_columns:
        if col in result.signals_df.columns:
            indicators[col] = result.signals_df[col].tolist()

    response_data = {
        'success': True,
        'strategy': {
            'name': result.strategy_name,
            'params': result.strategy_params
        },
        'metrics': metrics_to_dict(metrics),
        'equity_curve': equity_records,
        'drawdown': drawdown_records,
        'trades': trades_data,
        'signals': {
            'buy': buy_signals,
            'sell': sell_signals
        },
        'indicators': indicators,
        'price_data': result.signals_df['close'].tolist(),
        'ohlc': [
            {
                'time': row['date'].timestamp(),
                'open': row['open'],
                'high': row['high'],
                'low': row['low'],
                'close': row['close']
            }
            for _, row in result.signals_df.iterrows()
        ],
        'dates': [d.timestamp() for d in result.signals_df['date']],
        'summary': {
            'initial_capital': initial_capital,
            'final_value': round(result.final_value, 2),
            'total_return': round(result.total_return, 2),
            'total_return_pct': round(result.total_return_pct, 2)
        }
    }
    if "fill" in result.strategy_params:
        response_data.update(
            fill=result.strategy_params["fill"], warnings=result.strategy_params["warnings"],
            fills=result.fills, pending_intent=result.pending_intent,
            position=asdict(result.position) if result.position else None,
        )
        for action, signal in (("short", -2), ("cover", 2)):
            response_data["signals"][action] = signals_df.loc[
                signals_df.signal == signal, ["date", "close"]
            ].to_dict("records")
    return json_safe(response_data)


# Register platform blueprint (auth, NL, DSL, paper, library).
# Do not silently drop auth on publish hosts — surface import errors.
from .platform.routes import platform_bp

app.register_blueprint(platform_bp)


def _cap_rows(df: pd.DataFrame) -> pd.DataFrame:
    if len(df) > MAX_BACKTEST_ROWS:
        return df.iloc[-MAX_BACKTEST_ROWS:].reset_index(drop=True)
    return df


def get_dataset_timeframe() -> Optional[str]:
    """Timeframe stored with the active CSV/sample dataset, if any."""
    key = _ensure_scoped_session() if has_request_context() else _data_scope_key()
    if key in _uploaded_path_by_key:
        return _dataset_timeframe_by_key.get(key)
    get_data()
    if key in _dataset_timeframe_by_key:
        return _dataset_timeframe_by_key.get(key)
    return _builtin_dataset_timeframe


def set_dataset_timeframe(timeframe: Optional[str]) -> None:
    """Record the explicit timeframe that belongs to the active dataset."""
    key = _ensure_scoped_session() if has_request_context() else _data_scope_key()
    if timeframe:
        _dataset_timeframe_by_key[key] = str(timeframe).strip().lower()
    else:
        _dataset_timeframe_by_key.pop(key, None)


def get_data():
    """Load and cache market data, scoped per user / anonymous session."""
    global _default_data_cache, _builtin_dataset_timeframe

    key = _ensure_scoped_session() if has_request_context() else _data_scope_key()
    if key in _data_cache_by_key and _data_cache_by_key[key] is not None:
        return _data_cache_by_key[key]

    project_root = Path(__file__).parent.parent
    loader = DataLoader(str(project_root))

    uploaded = _uploaded_path_by_key.get(key)
    if uploaded and os.path.exists(uploaded):
        try:
            df = _cap_rows(loader.load_csv(uploaded))
            loader.validate_ohlcv(df)
            _data_cache_by_key[key] = df
            sidecar = Path(uploaded).parent / "data.timeframe"
            if sidecar.exists() and key not in _dataset_timeframe_by_key:
                stored = sidecar.read_text().strip().lower()
                if stored:
                    _dataset_timeframe_by_key[key] = stored
            return df
        except Exception as e:
            print(f"Error loading uploaded file for {key}: {e}")
            _data_cache_by_key.pop(key, None)

    # Shared built-in market data (not user uploads)
    if _default_data_cache is not None:
        _data_cache_by_key[key] = _default_data_cache
        return _default_data_cache

    zip_files = list(project_root.glob("*.zip"))
    excel_files = list(project_root.glob("*.xlsx"))
    csv_files = [p for p in project_root.glob("*.csv") if p.name != "reproduce_issue.csv"]

    try:
        if excel_files:
            _default_data_cache = loader.load_excel(str(excel_files[0]))
            print(f"Loaded data from {excel_files[0].name}")
            _builtin_dataset_timeframe = None
        elif zip_files:
            _default_data_cache = loader.load_from_zip(str(zip_files[0]))
            print(f"Loaded data from {zip_files[0].name}")
            _builtin_dataset_timeframe = None
        elif csv_files:
            _default_data_cache = loader.load_csv(str(csv_files[0]))
            print(f"Loaded data from {csv_files[0].name}")
            sidecar = csv_files[0].with_suffix(csv_files[0].suffix + ".timeframe")
            _builtin_dataset_timeframe = sidecar.read_text().strip().lower() if sidecar.exists() else None
        else:
            print("No data files found, using synthetic sample data")
            _default_data_cache = load_sample_data()
            # Generator emits business-day bars; that provenance is stored, not inferred.
            _builtin_dataset_timeframe = "1d"

        loader.validate_ohlcv(_default_data_cache)
        _default_data_cache = _cap_rows(_default_data_cache)
    except Exception as e:
        print(f"Error loading data: {e}")
        print("Falling back to sample data")
        _default_data_cache = _cap_rows(load_sample_data())
        _builtin_dataset_timeframe = "1d"

    _data_cache_by_key[key] = _default_data_cache
    return _default_data_cache


_STATIC_ALLOWED_EXT = {".html", ".js", ".css", ".ico", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".map", ".woff", ".woff2"}


@app.route('/')
def serve_frontend():
    """Serve the frontend HTML."""
    return send_from_directory(app.static_folder, 'index.html')


@app.route('/<path:path>')
def serve_static(path):
    """Serve frontend assets only — never project data/uploads or API-shaped paths."""
    normalized = path.replace("\\", "/").lstrip("/")
    if (
        not normalized
        or ".." in normalized.split("/")
        or normalized.startswith(("api/", "uploads/", "data/", "src/", ".git/"))
    ):
        return jsonify({"success": False, "error": "Not found"}), 404
    suffix = Path(normalized).suffix.lower()
    if suffix and suffix not in _STATIC_ALLOWED_EXT:
        return jsonify({"success": False, "error": "Not found"}), 404
    try:
        return send_from_directory(app.static_folder, normalized)
    except Exception:
        return jsonify({"success": False, "error": "Not found"}), 404


@app.route('/api/health')
def health_check():
    """Health check endpoint."""
    return jsonify({'status': 'ok', 'message': 'Algo Trading API is running'})


@app.route('/api/upload', methods=['POST'])
def api_upload_file():
    """Handle CSV file upload (scoped per user or anonymous data session)."""
    from .platform.rate_limit import UPLOAD_LIMITER, client_key

    if not UPLOAD_LIMITER.allow(f"upload:{client_key()}"):
        return jsonify({"success": False, "error": "Too many uploads; try again shortly."}), 429

    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file part"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"success": False, "error": "No selected file"}), 400

    if not (file and file.filename.lower().endswith(".csv")):
        return jsonify({"success": False, "error": "Invalid file type. Please upload a CSV."}), 400

    key = _ensure_scoped_session()

    try:
        from .platform.paths import project_root

        root = project_root()
        # Opaque dir under OS temp — never under the shipped project tree.
        uploads_dir = _opaque_upload_dir(key)
        filepath = uploads_dir / "data.csv"
        file.save(str(filepath))

        loader = DataLoader(str(root))
        df = loader.load_csv(str(filepath))
        loader.validate_ohlcv(df)
        if len(df) > MAX_BACKTEST_ROWS:
            df = _cap_rows(df)
            df.to_csv(filepath, index=False)

        raw_tf = (request.form.get("timeframe") or request.args.get("timeframe") or "").strip()
        stored_tf = raw_tf.lower() or None
        if stored_tf:
            from .platform.sizing import normalize_timeframe, resolve_cadence

            stored_tf = normalize_timeframe(stored_tf)
            if resolve_cadence(None, stored_tf) == "unknown":
                return jsonify({"success": False, "error": f"Unrecognized dataset timeframe {raw_tf}."}), 400
        _uploaded_path_by_key[key] = str(filepath)
        _data_cache_by_key[key] = df
        if stored_tf:
            _dataset_timeframe_by_key[key] = stored_tf
            (filepath.parent / "data.timeframe").write_text(stored_tf)
        else:
            _dataset_timeframe_by_key.pop(key, None)
            sidecar = filepath.parent / "data.timeframe"
            if sidecar.exists():
                sidecar.unlink()

        payload = {
            "success": True,
            "message": "File uploaded successfully",
            "data_info": {
                "filename": os.path.basename(file.filename),
                "rows": len(df),
                "start_date": str(df["date"].min()),
                "end_date": str(df["date"].max()),
                "scoped": True,
            },
        }
        return jsonify(payload)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/run-backtest', methods=['POST', 'GET'])
def api_run_backtest():
    """
    Run a backtest with given parameters.
    
    Query/Body params:
        strategy: Strategy name (ma_crossover, rsi, ma_rsi, bollinger)
        fast_period: Fast MA period (default: 10)
        slow_period: Slow MA period (default: 50)
        rsi_period: RSI period (default: 14)
        rsi_oversold: RSI oversold level (default: 30)
        rsi_overbought: RSI overbought level (default: 70)
        initial_capital: Starting capital (default: 100000)
        commission: Commission rate (default: 0.001)
    """
    from .platform.rate_limit import BACKTEST_LIMITER, client_key

    scope = _ensure_scoped_session()
    if not BACKTEST_LIMITER.allow(f"bt:{scope}:{client_key()}"):
        return jsonify({"success": False, "error": "Too many backtests; try again shortly."}), 429

    try:
        if request.method == "POST":
            params = request.json or {}
        else:
            params = request.args

        strategy_name = params.get("strategy", "ma_rsi")
        fast_period = int(params.get("fast_period", 10))
        slow_period = int(params.get("slow_period", 50))
        rsi_period = int(params.get("rsi_period", 14))
        rsi_oversold = int(params.get("rsi_oversold", 30))
        rsi_overbought = int(params.get("rsi_overbought", 70))
        adx_period = int(params.get("adx_period", 14))
        adx_threshold = int(params.get("adx_threshold", 25))
        signal_period = int(params.get("signal_period", 9))
        std_dev = float(params.get("std_dev", 2.0))
        initial_capital = float(params.get("initial_capital", 100000))
        commission = float(params.get("commission", 0.001))

        df = get_data()

        loader = DataLoader()
        timeframe = loader.detect_timeframe(df)
        print(f"Detected timeframe for API request: {timeframe}")

        if strategy_name == "ma_rsi":
            strategy = MACrossoverRSIStrategy(
                fast_period=fast_period,
                slow_period=slow_period,
                rsi_period=rsi_period,
                rsi_oversold=rsi_oversold,
                rsi_overbought=rsi_overbought,
                data_timeframe=timeframe,
            )
        else:
            strategy_params = {
                "fast_period": fast_period,
                "slow_period": slow_period,
                "rsi_period": rsi_period,
                "oversold": rsi_oversold,
                "overbought": rsi_overbought,
                "adx_period": adx_period,
                "adx_threshold": adx_threshold,
                "fast": fast_period,
                "slow": slow_period,
                "signal": signal_period,
                "period": fast_period,
                "std_dev": std_dev,
                "data_timeframe": timeframe,
            }
            strategy = get_strategy(strategy_name, **strategy_params)

        result = run_backtest(
            df=df,
            strategy=strategy,
            initial_capital=initial_capital,
            commission=commission,
        )

        metrics = calculate_metrics(result)
        response_data = serialize_backtest_result(result, metrics, initial_capital)
        _last_backtest_by_key[scope] = response_data
        return jsonify(response_data)

    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 400


@app.route('/api/strategies')
def api_get_strategies():
    """Get available trading strategies (classic + pointer to DSL library)."""
    strategies = [
        {
            'id': 'high_sharpe',
            'name': 'High-Sharpe Trend',
            'description': 'EMA trend + RSI momentum filter targeting higher Sharpe.'
        },
        {
            'id': 'ma_crossover',
            'name': 'MA Crossover',
            'description': 'Buy when fast MA crosses above slow MA, sell on cross below.'
        },
        {
            'id': 'rsi',
            'name': 'RSI',
            'description': 'Buy when RSI exits oversold, sell when RSI exits overbought.'
        },
        {
            'id': 'ma_rsi',
            'name': 'MA Crossover + RSI',
            'description': 'Combined strategy using MA crossover with RSI confirmation.'
        },
        {
            'id': 'bollinger',
            'name': 'Bollinger Bands',
            'description': 'Mean reversion strategy using Bollinger Bands.'
        },
        {
            'id': 'bollinger_rsi',
            'name': 'Bollinger + RSI',
            'description': 'Bollinger touch confirmed by RSI extremes.'
        },
        {
            'id': 'macd',
            'name': 'MACD',
            'description': 'MACD line / signal line crossover.'
        },
        {
            'id': 'vwap',
            'name': 'VWAP',
            'description': 'Price crosses relative to VWAP.'
        },
        {
            'id': 'dynamic_regime',
            'name': 'Dynamic Regime (ADX)',
            'description': 'Switches between Trend (MACD) and Range (RSI) using ADX.'
        },
    ]
    return jsonify({
        'strategies': strategies,
        'dsl_library': '/api/library',
        'nl_compile': '/api/strategies/compile-nl',
    })


@app.route('/api/data-info')
def api_data_info():
    """Get information about loaded data."""
    df = get_data()
    
    return jsonify({
        'rows': len(df),
        'start_date': str(df['date'].min()),
        'end_date': str(df['date'].max()),
        'columns': list(df.columns),
        'has_volume': 'volume' in df.columns
    })


@app.route('/api/chart-data')
def api_chart_data():
    """Get data for the detailed chart (scoped to this visitor's session)."""
    scope = _ensure_scoped_session()
    payload = _last_backtest_by_key.get(scope)
    if payload is None:
        return jsonify({"success": False, "error": "No backtest run yet"}), 404
    return jsonify(payload)


def run_server(host: str = "0.0.0.0", port: int = 5000, debug: Optional[bool] = None):
    """Run the Flask server. Debug defaults off unless FLASK_DEBUG=1 / --debug."""
    if debug is None:
        debug = os.environ.get("FLASK_DEBUG", "").strip() in ("1", "true", "True", "yes")
    print(f"\n{'='*50}")
    print("  Algorithmic Trading Backtester")
    print(f"{'='*50}")
    print(f"\n  Server running at: http://localhost:{port}")
    print(f"  API docs: http://localhost:{port}/api/health")
    print(f"  Debug: {debug}")
    print("\n  Press Ctrl+C to stop\n")

    app.run(host=host, port=port, debug=debug)


if __name__ == '__main__':
    run_server()
