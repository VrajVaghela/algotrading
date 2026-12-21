"""
Backtesting Engine Module
Simulates trading strategies on historical data.
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime

from .strategy import BaseStrategy, Signal


@dataclass
class Trade:
    """Represents a single completed trade."""
    entry_date: datetime
    entry_price: float
    exit_date: datetime
    exit_price: float
    shares: float
    side: str  # 'LONG' or 'SHORT'
    pnl: float = 0.0
    pnl_percent: float = 0.0
    duration_days: int = 0
    
    def __post_init__(self):
        """Calculate PnL after initialization."""
        if self.side == 'LONG':
            self.pnl = (self.exit_price - self.entry_price) * self.shares
            self.pnl_percent = ((self.exit_price / self.entry_price) - 1) * 100
        else:  # SHORT
            self.pnl = (self.entry_price - self.exit_price) * self.shares
            self.pnl_percent = (1 - self.exit_price / self.entry_price) * 100
        
        self.duration_days = (self.exit_date - self.entry_date).days


@dataclass
class Position:
    """Represents an open position."""
    entry_date: datetime
    entry_price: float
    shares: float
    side: str  # 'LONG' or 'SHORT'
    stop_price: Optional[float] = None
    take_price: Optional[float] = None


@dataclass
class BacktestResult:
    """Contains all results from a backtest run."""
    initial_capital: float
    final_value: float
    total_return: float
    total_return_pct: float
    trades: List[Trade]
    equity_curve: pd.DataFrame
    signals_df: pd.DataFrame
    strategy_name: str
    strategy_params: Dict[str, Any]
    fills: List[dict] = field(default_factory=list)
    pending_intent: Optional[dict] = None
    position: Optional[Position] = None


class BacktestEngine:
    """
    Event-driven backtesting engine.
    
    Simulates trading strategy on historical data with realistic
    position management, costs, and slippage.
    """
    
    def __init__(self,
                 initial_capital: float = 100000,
                 commission: float = 0.001,  # 0.1% per trade
                 slippage: float = 0.0005,   # 0.05% slippage
                 position_size: float = 0.95, # Use 95% of capital
                 allow_short: bool = False,
                 stop_loss_pct: Optional[float] = None,
                 take_profit_pct: Optional[float] = None,
                 max_drawdown_pct: Optional[float] = None,
                 share_sizer=None,
                 stop_distance_fn=None,
                 half_spread: float = 0.0):
        """
        Initialize backtesting engine.
        
        Args:
            initial_capital: Starting portfolio value
            commission: Commission per trade as decimal
            slippage: Slippage per trade as decimal
            position_size: Fraction of capital to use per trade
            allow_short: Allow short selling
            stop_loss_pct: Close long if adverse move >= this % from entry
            take_profit_pct: Close long if favorable move >= this % from entry
            max_drawdown_pct: Flatten and halt new entries if equity DD from peak >= this %
            share_sizer: Optional (equity, price, bar_iloc) -> shares for dynamic sizing
            stop_distance_fn: Optional (price, bar_iloc) -> stop distance in price units
            half_spread: Half bid-ask spread as a fraction of price, paid each fill
        """
        self.initial_capital = initial_capital
        self.commission = commission
        self.cost_ledger = None
        self.slippage = slippage
        self.position_size = position_size
        self.allow_short = allow_short
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.max_drawdown_pct = max_drawdown_pct
        self.share_sizer = share_sizer
        self.stop_distance_fn = stop_distance_fn
        self.half_spread = max(0.0, float(half_spread or 0.0))
        
        # State
        self.cash = initial_capital
        self.position: Optional[Position] = None
        self.trades: List[Trade] = []
        self.equity_history: List[Dict] = []
        self.halted = False
        self.peak_equity = initial_capital
        self._bar_iloc = 0

    def _fill_impact(self) -> float:
        return max(0.0, float(self.slippage)) + max(0.0, float(self.half_spread))

    @property
    def commission_rate(self):
        return self.commission if self.cost_ledger is None else 0.

    def apply_bar_risk(self, date: datetime, close: float) -> float:
        """Apply max-DD kill-switch and per-position stop / take-profit. Returns DD %."""
        dd_pct, reason = self.risk_decision(close)
        if reason:
            self._close_position(date, close)
        return dd_pct

    def risk_decision(self, close: float) -> tuple:
        """Update the close watermark and decide, without executing an exit."""
        current_equity = self._calculate_equity(close)
        self.peak_equity = max(self.peak_equity, current_equity)
        dd_pct = 0.0
        if self.peak_equity > 0:
            dd_pct = (self.peak_equity - current_equity) / self.peak_equity * 100.0

        if (
            self.max_drawdown_pct is not None
            and dd_pct >= self.max_drawdown_pct
            and not self.halted
        ):
            self.halted = True
            return dd_pct, "MAX_DD"

        if self.position is not None and not self.halted:
            hit_stop = False
            hit_tp = False
            if self.position.stop_price is not None:
                if self.position.side == 'LONG' and close <= self.position.stop_price:
                    hit_stop = True
                elif self.position.side == 'SHORT' and close >= self.position.stop_price:
                    hit_stop = True
            elif self.stop_loss_pct is not None:
                entry = self.position.entry_price
                if self.position.side == 'LONG':
                    adverse = (entry - close) / entry * 100.0
                else:
                    adverse = (close - entry) / entry * 100.0
                hit_stop = adverse >= self.stop_loss_pct

            if self.position.take_price is not None:
                if self.position.side == 'LONG' and close >= self.position.take_price:
                    hit_tp = True
                elif self.position.side == 'SHORT' and close <= self.position.take_price:
                    hit_tp = True
            elif self.take_profit_pct is not None:
                entry = self.position.entry_price
                if self.position.side == 'LONG':
                    favorable = (close - entry) / entry * 100.0
                else:
                    favorable = (entry - close) / entry * 100.0
                hit_tp = favorable >= self.take_profit_pct

            if hit_stop or hit_tp:
                return dd_pct, "STOP" if hit_stop else "TAKE_PROFIT"
        return dd_pct, None
    
    def run(self, df: pd.DataFrame, strategy: BaseStrategy, *, warmup=0, liquidate=False) -> BacktestResult:
        """
        Run backtest on historical data.
        
        Args:
            df: DataFrame with OHLCV data
            strategy: Trading strategy instance
            
        Returns:
            BacktestResult with all metrics and data
        """
        # Reset state
        self.cash = self.initial_capital
        self.position = None
        self.trades = []
        self.equity_history = []
        self.halted = False
        self.peak_equity = self.initial_capital
        self.cost_ledger = None
        
        # A DSL decision needs the actual book. Classic strategies retain their
        # existing signal-vector interpretation and end liquidation.
        replay = strategy.prepare_replay(self, df) if hasattr(strategy, "prepare_replay") else None
        if replay is not None:
            # Warm indicator/sizing arrays on the prefix, never the test book.
            for i in range(warmup, len(df)):
                self.equity_history.append(replay.step(i))
            signals_df = replay.data.iloc[warmup:]
            if liquidate:
                replay.finish_fold()
                self.equity_history[-1].update(equity=self.cash, cash=self.cash,
                                               position_value=0., pending_intent=None)
                if "shares" in self.equity_history[-1]:
                    self.equity_history[-1]["shares"] = 0
        else:
            signals_df = strategy.generate_signals(df.copy())
            self._run_classic(signals_df)

        if self.position is not None and replay is not None and replay.legacy:
            replay.finish_legacy()
        elif self.position is not None and replay is None:
            last_row = signals_df.iloc[-1]
            close_px = last_row['close']
            if 'tradable' in signals_df:
                eligible = signals_df.loc[signals_df['tradable'].fillna(False).astype(bool)]
                if not eligible.empty:
                    last_row = eligible.iloc[-1]
                    close_px = last_row['close']
            self._close_position(last_row['date'], close_px)
        equity_df = pd.DataFrame(self.equity_history)
        mark = signals_df.close.iloc[-1]
        if self.equity_history:
            mark = self.equity_history[-1].get('mark', self.equity_history[-1].get('close', mark))
        final_value = self.cash if self.position is None else self._calculate_equity(mark)
        total_return = final_value - self.initial_capital
        total_return_pct = (total_return / self.initial_capital) * 100
        params = dict(strategy.get_params() or {})
        if replay is not None:
            params.update(fill=replay.timing, warnings=replay.warnings)
        if self.cost_ledger is not None:
            params["cost_schedule"] = self.cost_ledger.schedule
        params['risk'] = {
            'stop_loss_pct': self.stop_loss_pct,
            'take_profit_pct': self.take_profit_pct,
            'max_drawdown_pct': self.max_drawdown_pct,
            'halted': self.halted,
            'dynamic_sizing': self.share_sizer is not None,
            'half_spread': self.half_spread,
        }
        return BacktestResult(
            initial_capital=self.initial_capital, final_value=final_value,
            total_return=total_return, total_return_pct=total_return_pct,
            trades=self.trades, equity_curve=equity_df, signals_df=signals_df,
            strategy_name=strategy.name, strategy_params=params,
            fills=replay.fills if replay else [], pending_intent=replay.pending if replay else None,
            position=self.position,
        )

    def _run_classic(self, signals_df):
        
        # Iterate through each bar
        last_mark = None
        last_dd = 0.0
        for bar_i, (idx, row) in enumerate(signals_df.iterrows()):
            self._bar_iloc = bar_i
            date = row['date']
            observed = row['close']
            signal = row['signal']
            tradable = True if 'tradable' not in row or pd.isna(row.get('tradable')) else bool(row['tradable'])
            # Keep the observed print for audit. A quarantined bar must not
            # mark, stop, or fill the ledger; the next clean bar can resume.
            if tradable:
                last_mark = observed
                last_dd = self.apply_bar_risk(date, observed)
                if not self.halted:
                    if signal == Signal.BUY.value:
                        if self.position is None:
                            self._open_position(date, observed, 'LONG')
                        elif self.position.side == 'SHORT':
                            self._close_position(date, observed)
                            self._open_position(date, observed, 'LONG')
                    elif signal == Signal.SELL.value:
                        if self.position is not None and self.position.side == 'LONG':
                            self._close_position(date, observed)
                        elif self.position is None and self.allow_short:
                            self._open_position(date, observed, 'SHORT')
            mark = last_mark if last_mark is not None else observed
            equity = self._calculate_equity(mark) if last_mark is not None else self.cash
            self.equity_history.append({
                'date': date,
                'equity': equity,
                'cash': self.cash,
                'position_value': equity - self.cash,
                'close': observed,
                'mark': mark,
                'halted': self.halted,
                'drawdown_pct': last_dd,
            })
        
    def _stops_for_entry(self, price: float, fill: float, side: str, frozen=None) -> tuple:
        stop_price = None
        take_price = None
        distance = None
        if frozen is not None:
            distance = frozen.get("stop_distance")
        elif self.stop_distance_fn is not None:
            distance = self.stop_distance_fn(price, self._bar_iloc)
        if distance is not None and distance > 0:
            if side == 'LONG':
                stop_price = fill - float(distance)
            else:
                stop_price = fill + float(distance)
        elif self.stop_loss_pct is not None and self.stop_loss_pct > 0:
            if side == 'LONG':
                stop_price = fill * (1.0 - float(self.stop_loss_pct) / 100.0)
            else:
                stop_price = fill * (1.0 + float(self.stop_loss_pct) / 100.0)
        if self.take_profit_pct is not None and self.take_profit_pct > 0:
            if side == 'LONG':
                take_price = fill * (1.0 + float(self.take_profit_pct) / 100.0)
            else:
                take_price = fill * (1.0 - float(self.take_profit_pct) / 100.0)
        return stop_price, take_price
    
    def _open_position(self, date: datetime, price: float, side: str, *, frozen=None) -> bool:
        """Open a new position. Returns True if a fill occurred."""
        impact = self._fill_impact()
        if side == 'LONG':
            entry_price = price * (1 + impact)
        else:
            entry_price = price * (1 - impact)

        equity = self._calculate_equity(price)
        if frozen is not None or self.share_sizer is not None:
            shares = (float(frozen["quantity"]) if frozen is not None else
                      float(self.share_sizer(equity, price, self._bar_iloc)))
            shares = max(0.0, shares)
            if entry_price <= 0:
                return False
            if side == 'LONG' or frozen is not None:
                max_affordable = self.cash / (entry_price * (1 + self.commission_rate))
                shares = min(shares, max_affordable)
            if shares <= 0:
                return False
            if self.cost_ledger is not None:
                shares = self.cost_ledger.affordable(self.cash, entry_price, shares,
                                                     "BUY" if side == "LONG" else "SELL")
                if shares <= 0:
                    return False
            commission_cost = shares * entry_price * self.commission_rate
            if side == 'LONG':
                self.cash -= shares * entry_price + commission_cost
            else:
                # Short sale credits notional, pays commission on sale notional
                self.cash += shares * entry_price - commission_cost
        else:
            available_capital = self.cash * self.position_size
            commission_cost = available_capital * self.commission_rate
            capital_for_shares = available_capital - commission_cost
            shares = capital_for_shares / entry_price if entry_price > 0 else 0.0
            if shares <= 0:
                return False
            if side == 'LONG':
                self.cash -= shares * entry_price + commission_cost
            else:
                self.cash += shares * entry_price - commission_cost

        stop_price, take_price = self._stops_for_entry(price, entry_price, side, frozen)
        self.position = Position(
            entry_date=date,
            entry_price=entry_price,
            shares=shares,
            side=side,
            stop_price=stop_price,
            take_price=take_price,
        )
        return True
    
    def _close_position(self, date: datetime, price: float):
        """Close current position."""
        if self.position is None:
            return
        
        impact = self._fill_impact()
        if self.position.side == 'LONG':
            exit_price = price * (1 - impact)
            proceeds = self.position.shares * exit_price
            commission_cost = proceeds * self.commission_rate
            self.cash += proceeds - commission_cost
        else:
            # Cover at the ask; commission on cover notional, not residual collateral
            exit_price = price * (1 + impact)
            cover_notional = self.position.shares * exit_price
            commission_cost = cover_notional * self.commission_rate
            self.cash -= cover_notional + commission_cost
        
        trade = Trade(
            entry_date=self.position.entry_date,
            entry_price=self.position.entry_price,
            exit_date=date,
            exit_price=exit_price,
            shares=self.position.shares,
            side=self.position.side
        )
        self.trades.append(trade)
        self.position = None
    
    def _calculate_equity(self, current_price: float) -> float:
        """Calculate current total equity."""
        equity = self.cash
        
        if self.position is not None:
            if self.position.side == 'LONG':
                equity += self.position.shares * current_price
            else:
                # Short: cash already includes sale proceeds; liability is cover cost
                equity -= self.position.shares * current_price
        
        return equity


def run_backtest(df: pd.DataFrame,
                 strategy: BaseStrategy,
                 initial_capital: float = 100000,
                 commission: float = 0.001,
                 slippage: float = 0.0005,
                 position_size: float = 0.95,
                 allow_short: bool = False,
                 stop_loss_pct: Optional[float] = None,
                 take_profit_pct: Optional[float] = None,
                 max_drawdown_pct: Optional[float] = None,
                 half_spread: float = 0.0,
                 risk=None, *, warmup=0, liquidate=False) -> BacktestResult:
    """
    Convenience function to run a backtest.
    
    Args:
        df: OHLCV DataFrame
        strategy: Trading strategy
        initial_capital: Starting capital
        commission: Commission rate
        slippage: Slippage rate
        half_spread: Half bid-ask spread fraction applied on each fill
        risk: Optional RiskConfig-like object with stop/TP/DD/sizing fields
        
    Returns:
        BacktestResult
    """
    share_sizer = None
    stop_distance_fn = None
    if risk is not None:
        position_size = getattr(risk, 'position_size', position_size)
        allow_short = getattr(risk, 'allow_short', allow_short)
        stop_loss_pct = getattr(risk, 'stop_loss_pct', stop_loss_pct)
        take_profit_pct = getattr(risk, 'take_profit_pct', take_profit_pct)
        max_drawdown_pct = getattr(risk, 'max_drawdown_pct', max_drawdown_pct)
        half_spread = getattr(risk, 'half_spread', half_spread) or half_spread
        if hasattr(risk, 'execution_hooks'):
            share_sizer, stop_distance_fn = risk.execution_hooks(df)
        elif hasattr(risk, 'share_sizer'):
            share_sizer = risk.share_sizer(df)
            if hasattr(risk, 'stop_distance_fn'):
                stop_distance_fn = risk.stop_distance_fn(df)
        else:
            share_sizer = getattr(risk, 'share_sizer_fn', None)

    engine = BacktestEngine(
        initial_capital=initial_capital,
        commission=commission,
        slippage=slippage,
        position_size=position_size,
        allow_short=allow_short,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
        max_drawdown_pct=max_drawdown_pct,
        share_sizer=share_sizer,
        stop_distance_fn=stop_distance_fn,
        half_spread=half_spread,
    )
    return engine.run(df, strategy, warmup=warmup, liquidate=liquidate)
