import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from math import floor
from time import sleep
from threading import Lock
from zoneinfo import ZoneInfo
from urllib.parse import quote

from sqlalchemy import func, select

from .core import SessionLocal, settings
from .dataset_model import dataset_model_service
from .llm_research import ollama_research
from .llm_advisor import ollama_advisor
from .learning_worker import learning_worker
from .live_learning import live_learning_service
from .market_research import build_market_research
from .neural_model import neural_model_service
from .notifications import push_notification_service
from .models import AuditLog, Trade
from .paper_costs import estimate_paper_costs
from .research_engine import research_engine
from .pattern_references import pattern_reference_service
from .strategy import ARMS, adaptive_learner, evaluate_ema_liquidity_scalp, evaluate_mtf_continuation, evaluate_signal, market_context, select_option
from .multi_index import assess_index_candidate, build_multi_index_selection
from .risk import calculate_option_premium_stop_distance, calculate_profit_protecting_trailing_stop, calculate_scalp_target_distance, calculate_underlying_stop_distance

IST = ZoneInfo(settings.timezone)


@dataclass
class RuntimeState:
    mode: str = settings.trading_mode
    killed: bool = False
    automation_running: bool = False
    position_monitor_running: bool = False
    last_cycle_at: str | None = None
    last_cycle_completed_at: str | None = None
    next_scan_at: str | None = None
    last_position_update_at: str | None = None
    last_premarket_date: str | None = None
    last_premarket_learning_date: str | None = None
    last_postmarket_learning_date: str | None = None
    market_research: dict | None = None
    last_decision: dict | None = None
    market_freshness: dict | None = None
    last_manual_do_trade: dict | None = None
    last_error: str | None = None


class TradingEngine:
    def __init__(self):
        self.state = RuntimeState()
        self._position_lock = Lock()

    def _audit(self, event: str, detail: str | dict) -> None:
        payload = detail if isinstance(detail, str) else json.dumps(detail, default=str)
        with SessionLocal() as db:
            db.add(AuditLog(event=event, detail=payload))
            db.commit()

    def _mark_signal_block(
        self,
        live_observations: list[dict],
        best: dict | None,
        *,
        stage: str,
        reason: str,
        details: dict | None = None,
    ) -> dict:
        gate = {"status": "BLOCKED", "stage": stage, "reason": reason, "details": details or {}}
        if not best:
            return gate
        matched = next(
            (
                row for row in live_observations
                if row.get("instrument") == best.get("index")
                and row.get("action") == best.get("action")
            ),
            None,
        )
        if matched and matched.get("id"):
            live_learning_service.mark_execution_block(
                int(matched["id"]),
                stage=stage,
                reason=reason,
                details=details or {},
            )
        return gate

    def record_manual_do_trade_rejection(self, reason: str) -> None:
        payload = {
            "at": datetime.now(IST).isoformat(),
            "status": "REFUSED",
            "reason": str(reason),
        }
        self.state.last_manual_do_trade = payload
        self._audit("trade.manual_do_trade_refused", payload)

    def set_mode(self, mode: str) -> None:
        if mode == "LIVE":
            raise ValueError("LIVE mode is intentionally unavailable")
        if self.state.killed and mode not in {"KILLED", "OFF"}:
            raise ValueError("Kill switch is active; reset it first")
        self.state.mode = mode
        self._audit("mode.changed", {"mode": mode})

    def kill_switch(self, reason: str) -> None:
        self.state.killed = True
        self.state.mode = "KILLED"
        self._audit("risk.kill_switch", {"reason": reason})

    def reset_kill_switch(self) -> None:
        self.state.killed = False
        self.state.mode = "OFF"
        self._audit("risk.kill_switch_reset", {"mode": "OFF"})

    def _as_ist(self, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(IST)

    @staticmethod
    def _meta(trade: Trade) -> dict:
        try:
            return json.loads(trade.reason or "{}")
        except json.JSONDecodeError:
            return {"note": trade.reason}

    def _closed_rows(self, db) -> list[Trade]:
        return list(db.execute(
            select(Trade).where(
                Trade.status != "OPEN",
                Trade.status != "INVALID_CONTRACT",
            ).order_by(Trade.id.asc())
        ).scalars().all())

    def _open_rows(self, db) -> list[Trade]:
        return list(db.execute(select(Trade).where(Trade.status == "OPEN").order_by(Trade.id.asc())).scalars().all())

    def _invalid_rows(self, db) -> list[Trade]:
        return list(db.execute(
            select(Trade).where(Trade.status == "INVALID_CONTRACT").order_by(Trade.id.asc())
        ).scalars().all())


    def _today_count(self, db) -> int:
        today = datetime.now(IST).date()
        rows = db.execute(select(Trade).where(Trade.status != "INVALID_CONTRACT")).scalars().all()
        return sum(
            1
            for t in rows
            if self._as_ist(t.opened_at) and self._as_ist(t.opened_at).date() == today
        )

    def _open_count(self, db) -> int:
        return db.scalar(select(func.count()).select_from(Trade).where(Trade.status == "OPEN")) or 0

    def _period_pnl(self, db, period: str) -> float:
        now = datetime.now(IST)
        values = []
        for trade in self._closed_rows(db):
            closed = self._as_ist(trade.closed_at)
            if not closed:
                continue
            if period == "day" and closed.date() == now.date():
                values.append(trade.pnl)
            elif period == "week" and closed.isocalendar()[:2] == now.isocalendar()[:2]:
                values.append(trade.pnl)
            elif period == "month" and (closed.year, closed.month) == (now.year, now.month):
                values.append(trade.pnl)
        return float(sum(values))

    def _all_realized_pnl(self, db) -> float:
        return float(sum(t.pnl for t in self._closed_rows(db)))

    def _excluded_period_pnl(self, db, period: str) -> float:
        now = datetime.now(IST)
        values: list[float] = []
        for trade in self._invalid_rows(db):
            closed = self._as_ist(trade.closed_at)
            if not closed:
                continue
            if period == "day" and closed.date() == now.date():
                values.append(float(trade.pnl))
            elif period == "week" and closed.isocalendar()[:2] == now.isocalendar()[:2]:
                values.append(float(trade.pnl))
            elif period == "month" and (closed.year, closed.month) == (now.year, now.month):
                values.append(float(trade.pnl))
        return float(sum(values))

    def _excluded_count(self, db, period: str) -> int:
        now = datetime.now(IST)
        count = 0
        for trade in self._invalid_rows(db):
            closed = self._as_ist(trade.closed_at)
            if not closed:
                continue
            if period == "day" and closed.date() == now.date():
                count += 1
            elif period == "week" and closed.isocalendar()[:2] == now.isocalendar()[:2]:
                count += 1
            elif period == "month" and (closed.year, closed.month) == (now.year, now.month):
                count += 1
        return count


    def _apply_cap_ceiling(self, capital: float) -> float:
        if settings.max_deployable_capital > 0:
            return min(capital, settings.max_deployable_capital)
        return capital

    def _effective_capital(self, db) -> float:
        realized = self._all_realized_pnl(db)
        if settings.auto_compound_profits:
            equity = settings.capital + realized
        else:
            equity = settings.capital + min(realized, 0.0)
        return max(0.0, self._apply_cap_ceiling(equity))

    def _month_start_equity(self, db) -> float:
        now = datetime.now(IST)
        month_start = datetime(now.year, now.month, 1, tzinfo=IST)
        pnl_before_month = 0.0
        for trade in self._closed_rows(db):
            closed = self._as_ist(trade.closed_at)
            if closed and closed < month_start:
                pnl_before_month += trade.pnl
        if settings.auto_compound_profits:
            equity = settings.capital + pnl_before_month
        else:
            equity = settings.capital + min(pnl_before_month, 0.0)
        return max(0.0, self._apply_cap_ceiling(equity))

    def _limits(self, db) -> dict:
        capital = self._effective_capital(db)
        if settings.dynamic_risk_limits:
            return {
                "perTrade": capital * settings.risk_per_trade_pct / 100,
                "daily": min(1000.0, capital * settings.max_daily_loss_pct / 100),
                "weekly": capital * settings.max_weekly_loss_pct / 100,
                "monthly": capital * settings.max_monthly_drawdown_pct / 100,
            }
        return {
            "perTrade": settings.max_risk_per_trade,
            "daily": min(1000.0, settings.max_daily_loss),
            "weekly": settings.max_weekly_loss,
            "monthly": settings.max_monthly_drawdown,
        }

    def _monthly_target(self, db) -> dict:
        month_start_equity = self._month_start_equity(db)
        month_pnl = self._period_pnl(db, "month")
        target_amount = month_start_equity * settings.monthly_profit_target_pct / 100
        reached = bool(settings.monthly_target_lock and target_amount > 0 and month_pnl >= target_amount)
        return {
            "monthStartEquity": round(month_start_equity, 2),
            "targetPct": settings.monthly_profit_target_pct,
            "targetAmount": round(target_amount, 2),
            "monthPnl": round(month_pnl, 2),
            "remaining": round(max(0.0, target_amount - month_pnl), 2),
            "reached": reached,
        }

    def _quantity_for_risk(self, entry: float, stop: float, lot_size: int, db=None) -> int:
        owns_db = db is None
        db = db or SessionLocal()
        try:
            risk_per_unit = abs(entry - stop)
            if risk_per_unit <= 0 or lot_size <= 0:
                return 0
            capital = self._effective_capital(db)
            limits = self._limits(db)
            deployable = capital * min(90.0, max(0.0, settings.capital_usage_pct)) / 100
            risk_cap = min(limits["perTrade"], min(capital, 40000.0) * 0.01)
            lots_by_risk = floor(risk_cap / (risk_per_unit * lot_size))
            lots_by_cash = floor(deployable / (entry * lot_size))
            return max(0, min(lots_by_risk, lots_by_cash)) * lot_size
        finally:
            if owns_db:
                db.close()

    def performance_snapshot(self) -> dict:
        with SessionLocal() as db:
            rows = self._closed_rows(db)
            pnls = [float(t.pnl) for t in rows]
            wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p < 0]
            gross_win, gross_loss = sum(wins), abs(sum(losses))
            equity = settings.capital
            peak, max_dd = equity, 0.0
            for pnl in pnls:
                equity += pnl
                peak = max(peak, equity)
                max_dd = max(max_dd, peak - equity)
            return {
                "trades": len(pnls),
                "wins": len(wins),
                "losses": len(losses),
                "winRate": round(len(wins) / len(pnls) * 100, 2) if pnls else 0.0,
                "netPnl": round(sum(pnls), 2),
                "averageWin": round(gross_win / len(wins), 2) if wins else 0.0,
                "averageLoss": round(sum(losses) / len(losses), 2) if losses else 0.0,
                "expectancy": round(sum(pnls) / len(pnls), 2) if pnls else 0.0,
                "profitFactor": round(gross_win / gross_loss, 3) if gross_loss else (999.0 if gross_win else 0.0),
                "maxDrawdown": round(max_dd, 2),
            }

    def risk_snapshot(self) -> dict:
        with SessionLocal() as db:
            capital = self._effective_capital(db)
            limits = self._limits(db)
            day_pnl = self._period_pnl(db, "day")
            week_pnl = self._period_pnl(db, "week")
            month_pnl = self._period_pnl(db, "month")
            target = self._monthly_target(db)
            excluded_day_pnl = self._excluded_period_pnl(db, "day")
            excluded_month_pnl = self._excluded_period_pnl(db, "month")
            excluded_day_count = self._excluded_count(db, "day")
            excluded_month_count = self._excluded_count(db, "month")
            return {
                "configuredCapital": settings.capital,
                "effectiveCapital": round(capital, 2),
                "minimumCapital": settings.min_trading_capital,
                "capitalUsagePct": settings.capital_usage_pct,
                "paperTradeRiskPctOfDeployed": settings.paper_net_stop_pct_of_deployed,
                "paperNetTargetPctOfDeployed": settings.paper_net_target_pct_of_deployed,
                "paperNetStopPctOfDeployed": settings.paper_net_stop_pct_of_deployed,
                "paperStopBufferPoints": settings.paper_stop_buffer_points,
                "autoCompoundProfits": settings.auto_compound_profits,
                "maxDeployableCapital": settings.max_deployable_capital,
                "dynamicLimits": settings.dynamic_risk_limits,
                "riskPerTrade": round(limits["perTrade"], 2),
                "maxDailyLoss": round(limits["daily"], 2),
                "maxWeeklyLoss": round(limits["weekly"], 2),
                "maxMonthlyDrawdown": round(limits["monthly"], 2),
                "maxTradesPerDay": settings.max_trades_per_day,
                "maxConcurrentPositions": settings.max_concurrent_positions,
                "tradesToday": self._today_count(db),
                "openPositions": self._open_count(db),
                "dailyPnl": round(day_pnl, 2),
                "weeklyPnl": round(week_pnl, 2),
                "monthlyPnl": round(month_pnl, 2),
                "excludedInvalidTodayPnl": round(excluded_day_pnl, 2),
                "excludedInvalidTodayCount": excluded_day_count,
                "excludedInvalidMonthPnl": round(excluded_month_pnl, 2),
                "excludedInvalidMonthCount": excluded_month_count,
                "dailyLocked": day_pnl <= -limits["daily"],
                "weeklyLocked": week_pnl <= -limits["weekly"],
                "monthlyLossLocked": month_pnl <= -limits["monthly"],
                "monthlyTarget": target,
                "monthlyTargetLocked": target["reached"],
                "killSwitch": self.state.killed,
            }

    def _authorize(self, db) -> None:
        if self.state.mode != "PAPER":
            raise ValueError("System must be in PAPER mode")
        if self.state.killed:
            raise ValueError("Kill switch is active")
        capital = self._effective_capital(db)
        if capital < settings.min_trading_capital:
            raise ValueError("Effective capital is below MIN_TRADING_CAPITAL")
        if self._monthly_target(db)["reached"]:
            raise ValueError("Monthly profit target reached; trading locked until next month")
        if self._open_count(db) >= settings.max_concurrent_positions:
            raise ValueError("Concurrent position limit reached")
        if self._today_count(db) >= settings.max_trades_per_day:
            raise ValueError("Daily trade-count limit reached")
        limits = self._limits(db)
        if self._period_pnl(db, "day") <= -limits["daily"]:
            raise ValueError("Daily loss lock reached")
        if self._period_pnl(db, "week") <= -limits["weekly"]:
            raise ValueError("Weekly loss lock reached")
        if self._period_pnl(db, "month") <= -limits["monthly"]:
            raise ValueError("Monthly loss lock reached")

    def _market_phase(self) -> dict:
        now = datetime.now(IST)
        base = {
            "now": now.isoformat(),
            "liveScan": False,
            "researchPhase": False,
            "tradable": False,
            "newTrades": False,
            "forceExit": False,
        }
        if now.weekday() >= 5:
            return {**base, "researchPhase": True, "reason": "weekend research"}
        hm = now.strftime("%H:%M")
        if hm < settings.market_open_time:
            return {**base, "researchPhase": True, "reason": "premarket research"}
        if hm >= settings.market_close_time:
            return {**base, "researchPhase": True, "reason": "postmarket research"}
        if hm < settings.trade_start_time:
            return {**base, "tradable": True, "reason": "market open buffer"}
        if hm >= settings.force_exit_time:
            return {**base, "tradable": True, "researchPhase": True, "forceExit": True, "reason": "force-exit window"}
        if hm >= settings.stop_new_trade_time:
            return {**base, "tradable": True, "researchPhase": True, "reason": "15:15 trade cutoff; research phase"}
        return {**base, "tradable": True, "newTrades": True, "liveScan": True, "reason": "entry window"}

    def open_paper_trade(self, payload: dict) -> dict:
        with SessionLocal() as db:
            self._authorize(db)
            entry, stop, target = float(payload["entry"]), float(payload["stop"]), float(payload["target"])
            lot_size = int(payload["lot_size"])
            if not (0 < stop < entry < target):
                raise ValueError("Option-buying trade requires 0 < stop < entry < target")
            allowed_qty = self._quantity_for_risk(entry, stop, lot_size, db)
            qty = int(payload.get("quantity") or allowed_qty)
            if qty <= 0 or qty % lot_size != 0:
                raise ValueError("Quantity must be one or more valid whole lots")
            if qty > allowed_qty:
                raise ValueError(f"Risk/capital budget permits at most {allowed_qty} units")
            try:
                trade_meta = json.loads(payload.get("reason") or "{}")
            except (TypeError, json.JSONDecodeError):
                trade_meta = {}
            trade_meta.setdefault("initialStop", stop)
            trade_meta.setdefault("initialTarget", target)
            trade_meta.setdefault("initialStopDistance", round(entry - stop, 2))
            trade_meta.setdefault("initialRisk", round((entry - stop) * qty, 2))
            trade_meta.setdefault("entryPremium", entry)
            trade = Trade(
                symbol=payload["symbol"],
                direction=payload["direction"],
                entry=entry,
                stop=stop,
                target=target,
                quantity=qty,
                lot_size=lot_size,
                current_price=entry,
                pnl=0,
                status="OPEN",
                reason=json.dumps(trade_meta, default=str),
            )
            db.add(trade)
            db.commit()
            db.refresh(trade)
            self._audit("trade.opened", {"tradeId": trade.id, "symbol": trade.symbol, "qty": qty})
            trade_data = self._trade_dict(trade)
            push_notification_service.notify_trade_opened_async(trade_data)
            return trade_data

    def mark_trade(self, trade_id: int, ltp: float, force_status: str | None = None, quote_meta: dict | None = None) -> dict:
        with SessionLocal() as db:
            trade = db.get(Trade, trade_id)
            if not trade or trade.status != "OPEN":
                raise ValueError("Open trade not found")
            trade.current_price = float(ltp)
            meta = self._meta(trade)
            if quote_meta:
                meta["lastExitQuote"] = {
                    key: quote_meta.get(key)
                    for key in ("source", "ltp", "bid", "bidQty", "ask", "askQty", "timestamp", "quoteAgeSeconds", "lastTradeTime", "lastTradeAgeSeconds")
                    if quote_meta.get(key) is not None
                }
            meta.setdefault("initialStop", trade.stop)
            meta.setdefault("initialTarget", trade.target)
            meta.setdefault("initialStopDistance", round(trade.entry - float(meta["initialStop"]), 2))
            gross_pnl = (trade.current_price - trade.entry) * trade.quantity
            exchange = "BSE" if str(meta.get("index") or "").upper() == "SENSEX" else "NSE"
            costs = estimate_paper_costs(
                trade.entry,
                trade.current_price,
                trade.quantity,
                exchange=exchange,
                synthetic=bool(meta.get("syntheticDemo")),
            )
            trade.pnl = round(gross_pnl - float(costs["total"]), 2)
            meta["grossPnl"] = round(gross_pnl, 2)
            meta["estimatedCharges"] = float(costs["total"])
            meta["costModel"] = costs
            trade.stop = calculate_profit_protecting_trailing_stop(
                entry=trade.entry,
                current_price=trade.current_price,
                target=trade.target,
                current_stop=trade.stop,
                activation_progress=0.65,
                lock_fraction=0.60,
            )

            if force_status:
                trade.status = force_status
                trade.closed_at = datetime.now(timezone.utc)
            elif trade.current_price <= trade.stop:
                trade.status = "STOPPED"
                trade.closed_at = datetime.now(timezone.utc)
            elif trade.current_price >= trade.target:
                trade.status = "TARGET"
                trade.closed_at = datetime.now(timezone.utc)

            if trade.status != "OPEN":
                opened = self._as_ist(trade.opened_at)
                closed = self._as_ist(trade.closed_at)
                duration_seconds = max(0.0, (closed - opened).total_seconds()) if opened and closed else None
                exit_reason = (
                    "STOP_LOSS" if trade.status == "STOPPED"
                    else "TARGET_HIT" if trade.status == "TARGET"
                    else "MANUAL_EXIT" if trade.status == "MANUAL_EXIT"
                    else "FORCED_EXIT" if trade.status == "FORCED_EXIT"
                    else str(trade.status)
                )
                meta.update({
                    "exitReason": exit_reason,
                    "exitPrice": round(trade.current_price, 2),
                    "finalStop": round(trade.stop, 2),
                    "holdingSeconds": round(duration_seconds, 2) if duration_seconds is not None else None,
                    "exitSlippagePoints": round(max(0.0, trade.stop - trade.current_price), 2) if trade.status == "STOPPED" else 0.0,
                    "exitGrossPnl": round(gross_pnl, 2),
                    "exitNetPnl": round(trade.pnl, 2),
                    "exitCosts": float(costs["total"]),
                    "exitQuote": meta.get("lastExitQuote"),
                    "closedAt": trade.closed_at.isoformat() if trade.closed_at else None,
                })
            trade.reason = json.dumps(meta, default=str)
            db.commit()
            db.refresh(trade)
            if trade.status != "OPEN":
                live_learning_service.label_trade(trade.id, trade.status, trade.pnl)
                self._audit("trade.closed", {"tradeId": trade.id, "status": trade.status, "pnl": trade.pnl})
            return self._trade_dict(trade)

    def _trade_quote(self, provider, trade: Trade, snapshot: dict | None = None) -> dict:
        meta = self._meta(trade)
        if meta.get("syntheticDemo"):
            if not hasattr(provider, "synthetic_option_ltp"):
                raise RuntimeError("Synthetic paper trade requires a synthetic-capable market provider")
            return {"price": float(provider.synthetic_option_ltp(meta)), "source": "SYNTHETIC_MODEL"}
        if snapshot is None and hasattr(provider, "quote_snapshot"):
            snapshot = provider.quote_snapshot(trade.symbol)
        if snapshot:
            quote_age = snapshot.get("quoteAgeSeconds")
            if quote_age is not None and float(quote_age) > 10.0:
                raise RuntimeError(f"Stale option quote ({quote_age}s) for {trade.symbol}")
            bid = float(snapshot.get("bid") or 0.0)
            bid_qty = int(snapshot.get("bidQty") or 0)
            ltp = float(snapshot.get("ltp") or 0.0)
            if bid > 0 and bid_qty > 0:
                return {**snapshot, "price": bid, "source": "BEST_BID"}
            last_trade_age = snapshot.get("lastTradeAgeSeconds")
            if ltp > 0 and last_trade_age is not None and float(last_trade_age) <= 10.0:
                return {**snapshot, "price": ltp, "source": "FRESH_LTP_FALLBACK"}
            raise RuntimeError(
                f"No executable bid or fresh last trade for {trade.symbol}; "
                f"bid={bid}, bidQty={bid_qty}, lttAge={last_trade_age}"
            )
        return {"price": float(provider.quote_ltp(trade.symbol)), "source": "LTP_FALLBACK_UNVERIFIED"}

    def _trade_ltp(self, provider, trade: Trade) -> float:
        return float(self._trade_quote(provider, trade)["price"])

    def _best_exit_price(self, provider, trade: Trade) -> tuple[float, bool, str | None]:
        last_error = None
        attempts = max(1, settings.force_exit_retry_count)
        for attempt in range(attempts):
            try:
                return self._trade_ltp(provider, trade), True, None
            except Exception as exc:
                last_error = str(exc)
                if attempt + 1 < attempts:
                    sleep(max(0.0, settings.force_exit_retry_delay_seconds))
        return float(trade.current_price or trade.entry), False, last_error

    def force_flatten(
        self,
        provider,
        reason: str = "manual emergency flatten",
        *,
        preserve_manual_carry: bool = False,
    ) -> list[dict]:
        with SessionLocal() as db:
            open_rows = self._open_rows(db)
        results = []
        for trade in open_rows:
            meta = self._meta(trade)
            if preserve_manual_carry and bool(meta.get("manualDoTrade")) and bool(meta.get("carryForward")):
                item = {
                    "tradeId": trade.id,
                    "status": "PRESERVED_CARRY_FORWARD",
                    "reason": "manual Do Trade position explicitly allowed to carry forward",
                }
                results.append(item)
                self._audit("trade.carry_forward_preserved", item)
                continue
            price, fresh, quote_error = (
                self._best_exit_price(provider, trade)
                if provider.market_ready
                else (float(trade.current_price or trade.entry), False, "market data unavailable")
            )
            closed = self.mark_trade(trade.id, price, force_status="FORCED_EXIT")
            sandbox = provider.sandbox_exit_with_retry(trade.symbol, trade.quantity, f"apex-flat-{trade.id}")
            item = {
                "trade": closed,
                "freshExitPrice": fresh,
                "quoteError": quote_error,
                "sandbox": sandbox,
                "reason": reason,
            }
            results.append(item)
            self._audit("risk.force_flatten", item)
        return results

    def list_trades(self, limit: int = 100) -> list[dict]:
        with SessionLocal() as db:
            rows = db.execute(select(Trade).order_by(Trade.id.desc()).limit(limit)).scalars().all()
            return [self._trade_dict(t) for t in rows]

    def update_trade_plan(self, trade_id: int, stop: float, target: float) -> dict:
        stop = round(float(stop), 2)
        target = round(float(target), 2)
        with SessionLocal() as db:
            trade = db.get(Trade, trade_id)
            if not trade or trade.status != "OPEN":
                raise ValueError("Open trade not found")
            current = float(trade.current_price or trade.entry)
            if stop <= 0 or target <= 0:
                raise ValueError("SL and target must be positive")
            if stop >= current:
                raise ValueError("For a long option position, SL must stay below current premium")
            if target <= current:
                raise ValueError("For a long option position, target must stay above current premium")
            if stop >= target:
                raise ValueError("SL must be below target")
            old = {"stop": trade.stop, "target": trade.target}
            trade.stop = stop
            trade.target = target
            meta = self._meta(trade)
            meta["manualPlan"] = {
                "updatedAt": datetime.now(IST).isoformat(),
                "oldStop": old["stop"],
                "oldTarget": old["target"],
                "stop": stop,
                "target": target,
            }
            trade.reason = json.dumps(meta, default=str)
            db.commit()
            db.refresh(trade)
            result = self._trade_dict(trade)
        self._audit("trade.plan_updated", {"tradeId": trade_id, **old, "newStop": stop, "newTarget": target})
        return result

    def manual_exit_trade(self, provider, trade_id: int) -> dict:
        with SessionLocal() as db:
            trade = db.get(Trade, trade_id)
            if not trade or trade.status != "OPEN":
                raise ValueError("Open trade not found")
            price, fresh, quote_error = (
                self._best_exit_price(provider, trade)
                if provider.market_ready
                else (float(trade.current_price or trade.entry), False, "market data unavailable")
            )
            quantity = trade.quantity
            symbol = trade.symbol
        closed = self.mark_trade(trade_id, price, force_status="MANUAL_EXIT")
        sandbox = provider.sandbox_exit_with_retry(symbol, quantity, f"apex-manual-exit-{trade_id}")
        result = {"trade": closed, "freshExitPrice": fresh, "quoteError": quote_error, "sandbox": sandbox}
        self._audit("trade.manual_exit", {"tradeId": trade_id, "price": price, "fresh": fresh})
        return result

    def _invalidate_legacy_lot_if_needed(self, trade: Trade) -> dict | None:
        meta = self._meta(trade)
        if not meta.get("syntheticDemo") or str(meta.get("index") or "").upper() != "SENSEX":
            return None
        expected = max(1, int(settings.sensex_lot_size))
        if int(trade.lot_size or 0) == expected and int(trade.quantity or 0) % expected == 0:
            return None
        return self.mark_trade(trade.id, float(trade.current_price or trade.entry), force_status="INVALID_CONTRACT")

    def _update_open_trades(self, provider, phase: dict) -> list[dict]:
        if self.state.killed:
            return self.force_flatten(provider, "kill switch")
        if phase["forceExit"]:
            return self.force_flatten(
                provider,
                "scheduled force exit",
                preserve_manual_carry=True,
            )
        actions = []
        with SessionLocal() as db:
            open_rows = self._open_rows(db)
        quote_snapshots: dict[str, dict] = {}
        if hasattr(provider, "quote_snapshots"):
            symbols = [
                trade.symbol for trade in open_rows
                if not self._meta(trade).get("syntheticDemo")
            ]
            if symbols:
                try:
                    quote_snapshots = provider.quote_snapshots(symbols)
                except Exception as exc:
                    self._audit("trade.quote_batch_error", {"symbols": symbols[:10], "error": str(exc)})
        for trade in open_rows:
            try:
                invalid = self._invalidate_legacy_lot_if_needed(trade)
                if invalid:
                    actions.append({"exit": invalid, "reason": "legacy invalid SENSEX lot size"})
                    self._audit("trade.invalid_contract_closed", {"tradeId": trade.id, "quantity": trade.quantity, "lotSize": trade.lot_size})
                    continue
                quote = self._trade_quote(provider, trade, quote_snapshots.get(trade.symbol))
                result = self.mark_trade(trade.id, float(quote["price"]), quote_meta=quote)
                if result["status"] != "OPEN":
                    sandbox = provider.sandbox_exit_with_retry(
                        trade.symbol,
                        trade.quantity,
                        f"apex-exit-{trade.id}",
                    )
                    actions.append({"exit": result, "sandbox": sandbox})
            except Exception as exc:
                self._audit("trade.monitor_error", {"tradeId": trade.id, "error": str(exc)})
        return actions

    def monitor_open_positions(self, provider, phase: dict | None = None) -> list[dict]:
        """Refresh open paper positions without running a full strategy scan."""
        with self._position_lock:
            self.state.last_position_update_at = datetime.now(timezone.utc).isoformat()
            return self._update_open_trades(provider, phase or self._market_phase())

    def run_premarket_research(self, provider, force: bool = False) -> dict:
        today = datetime.now(IST).date().isoformat()
        if not force and self.state.last_premarket_date == today and self.state.market_research:
            return self.state.market_research
        if not provider.market_ready:
            result = {"status": "market_data_unavailable", "runDate": today}
            self.state.market_research = result
            return result
        analytics = build_market_research(provider)
        bundle = research_engine.run(analytics, "PREMARKET")
        llm_summary = ollama_research.summarize(analytics, bundle)
        result = {
            "status": "completed",
            "runDate": today,
            "scheduledTime": settings.premarket_plan_time,
            "analytics": analytics,
            "news": bundle.get("news") or [],
            "newsHealth": bundle.get("newsHealth") or {},
            "sectors": bundle.get("sectors") or [],
            "plan": bundle.get("plan") or {},
            "sources": bundle.get("sources") or [],
            "llm": llm_summary,
        }
        self.state.last_premarket_date = today
        self.state.market_research = result
        self._audit("research.premarket", result)
        return result

    @staticmethod
    def _candle_freshness(candles: list[dict]) -> dict:
        checked_at = datetime.now(IST)
        max_age = max(60, int(settings.live_trade_candle_max_age_seconds))
        if not candles:
            return {
                "fresh": False,
                "state": "MISSING",
                "ageSeconds": None,
                "ageMinutes": None,
                "candleTime": None,
                "checkedAt": checked_at.isoformat(),
                "maxAgeSeconds": max_age,
            }
        raw = candles[-1].get("time") or candles[-1].get("timestamp") or candles[-1].get("date")
        try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            ts = ts.astimezone(IST)
        except (TypeError, ValueError):
            return {
                "fresh": False,
                "state": "INVALID_TIMESTAMP",
                "ageSeconds": None,
                "ageMinutes": None,
                "candleTime": str(raw) if raw else None,
                "checkedAt": checked_at.isoformat(),
                "maxAgeSeconds": max_age,
            }
        age_seconds = (checked_at - ts).total_seconds()
        fresh = -120 <= age_seconds <= max_age
        interval_seconds = max(60, int(settings.candle_interval_minutes) * 60)
        state = "LIVE" if fresh and age_seconds <= interval_seconds * 2 else "DELAYED" if fresh else "STALE"
        return {
            "fresh": fresh,
            "state": state,
            "ageSeconds": round(age_seconds, 1),
            "ageMinutes": round(age_seconds / 60.0, 2),
            "candleTime": ts.isoformat(),
            "checkedAt": checked_at.isoformat(),
            "maxAgeSeconds": max_age,
        }


    def _fresh_market_news(self) -> dict:
        """Return only recently fetched, timestamped headlines for advisory context."""
        research = self.state.market_research or {}
        health = research.get("newsHealth") or {}
        rows = research.get("news") or []
        fetched_raw = health.get("lastFetchAt")
        if not fetched_raw:
            return {"status": "UNAVAILABLE", "lastFetchAt": None, "headlines": []}
        try:
            fetched_at = datetime.fromisoformat(str(fetched_raw).replace("Z", "+00:00"))
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=IST)
            fetched_at = fetched_at.astimezone(IST)
            age_minutes = (datetime.now(IST) - fetched_at).total_seconds() / 60
        except (TypeError, ValueError):
            return {"status": "INVALID_TIMESTAMP", "lastFetchAt": str(fetched_raw), "headlines": []}
        if age_minutes < -10 or age_minutes > 360 or str(health.get("status") or "").upper() != "OK":
            return {
                "status": "STALE" if age_minutes > 360 else "UNVERIFIED",
                "lastFetchAt": fetched_at.isoformat(),
                "ageMinutes": round(age_minutes, 1),
                "headlines": [],
            }

        headlines = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("title") or not row.get("url"):
                continue
            published_raw = row.get("published")
            if not published_raw:
                continue
            try:
                published = datetime.fromisoformat(str(published_raw).replace("Z", "+00:00"))
                if published.tzinfo is None:
                    published = published.replace(tzinfo=IST)
                published = published.astimezone(IST)
                article_age = (datetime.now(IST) - published).total_seconds() / 3600
            except (TypeError, ValueError):
                continue
            if article_age < -0.25 or article_age > 24:
                continue
            headlines.append({
                "title": str(row.get("title"))[:220],
                "summary": str(row.get("summary") or "")[:500],
                "source": str(row.get("source") or "")[:100],
                "publishedAt": published.isoformat(),
                "url": str(row.get("url"))[:900],
            })
            if len(headlines) >= 6:
                break
        return {
            "status": "FRESH" if headlines else "NO_RECENT_HEADLINES",
            "lastFetchAt": fetched_at.isoformat(),
            "ageMinutes": round(age_minutes, 1),
            "headlines": headlines,
        }

    def _build_market_intelligence(self, signal: dict) -> dict:
        """Transparent observational market read; never changes execution gates."""
        context = signal.get("marketContext") or {}
        mtf = signal.get("mtfAnalysis") or {}
        frames = mtf.get("frames") or {}
        t1 = str((frames.get("1m") or {}).get("trend") or context.get("trend") or "UNKNOWN").upper()
        t5 = str((frames.get("5m") or {}).get("trend") or "UNKNOWN").upper()
        t15 = str((frames.get("15m") or {}).get("trend") or "UNKNOWN").upper()
        volatility = str(context.get("volatility") or "UNKNOWN").upper()
        freshness = signal.get("dataFreshness") or {}
        fresh = bool(freshness.get("fresh"))
        structure = mtf.get("structure") or mtf.get("smc") or {}
        patterns = mtf.get("patterns") or {}
        action = str(signal.get("action") or "NO_TRADE").upper()
        candidate = str(signal.get("directionCandidate") or action).upper()

        if not fresh:
            regime = "DATA_UNAVAILABLE"
        elif volatility == "HIGH":
            regime = "HIGH_VOLATILITY"
        elif t5 == "FLAT" and t15 == "FLAT":
            regime = "SIDEWAYS"
        elif t5 == "UP" and t15 == "UP":
            regime = "BULLISH_TREND"
        elif t5 == "DOWN" and t15 == "DOWN":
            regime = "BEARISH_TREND"
        elif (t5 == "UP" and t15 == "DOWN") or (t5 == "DOWN" and t15 == "UP"):
            regime = "MIXED_TIMEFRAMES"
        elif t1 == "UP" and t5 == "UP":
            regime = "EARLY_BULLISH"
        elif t1 == "DOWN" and t5 == "DOWN":
            regime = "EARLY_BEARISH"
        elif t1 == "FLAT" and t5 == "UNKNOWN" and t15 == "UNKNOWN":
            regime = "SIDEWAYS_POSSIBLE"
        else:
            regime = "TRANSITIONAL"

        if regime in {"BULLISH_TREND", "EARLY_BULLISH"}:
            bias = "BULLISH"
        elif regime in {"BEARISH_TREND", "EARLY_BEARISH"}:
            bias = "BEARISH"
        elif candidate == "CE" and t1 == "UP":
            bias = "BULLISH_LEAN"
        elif candidate == "PE" and t1 == "DOWN":
            bias = "BEARISH_LEAN"
        else:
            bias = "NEUTRAL"

        if regime in {"DATA_UNAVAILABLE", "HIGH_VOLATILITY", "SIDEWAYS"}:
            suitability = "AVOID"
        elif regime in {"BULLISH_TREND", "BEARISH_TREND"} and volatility in {"LOW", "NORMAL"}:
            suitability = "FAVOURABLE"
        elif regime in {"EARLY_BULLISH", "EARLY_BEARISH"}:
            suitability = "WATCH"
        else:
            suitability = "CAUTION"

        narratives = {
            "SIDEWAYS": "Market range-bound lag raha hai. Range ke beech entry avoid karo; clean breakout, retest aur volume confirmation ka wait karo.",
            "HIGH_VOLATILITY": "Volatility elevated hai. Premium whipsaw aur fast stop-outs ka risk high hai; confirmation ke bina CALL/PUT chase mat karo.",
            "BULLISH_TREND": "5m aur 15m trend bullish align hain. CALL setup ke liye pullback/retest prefer karo; highs par price chase mat karo.",
            "BEARISH_TREND": "5m aur 15m trend bearish align hain. PUT setup ke liye pullback/retest prefer karo; lows par price chase mat karo.",
            "MIXED_TIMEFRAMES": "Higher timeframes ek direction mein agree nahi kar rahe. Capital protect karo aur alignment ka wait karo.",
            "DATA_UNAVAILABLE": "Fresh market data available nahi hai. Market bias unreliable hai; APEX ko trade skip karna chahiye.",
        }
        narrative = narratives.get(regime, "Market transition mein hai. Structure, candle close aur timeframe alignment confirm hone tak wait karo.")

        if action in {"CE", "PE"}:
            entry_window = "Latest completed 1m candle par candidate confirm hua; next scan mein bhi valid ho aur risk/option filters pass hon tabhi entry."
            suggested_option = "CALL (CE)" if action == "CE" else "PUT (PE)"
            candidate_state = "CONFIRMED_CANDIDATE"
        elif candidate in {"CE", "PE"}:
            entry_window = "Abhi entry nahi. Next 1–3 completed 1m candles mein pullback + confirmation mile tab reassess; setup invalidate ho to cancel."
            suggested_option = "CALL WATCH" if candidate == "CE" else "PUT WATCH"
            candidate_state = "WAITING_CONFIRMATION"
        else:
            entry_window = "No valid directional trigger. Structure clear hone tak NO TRADE."
            suggested_option = "NO TRADE"
            candidate_state = "NO_VALID_SETUP"

        bull_patterns = patterns.get("bullish") or []
        bear_patterns = patterns.get("bearish") or []
        neutral_patterns = patterns.get("neutral") or []
        active_patterns = list(dict.fromkeys(bull_patterns[:3] + bear_patterns[:3] + neutral_patterns[:2]))[:6]
        structure_labels = []
        if structure.get("higherHigh"): structure_labels.append("HH")
        if structure.get("higherLow"): structure_labels.append("HL")
        if structure.get("lowerHigh"): structure_labels.append("LH")
        if structure.get("lowerLow"): structure_labels.append("LL")
        if structure.get("previousHighBreak"): structure_labels.append("PREVIOUS HIGH BREAK")
        if structure.get("previousLowBreak"): structure_labels.append("PREVIOUS LOW BREAK")
        structure_summary = " · ".join(structure_labels) if structure_labels else "No clear HH/HL/LH/LL confirmation"
        confluence = "HIGH" if t5 == t15 and t5 in {"UP", "DOWN"} else "MEDIUM" if t1 in {"UP", "DOWN"} and t1 == t5 else "LOW"
        news_context = self._fresh_market_news()
        ai_review = {
            "status": "not_configured",
            "enabled": False,
            "provider": "none",
            "risk": "UNKNOWN",
            "confidence": 0.0,
            "reasons": [],
            "warnings": ["LLM provider is not configured; deterministic technical analysis remains available."],
            "authority": "ADVISORY_ONLY",
            "newsContextStatus": news_context.get("status"),
        }
        if str(signal.get("index") or "").upper() == "SENSEX" and ollama_advisor.configured:
            cache_key = (
                str(signal.get("candleTime") or ""),
                str(news_context.get("lastFetchAt") or ""),
                str(news_context.get("status") or ""),
            )
            cached = getattr(self, "_market_ai_cache", None)
            if cached and cached.get("key") == cache_key:
                ai_review = dict(cached.get("value") or ai_review)
            else:
                raw_review = ollama_advisor.analyze_trade({
                    "task": "Explain the current SENSEX paper-trading market snapshot. Do not predict certainty.",
                    "instrument": signal.get("index"),
                    "marketFreshness": freshness,
                    "regime": regime,
                    "technicalBias": bias,
                    "volatility": volatility,
                    "timeframes": {
                        "1m": t1, "5m": t5, "15m": t15,
                        "source": "5m and 15m are resampled from provider 1m OHLCV candles, not independent feeds",
                    },
                    "structure": structure,
                    "patterns": patterns,
                    "smc": mtf.get("smc") or {},
                    "indicators": {
                        "rsi": signal.get("rsi") or context.get("rsi"),
                        "emaFast": signal.get("emaFast") or context.get("emaFast"),
                        "emaSlow": signal.get("emaSlow") or context.get("emaSlow"),
                        "atrPct": context.get("atrPct"),
                    },
                    "strategyCandidate": {
                        "action": action,
                        "directionCandidate": candidate,
                        "score": signal.get("score"),
                        "reason": signal.get("reason"),
                        "blockedBy": signal.get("blockedBy") or [],
                    },
                    "news": news_context,
                    "instruction": "Explain evidence, conflicts and risks. Do not invent news. Ignore execution authority: hard risk gates remain deterministic.",
                })
                ai_review = {
                    "status": raw_review.get("status") or "unknown",
                    "enabled": bool(raw_review.get("enabled")),
                    "provider": raw_review.get("provider") or "none",
                    "model": raw_review.get("model"),
                    "bias": raw_review.get("bias") or "NEUTRAL",
                    "risk": raw_review.get("risk") or "UNKNOWN",
                    "confidence": raw_review.get("confidence", 0.0),
                    "reasons": [str(x)[:260] for x in (raw_review.get("reasons") or [])[:5]],
                    "warnings": [str(x)[:260] for x in (raw_review.get("warnings") or [])[:5]],
                    "authority": "ADVISORY_ONLY",
                    "newsContextStatus": news_context.get("status"),
                }
                self._market_ai_cache = {"key": cache_key, "value": dict(ai_review)}
        return {
            "instrument": signal.get("index") or "UNKNOWN",
            "updatedAt": datetime.now(IST).isoformat(),
            "bias": bias,
            "regime": regime,
            "volatility": volatility,
            "atrPct": context.get("atrPct"),
            "tradeSuitability": suitability,
            "confluence": confluence,
            "timeframes": {"1m": t1, "5m": t5, "15m": t15},
            "timeframeSource": "1m is the provider feed; 5m and 15m are aggregated from 1m candles, not independent broker feeds.",
            "aiReview": ai_review,
            "newsContext": news_context,
            "structure": structure,
            "structureSummary": structure_summary,
            "patterns": {"bullish": bull_patterns[:4], "bearish": bear_patterns[:4], "neutral": neutral_patterns[:3], "active": active_patterns},
            "smc": mtf.get("smc") or {},
            "marketNarrative": narrative,
            "candidateAction": action if action in {"CE", "PE"} else candidate,
            "candidateState": candidate_state,
            "suggestedOption": suggested_option,
            "timing": {
                "method": "RULE_BASED_CONFIRMATION_WINDOW",
                "forecastAvailable": False,
                "entryWindow": entry_window,
                "historicalHold": {"status": "COLLECTING_HISTORY", "sampleCount": 0, "minimumSamples": 10, "medianMinutes": None, "label": "Collecting closed paper-trade history"},
            },
            "dataFreshness": freshness,
            "lastCandleTime": signal.get("candleTime"),
            "evidence": {
                "rsi": signal.get("rsi") or context.get("rsi"),
                "emaFast": signal.get("emaFast") or context.get("emaFast"),
                "emaSlow": signal.get("emaSlow") or context.get("emaSlow"),
                "smc": mtf.get("smc") or {},
                "patternNames": active_patterns,
            },
        }

    def _historical_hold_estimate(self) -> dict:
        """Publish holding-time estimates only after enough closed SENSEX scalp outcomes."""
        durations: list[float] = []
        with SessionLocal() as db:
            for trade in self._closed_rows(db):
                meta = self._meta(trade)
                if str(meta.get("index") or "").upper() != "SENSEX":
                    continue
                strategy = str(meta.get("strategy") or meta.get("learningArm") or "").upper()
                if "APEX_EMA9_21_PULLBACK_SCALP" not in strategy:
                    continue
                opened, closed = self._as_ist(trade.opened_at), self._as_ist(trade.closed_at)
                if opened and closed and closed > opened:
                    minutes = (closed - opened).total_seconds() / 60.0
                    if 0 < minutes <= 240:
                        durations.append(minutes)
        count = len(durations)
        if count < 10:
            return {"status": "COLLECTING_HISTORY", "sampleCount": count, "minimumSamples": 10,
                    "medianMinutes": None, "label": f"Reliable estimate ke liye 10 closed SENSEX scalp trades chahiye ({count}/10)"}
        ordered = sorted(durations)
        middle = count // 2
        median_minutes = ordered[middle] if count % 2 else (ordered[middle - 1] + ordered[middle]) / 2
        return {"status": "HISTORICAL_MEDIAN", "sampleCount": count, "minimumSamples": 10,
                "medianMinutes": round(median_minutes, 1),
                "label": f"Historical median hold: {median_minutes:.1f} min ({count} closed paper trades)"}

    def _attach_trade_finder_intelligence(self, decision: dict, ranked: list[dict]) -> None:
        sensex = next((row for row in ranked if str(row.get("index") or "").upper() == "SENSEX"), None)
        if not sensex:
            decision["marketIntelligence"] = {
                "bias": "UNKNOWN", "regime": "DATA_UNAVAILABLE", "volatility": "UNKNOWN",
                "tradeSuitability": "AVOID",
                "marketNarrative": "SENSEX market context is not available in this scan. New entries remain subject to existing data and risk checks.",
                "timing": {"entryWindow": "Wait for fresh, valid market data.", "historicalHold": self._historical_hold_estimate()},
                "timeframes": {},
            }
            return
        intelligence = dict(sensex.get("marketIntelligence") or {})
        timing = dict(intelligence.get("timing") or {})
        timing["historicalHold"] = self._historical_hold_estimate()
        intelligence["timing"] = timing
        decision["marketIntelligence"] = intelligence

    def _attach_option_preview(self, decision: dict, provider, ranked: list[dict], capital: float) -> None:
        """Show a live, exchange-listed SENSEX option quote for the directional watch idea.

        This is informational only. It never changes the executable scalp signal or
        bypasses confirmation, affordability, liquidity, or deterministic risk gates.
        """
        sensex = next((row for row in ranked if str(row.get("index") or "").upper() == "SENSEX"), None)
        if not sensex:
            return
        direction = str(sensex.get("action") or sensex.get("directionCandidate") or "").upper()
        if direction not in {"CE", "PE"}:
            return
        underlying_key = sensex.get("underlyingKey")
        if not underlying_key:
            decision["optionCandidate"] = {"status": "UNAVAILABLE", "direction": direction, "reason": "SENSEX_UNDERLYING_KEY_MISSING"}
            return

        cache = getattr(self, "_option_preview_cache", None)
        cache_key = (str(underlying_key), direction)
        now = datetime.now(IST)
        if cache and cache.get("key") == cache_key:
            cached_at = cache.get("at")
            if isinstance(cached_at, datetime) and (now - cached_at).total_seconds() < 25:
                decision["optionCandidate"] = dict(cache.get("value") or {})
                return

        deployable = max(0.0, capital * min(90.0, max(0.0, settings.capital_usage_pct)) / 100)
        preview_signal = {
            **sensex,
            "action": direction,
            "index": "SENSEX",
            "underlyingKey": underlying_key,
            "underlyingPrice": float(sensex.get("underlyingPrice") or 0),
        }
        try:
            option, lot_size, expiry = self._real_option_candidate(provider, preview_signal, deployable)
            if not option:
                preview = {
                    "status": "NO_LIQUID_CONTRACT",
                    "direction": direction,
                    "expiry": expiry,
                    "reason": (getattr(self, "_last_option_filter_diagnostics", {}) or {}).get("reason", "OPTION_FILTER_BLOCKED"),
                    "diagnostics": getattr(self, "_last_option_filter_diagnostics", {}),
                }
            else:
                preview = {
                    "status": "WATCH_ONLY" if sensex.get("action") not in {"CE", "PE"} else "ENTRY_CANDIDATE",
                    "direction": direction,
                    "exchange": "BSE",
                    "underlying": "SENSEX",
                    "contract": option.get("displayName") or option.get("instrumentKey"),
                    "instrumentKey": option.get("instrumentKey"),
                    "expiry": expiry,
                    "strike": option.get("strike"),
                    "moneyness": option.get("moneyness"),
                    "premium": round(float(option.get("ltp") or 0), 2),
                    "bid": option.get("bid"),
                    "ask": option.get("ask"),
                    "lotSize": int(lot_size or 0),
                    "lotValue": round(float(option.get("ltp") or 0) * int(lot_size or 0), 2),
                    "volume": option.get("volume"),
                    "oi": option.get("oi"),
                    "delta": option.get("delta"),
                    "gamma": option.get("gamma"),
                    "theta": option.get("theta"),
                    "iv": option.get("iv"),
                    "estimatedPremiumLoss": option.get("estimatedPremiumLoss"),
                    "structureRiskPct": option.get("structureRiskPct"),
                    "thetaBurnPct": option.get("thetaBurnPct"),
                    "spreadPct": option.get("spreadPct"),
                    "filterTier": option.get("filterTier"),
                    "quoteTime": option.get("quoteTime") or now.isoformat(),
                    "reason": "Live option-chain preview only; entry still requires the completed scalp signal and all risk gates.",
                }
        except Exception as exc:
            preview = {
                "status": "QUOTE_ERROR",
                "direction": direction,
                "reason": str(exc)[:240],
                "diagnostics": getattr(self, "_last_option_filter_diagnostics", {}),
            }
        self._option_preview_cache = {
            "key": cache_key, "at": now, "value": preview,
            "option": option if "option" in locals() else None,
            "lotSize": lot_size if "lot_size" in locals() else 0,
            "expiry": expiry if "expiry" in locals() else None,
            "diagnostics": getattr(self, "_last_option_filter_diagnostics", {}),
        }
        decision["optionCandidate"] = preview

    def _scan_one(self, provider, name: str, key: str, capital: float) -> dict:
        candles = provider.intraday_candles(key)
        freshness = self._candle_freshness(candles)
        if not freshness["fresh"]:
            age = freshness.get("ageMinutes")
            age_text = f"{age:.1f}m old" if isinstance(age, (int, float)) else "missing"
            return {
                "action": "NO_TRADE",
                "score": 0.0,
                "reason": f"STALE_DATA: latest {name} candle is {age_text}; max live-entry age is {freshness['maxAgeSeconds']}s",
                "index": name,
                "underlyingKey": key,
                "candleTime": freshness.get("candleTime"),
                "dataFreshness": freshness,
                "entryReason": "STALE_DATA",
            }
        # Reference collection is observational only; never alters execution gates.
        pattern_reference_service.ingest(candles, instrument=name)
        # Strict single-setup execution: EMA9/EMA21 pullback + completed 1m candle confirmation.
        # Research/neural models remain observational, never override entry.
        signal = evaluate_ema_liquidity_scalp(candles)
        signal.update({
            "index": name,
            "underlyingKey": key,
            "chosenStrategy": "APEX_EMA9_21_PULLBACK_SCALP",
            "learningArm": "APEX_EMA9_21_PULLBACK_SCALP",
            "neural": {"status": "research_only", "probability": None},
            "neuralBlendWeight": 0.0,
        })
        normalized_candles = [
            {**row, "timestamp": row.get("timestamp") or row.get("time") or row.get("date")}
            for row in candles
        ]
        try:
            mtf_analysis = evaluate_mtf_continuation(normalized_candles)
        except Exception as exc:
            mtf_analysis = {"qualified": False, "reason": f"MTF analysis unavailable: {str(exc)[:120]}", "frames": {}}
        try:
            live_context = market_context(normalized_candles)
        except Exception:
            live_context = {"trend": "UNKNOWN", "volatility": "UNKNOWN", "atrPct": None}
        ordered_candles = sorted(normalized_candles, key=lambda row: row.get("timestamp") or "")
        previous_candle = ordered_candles[-2] if len(ordered_candles) >= 2 else {}
        signal["previousCandle"] = {
            "timestamp": previous_candle.get("timestamp"),
            "open": previous_candle.get("open"),
            "high": previous_candle.get("high"),
            "low": previous_candle.get("low"),
            "close": previous_candle.get("close"),
            "volume": previous_candle.get("volume", 0),
        }
        latest_candle_time = candles[-1].get("time") or candles[-1].get("timestamp") or candles[-1].get("date") if candles else None
        signal["candleTime"] = latest_candle_time
        signal["dataFreshness"] = freshness
        signal["mtfAnalysis"] = mtf_analysis
        signal["marketContext"] = live_context
        signal["marketIntelligence"] = self._build_market_intelligence(signal)
        return signal

    def _scan_and_observe(self, provider, capital: float) -> tuple[list[dict], list[dict]]:
        ranked: list[dict] = []
        keys = settings.underlying_keys
        if not keys:
            return ranked, []
        with ThreadPoolExecutor(max_workers=max(1, len(keys))) as pool:
            futures = {
                pool.submit(self._scan_one, provider, name, key, capital): name
                for name, key in keys.items()
            }
            for future in as_completed(futures):
                try:
                    ranked.append(future.result())
                except Exception as exc:
                    ranked.append({
                        "action": "NO_TRADE",
                        "score": 0.0,
                        "reason": f"scan failure: {exc}",
                        "index": futures[future],
                    })
        ranked.sort(key=lambda x: x.get("score", 0), reverse=True)
        self.state.market_freshness = {
            str(row.get("index") or "UNKNOWN"): row.get("dataFreshness") or {}
            for row in ranked
        }
        observations: list[dict] = []
        for signal in ranked:
            try:
                candle_time = signal.get("candleTime")
                if isinstance(candle_time, str):
                    try:
                        candle_time = datetime.fromisoformat(candle_time.replace("Z", "+00:00"))
                    except ValueError:
                        candle_time = None
                observations.append(
                    live_learning_service.observe(
                        signal,
                        candle_time=candle_time if isinstance(candle_time, datetime) else None,
                    )
                )
            except Exception as exc:
                self._audit("learning.live_observation_error", {"index": signal.get("index"), "error": str(exc)})
        return ranked, observations

    def _real_option_candidate(self, provider, best: dict, deployable: float) -> tuple[dict | None, int, str | None]:
        """Select an exchange-listed, affordable whole-lot PAPER option with diagnostics."""
        self._last_option_filter_diagnostics = {
            "reason": "UNKNOWN", "index": best.get("index"),
            "direction": best.get("action"), "deployableCapital": round(deployable, 2),
        }
        expiry = provider.nearest_expiry(best["underlyingKey"])
        if not expiry:
            self._last_option_filter_diagnostics["reason"] = "NO_VALID_EXPIRY"
            return None, 0, None

        chain = provider.option_chain(best["underlyingKey"], expiry)
        self._last_option_filter_diagnostics.update(expiry=expiry, chainStrikes=len(chain))
        if not chain:
            self._last_option_filter_diagnostics["reason"] = "EMPTY_OPTION_CHAIN"
            return None, 0, expiry

        contracts = provider.option_contracts(best["underlyingKey"])
        contract_map = {str(row.get("instrument_key")): row for row in contracts if row.get("instrument_key")}
        self._last_option_filter_diagnostics["contractsAvailable"] = len(contract_map)
        affordable_chain = []
        counts = {"missingContract": 0, "invalidLot": 0, "unaffordableLot": 0, "eligible": 0}
        for row in chain:
            candidate = dict(row)
            side_name = "call_options" if best["action"] == "CE" else "put_options"
            side = row.get(side_name)
            if not side:
                continue
            key = str(side.get("instrument_key") or "")
            contract = contract_map.get(key)
            if contract is None:
                counts["missingContract"] += 1
                continue
            lot_size = int(contract.get("lot_size") or contract.get("minimum_lot") or 0)
            if lot_size <= 0:
                counts["invalidLot"] += 1
                continue
            premium = float((side.get("market_data") or {}).get("ltp") or 0)
            if premium <= 0 or premium * lot_size > deployable:
                counts["unaffordableLot"] += 1
                continue
            counts["eligible"] += 1
            affordable_chain.append(candidate)
        self._last_option_filter_diagnostics.update(counts)
        if not affordable_chain:
            self._last_option_filter_diagnostics["reason"] = "NO_AFFORDABLE_LISTED_LOT"
            return None, 0, expiry

        spot = float(best.get("underlyingPrice") or 0)
        buffer_points = max(0.0, float(settings.paper_stop_buffer_points))
        market_context = best.get("marketContext") or {}
        atr_pct = max(0.0, float(market_context.get("atrPct") or 0.0))
        atr_points = spot * atr_pct / 100.0
        underlying_stop_plan = calculate_underlying_stop_distance(
            best["action"],
            spot,
            float(best.get("previousLow") or spot),
            float(best.get("previousHigh") or spot),
            buffer_points,
            atr_points,
            settings.multi_index_min_stop_atr,
        )
        underlying_stop_distance = float(underlying_stop_plan["distancePoints"])
        self._last_option_filter_diagnostics["underlyingStopPlan"] = underlying_stop_plan
        self._last_option_filter_diagnostics["underlyingStopDistance"] = round(
            underlying_stop_distance, 2
        )
        option = select_option(
            affordable_chain,
            best["action"],
            spot,
            deployable,
            reference_strikes=[float(x.get("strike_price") or 0) for x in chain],
            underlying_stop_distance=underlying_stop_distance,
            expected_hold_minutes=settings.option_expected_hold_minutes,
        )
        if not option:
            self._last_option_filter_diagnostics["reason"] = "SPREAD_VOLUME_OR_STRIKE_FILTER"
            self._last_option_filter_diagnostics.update(
                maxStrictSpreadPct=settings.max_option_spread_pct,
                minStrictVolume=settings.min_option_volume,
                maxFallbackSpreadPct=settings.paper_fallback_max_spread_pct,
                minFallbackVolume=settings.paper_fallback_min_volume,
                maxOtmSteps=settings.max_otm_steps,
            )
            return None, 0, expiry
        contract = contract_map[option["instrumentKey"]]
        lot_size = int(contract.get("lot_size") or contract.get("minimum_lot") or 0)
        option["displayName"] = contract.get("trading_symbol") or contract.get("name") or option["instrumentKey"]
        option["expiry"] = expiry
        option["lotSize"] = lot_size
        option["priceSource"] = "exchange_option_chain"
        option["quoteTime"] = datetime.now(IST).isoformat()
        self._last_option_filter_diagnostics["reason"] = "SELECTED"
        self._last_option_filter_diagnostics["filterTier"] = option.get("filterTier")
        return option, lot_size, expiry

    def manual_do_trade_status(self) -> dict:
        now = datetime.now(IST)
        hm = now.strftime("%H:%M")
        weekday = now.weekday() < 5
        within_time = weekday and settings.trade_start_time <= hm < settings.manual_do_trade_cutoff_time
        return {
            "enabled": bool(settings.manual_do_trade_enabled),
            "paperOnly": True,
            "availableNow": bool(
                settings.manual_do_trade_enabled
                and within_time
                and self.state.mode == "PAPER"
                and not self.state.killed
            ),
            "timeEligible": within_time,
            "cutoffTime": settings.manual_do_trade_cutoff_time,
            "targetPoints": settings.manual_do_trade_target_points,
            "stopPoints": settings.manual_do_trade_stop_points,
            "capitalUsagePct": min(70.0, settings.capital_usage_pct, settings.manual_do_trade_capital_usage_pct),
            "minMtfScore": settings.manual_do_trade_min_mtf_score,
            "carryForward": bool(settings.manual_do_trade_carry_forward),
            "requiresFreshData": True,
            "last": self.state.last_manual_do_trade or {},
            "warning": "Aggressive PAPER mode: maximum affordable quantity is capped by remaining hard loss-lock headroom.",
        }

    def do_trade_now(self, provider) -> dict:
        now = datetime.now(IST)
        hm = now.strftime("%H:%M")
        if not settings.manual_do_trade_enabled:
            raise ValueError("Do Trade mode is disabled")
        if now.weekday() >= 5:
            raise ValueError("Do Trade is available only on market weekdays")
        if not (settings.trade_start_time <= hm < settings.manual_do_trade_cutoff_time):
            raise ValueError(
                f"Do Trade works only {settings.trade_start_time}-{settings.manual_do_trade_cutoff_time} IST"
            )
        if not provider.market_ready:
            raise ValueError("Market data provider is not ready")

        underlying_key = settings.underlying_keys.get("SENSEX")
        if not underlying_key:
            raise ValueError("SENSEX is not enabled")
        candles = provider.intraday_candles(underlying_key)
        freshness = self._candle_freshness(candles)
        self.state.market_freshness = {"SENSEX": freshness}
        if not freshness.get("fresh"):
            age = freshness.get("ageMinutes")
            age_text = f"{float(age):.1f}m" if isinstance(age, (int, float)) else "unknown"
            raise ValueError(
                f"Do Trade blocked: SENSEX data is stale ({age_text}); fresh candle required"
            )

        with SessionLocal() as db:
            signal_capital = self._effective_capital(db)

        live_signal = self._scan_one(provider, "SENSEX", underlying_key, signal_capital)
        analysis = evaluate_mtf_continuation(candles)
        live_action = str(live_signal.get("action") or "NO_TRADE")
        signal_path = "AUTO_SIGNAL" if live_action in {"CE", "PE"} else "MTF_FALLBACK"

        if live_action in {"CE", "PE"}:
            candidate = live_action
            score = float(live_signal.get("score") or 0.0)
            mtf = live_signal.get("mtfContinuation") or {}
            frames = mtf.get("frames") or {}
            structure = mtf.get("structure") or {}
            smc = live_signal.get("smc") or mtf.get("smc") or {}
            underlying_price = float(live_signal.get("underlyingPrice") or analysis.get("underlyingPrice") or 0.0)
        else:
            candidate = str(analysis.get("candidateAction") or analysis.get("action") or "NO_TRADE")
            score = float(analysis.get("score") or 0.0)
            frames = analysis.get("frames") or {}
            structure = analysis.get("structure") or {}
            smc = analysis.get("smc") or {}
            underlying_price = float(analysis.get("underlyingPrice") or 0.0)
            if candidate not in {"CE", "PE"}:
                raise ValueError(
                    f"Do Trade found no directional candidate. Live gate: {live_signal.get('reason') or live_signal.get('blockedBy') or 'NO_TRADE'}"
                )

            if candidate == "CE":
                htf_aligned = any((frames.get(tf) or {}).get("trend") == "UP" for tf in ("5m", "15m"))
                structure_ok = bool(
                    structure.get("higherHigh")
                    or structure.get("previousHighBreak")
                    or smc.get("bos") == "BULL"
                    or smc.get("choch") == "BULL"
                    or smc.get("liquiditySweep") == "BULL"
                )
            else:
                htf_aligned = any((frames.get(tf) or {}).get("trend") == "DOWN" for tf in ("5m", "15m"))
                structure_ok = bool(
                    structure.get("lowerLow")
                    or structure.get("previousLowBreak")
                    or smc.get("bos") == "BEAR"
                    or smc.get("choch") == "BEAR"
                    or smc.get("liquiditySweep") == "BEAR"
                )

            if score < settings.manual_do_trade_min_mtf_score or not htf_aligned or not structure_ok:
                raise ValueError(
                    f"Do Trade refused weak setup: {candidate} score {score:.2f}; needs fresh MTF + SMC/structure confirmation"
                )

        with SessionLocal() as db:
            self._authorize(db)
            capital = self._effective_capital(db)
            limits = self._limits(db)
            day_pnl = self._period_pnl(db, "day")
            week_pnl = self._period_pnl(db, "week")
            month_pnl = self._period_pnl(db, "month")

        deployable = capital * max(0.0, min(70.0, settings.capital_usage_pct, settings.manual_do_trade_capital_usage_pct)) / 100.0
        best = {
            "index": "SENSEX",
            "underlyingKey": underlying_key,
            "action": candidate,
            "underlyingPrice": underlying_price,
            "score": score,
            "signalPath": signal_path,
            "liveSignal": live_signal,
        }
        synthetic_demo = not bool(getattr(provider, "supports_option_chain", True))
        expiry = None
        if synthetic_demo:
            option = provider.synthetic_option_candidate(
                "SENSEX",
                underlying_key,
                candidate,
                best["underlyingPrice"],
            )
            lot_size = int(option.get("lotSize") or settings.sensex_lot_size)
            expiry = option.get("expiry")
        else:
            option, lot_size, expiry = self._real_option_candidate(provider, best, deployable)
            if not option:
                raise ValueError("Do Trade found no liquid/affordable option contract")
            if lot_size <= 0:
                raise ValueError("Selected option has invalid lot size")

        entry = float(option["ltp"])
        stop_distance = max(0.05, float(settings.manual_do_trade_stop_points))
        target_distance = max(stop_distance + 0.05, float(settings.manual_do_trade_target_points))
        stop = round(max(0.05, entry - stop_distance), 2)
        target = round(entry + target_distance, 2)

        lots_by_cash = floor(deployable / max(entry * lot_size, 0.01))
        hard_headroom = min(
            max(0.0, float(limits["daily"]) + float(day_pnl)),
            max(0.0, float(limits["weekly"]) + float(week_pnl)),
            max(0.0, float(limits["monthly"]) + float(month_pnl)),
        )
        # Whole-lot sizing includes the estimated stop exit cost and slippage.
        estimated_stop_fees = float(estimate_paper_costs(
            entry, stop, lot_size, exchange=exchange, synthetic=synthetic_demo,
        )["total"]) / max(1, lot_size)
        slippage_per_unit = max(0.05, entry * max(0.0, float(option.get("spreadPct") or 0)) / 100.0)
        effective_risk_per_unit = stop_distance + estimated_stop_fees + slippage_per_unit
        risk_budget = min(hard_headroom, min(capital, 40000.0) * 0.01)
        lots_by_loss_lock = floor(risk_budget / max(effective_risk_per_unit * lot_size, 0.01))
        lots = max(0, min(lots_by_cash, lots_by_loss_lock))
        qty = lots * lot_size
        if qty <= 0:
            raise ValueError(
                "Do Trade blocked: one whole lot does not fit available capital and remaining hard loss-lock headroom"
            )

        deployed = round(entry * qty, 2)
        initial_risk = round(stop_distance * qty, 2)
        chart_symbol = "BSE:SENSEX"
        chart_url = f"https://www.tradingview.com/chart/?symbol={quote(chart_symbol, safe='')}"
        llm_review = ollama_advisor.analyze_trade({
            "phase": "MANUAL_DO_TRADE_SHADOW_REVIEW",
            "index": "SENSEX",
            "direction": candidate,
            "signalScore": score,
            "strategy": "APEX_MANUAL_MTF_MOMENTUM",
            "frames": frames,
            "smc": smc,
            "evidence": analysis.get("evidence") or [],
            "fibonacci": analysis.get("fibonacci") or {},
            "entry": entry,
            "stop": stop,
            "target": target,
            "quantity": qty,
            "paperOnly": True,
            "instruction": "Advisory review only. Do not override deterministic freshness, structure or loss-lock gates.",
        })

        meta = {
            "strategy": "APEX_MANUAL_MTF_MOMENTUM",
            "learningArm": None,
            "displayName": option.get("displayName") or option["instrumentKey"],
            "contractName": option.get("displayName") or option["instrumentKey"],
            "priceSource": option.get("priceSource") or ("synthetic_estimate" if synthetic_demo else "exchange_option_chain"),
            "quoteTime": option.get("quoteTime") or now.isoformat(),
            "entryTime": now.isoformat(),
            "tradeStyle": "MANUAL_MOMENTUM_SCALP",
            "manualDoTrade": True,
            "carryForward": bool(
                settings.manual_do_trade_carry_forward
                and expiry
                and str(expiry)[:10] > now.date().isoformat()
            ),
            "carryForwardSource": "dashboard_do_trade_button",
            "carryForwardReason": (
                "eligible future-expiry contract"
                if settings.manual_do_trade_carry_forward and expiry and str(expiry)[:10] > now.date().isoformat()
                else "same-day/unknown expiry cannot carry"
            ),
            "stopModel": f"fixed {stop_distance:.0f}-point option-premium risk",
            "targetModel": f"fixed {target_distance:.0f}-point option-premium scalp target",
            "firstTarget": target,
            "runnerTarget": target,
            "partialBookPct": 0.0,
            "chartSymbol": chart_symbol,
            "chartUrl": chart_url,
            "ollamaReview": llm_review,
            "signalScore": round(score, 4),
            "rawSignalScore": round(score, 4),
            "entryReason": "MANUAL_DO_TRADE_MTF_SMC",
            "entryThreshold": settings.manual_do_trade_min_mtf_score,
            "smcOverride": True,
            "smc": smc,
            "mtfContinuation": analysis,
            "index": "SENSEX",
            "underlyingKey": underlying_key,
            "underlyingPrice": round(float(underlying_price), 2),
            "underlyingEntryTime": now.isoformat(),
            "contextKey": f"MANUAL|{(frames.get('5m') or {}).get('trend','UNKNOWN')}|{(frames.get('15m') or {}).get('trend','UNKNOWN')}",
            "context": {
                "trend1m": (frames.get("1m") or {}).get("trend"),
                "trend5m": (frames.get("5m") or {}).get("trend"),
                "trend15m": (frames.get("15m") or {}).get("trend"),
                "fibonacci": analysis.get("fibonacci") or {},
                "freshness": freshness,
            },
            "patterns": analysis.get("patterns") or {},
            "direction": candidate,
            "expiry": expiry,
            "strike": option["strike"],
            "selectionScore": option.get("selectionScore"),
            "spreadPct": option.get("spreadPct"),
            "delta": option.get("delta"),
            "initialRisk": initial_risk,
            "hardLossHeadroomAtEntry": round(hard_headroom, 2),
            "capitalAtEntry": round(capital, 2),
            "requestedCapitalUsagePct": settings.manual_do_trade_capital_usage_pct,
            "deployedCapital": deployed,
            "actualCapitalUsagePct": round(deployed / max(capital, 0.01) * 100, 2),
            "syntheticDemo": synthetic_demo,
        }
        if synthetic_demo:
            meta.update({
                "underlyingEntry": float(option["underlyingEntry"]),
                "syntheticEntryPremium": entry,
                "syntheticModel": "entryPremium + directional underlying move × fixed delta",
                "syntheticWarning": "Synthetic fallback only; this path is not used by the Dhan production market-data provider.",
            })

        sandbox = provider.place_sandbox_order(
            option["instrumentKey"],
            qty,
            "BUY",
            "apex-manual-do-trade",
        )
        meta["sandboxEntryOrderId"] = sandbox.get("orderId")

        with SessionLocal() as db:
            # Re-authorize immediately before commit to avoid opening after a concurrent lock/position change.
            self._authorize(db)
            trade = Trade(
                symbol=option["instrumentKey"],
                direction=candidate,
                entry=entry,
                stop=stop,
                target=target,
                quantity=qty,
                lot_size=lot_size,
                current_price=entry,
                pnl=0,
                status="OPEN",
                reason=json.dumps(meta, default=str),
            )
            db.add(trade)
            db.commit()
            db.refresh(trade)
            trade_data = self._trade_dict(trade)

        candle_time = freshness.get("candleTime")
        try:
            parsed_candle = datetime.fromisoformat(str(candle_time).replace("Z", "+00:00")) if candle_time else None
        except ValueError:
            parsed_candle = None
        try:
            observation = live_learning_service.observe({
                "index": "SENSEX",
                "underlyingPrice": best["underlyingPrice"],
                "action": candidate,
                "score": score,
                "chosenStrategy": "APEX_MANUAL_MTF_MOMENTUM",
                "context": meta["context"],
                "smc": smc,
                "patterns": meta["patterns"],
                "smcOverride": True,
                "entryReason": "MANUAL_DO_TRADE_MTF_SMC",
                "entryThreshold": settings.manual_do_trade_min_mtf_score,
            }, candle_time=parsed_candle)
            if observation.get("id"):
                live_learning_service.attach_trade(int(observation["id"]), int(trade.id))
        except Exception as exc:
            self._audit("learning.manual_do_trade_observation_error", {"tradeId": trade.id, "error": str(exc)})

        result = {
            "status": "EXECUTED",
            "trade": trade_data,
            "analysis": analysis,
            "freshness": freshness,
            "sandbox": sandbox,
            "danger": {
                "requestedCapitalUsagePct": settings.manual_do_trade_capital_usage_pct,
                "actualCapitalUsagePct": meta["actualCapitalUsagePct"],
                "deployedCapital": deployed,
                "initialRisk": initial_risk,
                "stopPoints": stop_distance,
                "targetPoints": target_distance,
                "carryForward": meta["carryForward"],
            },
        }
        self.state.last_manual_do_trade = {
            "at": now.isoformat(),
            "status": "EXECUTED",
            "tradeId": trade.id,
            "direction": candidate,
            "score": round(score, 4),
            "deployedCapital": deployed,
            "initialRisk": initial_risk,
        }
        self._audit("trade.manual_do_trade_opened", result)
        push_notification_service.notify_trade_opened_async(trade_data)
        return result

    def automation_cycle(self, provider) -> dict:
        self.state.last_cycle_at = datetime.now(timezone.utc).isoformat()
        self.state.last_error = None
        phase = self._market_phase()
        decision: dict = {"phase": phase, "action": "NO_TRADE", "provider": provider.status()}
        try:
            # Learning maintenance is advisory/background work. A transient database
            # timeout must not prevent the live market scanner from collecting signals.
            # Execution remains fail-closed later because risk authorization and trade
            # persistence still require a healthy database.
            try:
                decision["learningMaintenance"] = {
                    "status": "COMPLETED",
                    "result": adaptive_learner.learn(),
                }
            except Exception as exc:
                decision["learningMaintenance"] = {
                    "status": "DEGRADED",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                }
            try:
                decision["postTradeReviewsQueued"] = live_learning_service.queue_unreviewed_closed_trades(limit=1)
            except Exception as exc:
                decision["postTradeReviewQueue"] = {
                    "status": "DEGRADED",
                    "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                }
            now_ist = datetime.now(IST)
            today_key = now_ist.date().isoformat()
            hm = now_ist.strftime("%H:%M")
            if (
                settings.learning_worker_enabled
                and now_ist.weekday() < 5
                and settings.premarket_plan_time <= hm < settings.market_open_time
                and self.state.last_premarket_learning_date != today_key
            ):
                decision["premarketLearning"] = learning_worker.run_cycle(provider, force=True)
                self.state.last_premarket_learning_date = today_key
            if (
                settings.learning_worker_enabled
                and now_ist.weekday() < 5
                and settings.stop_new_trade_time <= hm < settings.market_close_time
                and self.state.last_postmarket_learning_date != today_key
            ):
                decision["postmarketLearning"] = learning_worker.run_cycle(provider, force=True)
                self.state.last_postmarket_learning_date = today_key

            if (
                settings.premarket_research_enabled
                and provider.market_ready
                and now_ist.weekday() < 5
                and now_ist.strftime("%H:%M") >= settings.premarket_plan_time
                and self.state.last_premarket_date != now_ist.date().isoformat()
            ):
                decision["premarketResearch"] = self.run_premarket_research(provider)

            if (
                provider.market_ready
                and now_ist.weekday() < 5
                and now_ist.strftime("%H:%M") >= settings.daily_research_time
            ):
                decision["research"] = adaptive_learner.daily_research(provider)

            exits = (
                self.monitor_open_positions(provider, phase)
                if provider.market_ready or self.state.killed or phase["forceExit"]
                else []
            )
            decision["exits"] = exits

            ranked: list[dict] = []
            live_observations: list[dict] = []
            if provider.market_ready and now_ist.weekday() < 5 and phase.get("liveScan", False):
                with SessionLocal() as db:
                    observation_capital = self._effective_capital(db)
                ranked, live_observations = self._scan_and_observe(provider, observation_capital)
                decision["liveObservations"] = live_observations
                decision["signals"] = ranked
                self._attach_trade_finder_intelligence(decision, ranked)

            risk = self.risk_snapshot()
            if risk["monthlyTargetLocked"]:
                if risk["openPositions"]:
                    decision["monthlyTargetFlatten"] = self.force_flatten(provider, "monthly profit target reached")
                self.state.mode = "SAFE"
                decision["reason"] = "monthly profit target reached; SAFE lock until next month"
                self.state.last_decision = decision
                return decision
            with SessionLocal() as db:
                day_realized_pnl = self._period_pnl(db, "day")
            if day_realized_pnl >= 1500.0:
                decision["reason"] = "daily ₹1500 realized profit target reached; no more entries today"
                decision["dailyProfitTargetReached"] = True
                self.state.last_decision = decision
                return decision
            if self.state.killed:
                decision["reason"] = "kill switch active"
                self.state.last_decision = decision
                return decision
            if self.state.mode != "PAPER" or not settings.auto_trading_enabled:
                decision["reason"] = "automation disabled or mode is not PAPER"
                self.state.last_decision = decision
                return decision
            if not provider.market_ready:
                decision["reason"] = "market data provider is not ready"
                self.state.last_decision = decision
                return decision
            if not phase["newTrades"]:
                decision["reason"] = phase["reason"]
                decision["executionGate"] = {"status": "BLOCKED", "stage": "MARKET_PHASE", "reason": phase["reason"]}
                self.state.last_decision = decision
                return decision

            with SessionLocal() as db:
                capital = self._effective_capital(db)
                deployable = capital * min(90.0, max(0.0, settings.capital_usage_pct)) / 100

            if not ranked:
                ranked, live_observations = self._scan_and_observe(provider, capital)
                decision["liveObservations"] = live_observations
                decision["signals"] = ranked
                self._attach_trade_finder_intelligence(decision, ranked)

            # Compare all active indices; the central selector deploys at most one PAPER candidate.
            decision["executionStrategy"] = "APEX_MULTI_INDEX_EMA9_21_PULLBACK_SCALP"
            decision["setupStatus"] = "SEARCHING"
            try:
                with SessionLocal() as db:
                    self._authorize(db)
            except ValueError as exc:
                reason = str(exc)
                decision["reason"] = reason
                decision["setupStatus"] = "RISK_BLOCKED"
                decision["executionGate"] = {
                    "status": "BLOCKED", "stage": "RISK_AUTHORIZATION", "reason": reason,
                }
                self.state.last_decision = decision
                return decision

            market_selection, selected_entry = build_multi_index_selection(
                self, provider, ranked, capital, settings, datetime.now(IST)
            )
            decision["marketSelection"] = market_selection
            if not selected_entry:
                directional = [row for row in ranked if row.get("action") in {"CE", "PE"}]
                decision["reason"] = market_selection["reason"]
                decision["setupStatus"] = "NO_ELIGIBLE_INDEX" if directional else "NO_SETUP_FOUND"
                decision["scalpScan"] = {
                    "status": "NO_ENTRY",
                    "strategy": "APEX_MULTI_INDEX_EMA9_21_PULLBACK_SCALP",
                    "directionalCandidates": len(directional),
                    "selectedIndex": None,
                    "blockedBy": [
                        blocker
                        for row in market_selection.get("candidates", [])
                        for blocker in (row.get("blockers") or [])
                    ][:12],
                }
                decision["executionGate"] = {
                    "status": "BLOCKED", "stage": "MULTI_INDEX_SELECTION",
                    "reason": decision["reason"], "details": market_selection,
                }
                self.state.last_decision = decision
                return decision

            best = selected_entry["signal"]
            option = selected_entry["option"]
            lot_size = int(selected_entry["lotSize"])
            expiry = selected_entry.get("expiry")
            synthetic_demo = bool(selected_entry.get("syntheticDemo"))
            exchange = "BSE" if str(best.get("index") or "").upper() == "SENSEX" else "NSE"
            decision["setupStatus"] = "SETUP_FOUND"
            decision["selectedIndex"] = best.get("index")
            decision["marketIntelligence"] = best.get("marketIntelligence") or {}
            ask_price = float(option.get("ask") or 0.0)
            entry = ask_price if ask_price > 0 else float(option["ltp"])
            entry_price_source = "BEST_ASK" if ask_price > 0 else "LTP_FALLBACK"
            decision["optionCandidate"] = {
                "status": "SELECTED_FOR_PAPER_ENTRY",
                "direction": best.get("action"),
                "exchange": exchange,
                "underlying": best.get("index"),
                "contract": option.get("displayName") or option.get("instrumentKey"),
                "instrumentKey": option.get("instrumentKey"),
                "expiry": expiry,
                "strike": option.get("strike"),
                "moneyness": option.get("moneyness"),
                "premium": round(entry, 2),
                "lastTradedPremium": option.get("ltp"),
                "entryPriceSource": entry_price_source,
                "bid": option.get("bid"),
                "ask": option.get("ask"),
                "lotSize": int(lot_size or 0),
                "lotValue": round(entry * int(lot_size or 0), 2),
                "volume": option.get("volume"),
                "oi": option.get("oi"),
                "delta": option.get("delta"),
                "gamma": option.get("gamma"),
                "theta": option.get("theta"),
                "iv": option.get("iv"),
                "estimatedPremiumLoss": option.get("estimatedPremiumLoss"),
                "structureRiskPct": option.get("structureRiskPct"),
                "thetaBurnPct": option.get("thetaBurnPct"),
                "spreadPct": option.get("spreadPct"),
                "filterTier": option.get("filterTier"),
                "quoteTime": option.get("quoteTime") or datetime.now(IST).isoformat(),
            }
            strategy_name = str(best.get("chosenStrategy") or best.get("strategy") or "")
            is_scalp = "SCALP" in strategy_name.upper()
            if not is_scalp:
                decision.update({
                    "action": "NO_TRADE",
                    "reason": "SCALPING_ONLY_POLICY",
                    "blockedBy": ["SWING_STRATEGY_DISABLED"],
                    "strategy": strategy_name,
                })
                self.state.last_decision = decision
                return decision
            delta = max(0.05, abs(float(option.get("delta") or settings.target_delta)))
            gamma = abs(float(option.get("gamma") or 0.0))
            theta = abs(float(option.get("theta") or 0.0))
            previous_low = float(best.get("previousLow") or best["underlyingPrice"])
            previous_high = float(best.get("previousHigh") or best["underlyingPrice"])
            spot = float(best["underlyingPrice"])
            buffer_points = max(0.0, settings.paper_stop_buffer_points)
            market_context = best.get("marketContext") or {}
            atr_pct = max(0.0, float(market_context.get("atrPct") or 0.0))
            underlying_atr_points = spot * atr_pct / 100.0
            underlying_stop_plan = calculate_underlying_stop_distance(
                best["action"], spot, previous_low, previous_high, buffer_points,
                underlying_atr_points, settings.multi_index_min_stop_atr,
            )
            underlying_structure_distance = float(underlying_stop_plan["distancePoints"])
            spread_pct = max(0.0, float(option.get("spreadPct") or 0.0))
            option_stop_plan = calculate_option_premium_stop_distance(
                entry, delta, gamma, theta, underlying_structure_distance,
                settings.option_expected_hold_minutes, spread_pct,
                settings.minimum_stop_spread_multiple,
            )
            delta_component = option_stop_plan["deltaPoints"]
            gamma_component = option_stop_plan["gammaPoints"]
            theta_component = option_stop_plan["thetaPoints"]
            structure_distance = option_stop_plan["greekDistancePoints"]
            stop_distance = round(float(option_stop_plan["distancePoints"]), 2)
            stop = round(max(0.05, entry - stop_distance), 2)
            stop_distance = round(entry - stop, 2)
            spread_points = float(option_stop_plan["spreadPoints"])
            execution_buffer = float(option_stop_plan["spreadFloorPoints"])
            decision["riskPlan"] = {
                "underlyingStop": underlying_stop_plan,
                "optionPremiumStop": option_stop_plan,
                "stopPoints": stop_distance,
                "stopPrice": stop,
                "stopPolicy": "ATR_FLOORED_STRUCTURE_PLUS_GREEKS_AND_SPREAD",
            }
            if stop_distance <= 0.0 or stop_distance >= entry:
                reason = "INVALID_NET_STOP_DISTANCE"
                decision.update({
                    "action": "NO_TRADE", "reason": reason,
                    "executionGate": self._mark_signal_block(
                        live_observations, best, stage="SCALP_TARGET_RISK",
                        reason=reason, details={"stopPoints": stop_distance, "entry": entry},
                    ),
                })
                self.state.last_decision = decision
                return decision
            if is_scalp and stop_distance > float(settings.scalp_max_stop_points):
                reason = "STRUCTURE_STOP_EXCEEDS_MAX_PREMIUM_RISK"
                decision.update({
                    "action": "NO_TRADE", "reason": reason,
                    "executionGate": self._mark_signal_block(
                        live_observations, best, stage="SCALP_TARGET_RISK",
                        reason=reason, details={
                            "stopPoints": stop_distance,
                            "maxStopPoints": settings.scalp_max_stop_points,
                            "underlyingStop": underlying_stop_plan,
                            "optionPremiumStop": option_stop_plan,
                        },
                    ),
                })
                self.state.last_decision = decision
                return decision
            with SessionLocal() as db:
                limits = self._limits(db)
                day_pnl = self._period_pnl(db, "day")
                week_pnl = self._period_pnl(db, "week")
                month_pnl = self._period_pnl(db, "month")
                hard_headroom = min(
                    max(0.0, limits["daily"] + day_pnl),
                    max(0.0, limits["weekly"] + week_pnl),
                    max(0.0, limits["monthly"] + month_pnl),
                )
                per_trade_budget = min(
                    hard_headroom,
                    max(0.0, float(limits["perTrade"])),
                    max(0.0, deployable * settings.paper_net_stop_pct_of_deployed / 100.0),
                )
                lots_cash = floor(deployable / max(entry * lot_size, 0.01))
                estimated_stop_fees = float(estimate_paper_costs(
                    entry, stop, lot_size, exchange=exchange, synthetic=synthetic_demo,
                )["total"]) / max(1, lot_size)
                slippage_per_unit = max(0.05, entry * max(0.0, float(option.get("spreadPct") or 0)) / 100.0)
                effective_risk_per_unit = stop_distance + estimated_stop_fees + slippage_per_unit
                lots_risk = floor(per_trade_budget / max(effective_risk_per_unit * lot_size, 0.01))
                qty = max(0, min(lots_cash, lots_risk)) * lot_size
                risk_limit = per_trade_budget
                sizing_details = {"cashLots": max(0, lots_cash), "riskLots": max(0, lots_risk), "selectedLots": qty // lot_size, "cashBudget": round(deployable, 2), "riskBudget": round(per_trade_budget, 2), "slippagePerUnit": round(slippage_per_unit, 2), "feesPerUnit": round(estimated_stop_fees, 2), "netTargetPct": settings.paper_net_target_pct_of_deployed, "netStopPct": settings.paper_net_stop_pct_of_deployed}
                # Keep the structure-derived stop fixed. If exact charges exceed the
                # rupee risk budget, reduce whole lots instead of tightening the SL.
                while qty > 0:
                    trial_costs = estimate_paper_costs(
                        entry, stop, qty, exchange=exchange, synthetic=synthetic_demo,
                    )
                    trial_net_stop = (stop - entry) * qty - float(trial_costs["total"])
                    if trial_net_stop >= -risk_limit - 1.0:
                        break
                    qty -= lot_size
                sizing_details["selectedLots"] = qty // lot_size
            if qty <= 0:
                one_lot_risk = round(max(0.0, entry - stop) * lot_size, 2)
                one_lot_cost = round(entry * lot_size, 2)
                if one_lot_risk > float(risk_limit):
                    stage = "RISK_LOT"
                    reason = f"one index lot risks ₹{one_lot_risk:.2f}, above per-trade limit ₹{float(risk_limit):.2f}"
                elif one_lot_cost > float(deployable):
                    stage = "CAPITAL_LOT"
                    reason = f"one index lot costs ₹{one_lot_cost:.2f}, above deployable capital ₹{float(deployable):.2f}"
                else:
                    stage = "RISK_CAPITAL"
                    reason = "one valid paper lot does not fit current capital/risk budget"
                decision["reason"] = reason
                decision["executionGate"] = self._mark_signal_block(
                    live_observations,
                    best,
                    stage=stage,
                    reason=reason,
                    details={
                        "entry": round(entry, 2),
                        "stop": round(stop, 2),
                        "stopPoints": round(max(0.0, entry - stop), 2),
                        "lotSize": lot_size,
                        "oneLotRisk": one_lot_risk,
                        "riskLimit": round(float(risk_limit), 2),
                        "oneLotCost": one_lot_cost,
                        "deployableCapital": round(float(deployable), 2),
                    },
                )
                self.state.last_decision = decision
                return decision

            deployed_capital = round(entry * qty, 2)
            net_target_budget = deployed_capital * settings.paper_net_target_pct_of_deployed / 100.0
            # The stop is a market-structure invalidation, not a percentage clamp.
            # The deterministic rupee budget controls quantity; it never compresses SL.
            net_stop_budget = risk_limit

            target_distance = calculate_scalp_target_distance(
                entry, stop_distance, settings.paper_net_target_pct_of_deployed,
                settings.reward_risk_ratio, settings.scalp_min_target_points,
                settings.scalp_max_target_points,
            )
            if target_distance is None:
                reason = "REQUIRED_REWARD_RISK_TARGET_EXCEEDS_SCALP_MAX"
                decision.update({
                    "action": "NO_TRADE", "reason": reason,
                    "executionGate": self._mark_signal_block(
                        live_observations, best, stage="SCALP_TARGET_RISK",
                        reason=reason, details={
                            "stopPoints": stop_distance,
                            "minimumRewardRisk": settings.reward_risk_ratio,
                            "minimumTargetPoints": settings.scalp_min_target_points,
                            "maximumTargetPoints": settings.scalp_max_target_points,
                        },
                    ),
                })
                self.state.last_decision = decision
                return decision

            # Solve target prices iteratively because transaction charges depend on exit turnover.
            for _ in range(8):
                target = round(entry + target_distance, 2)
                target_costs = estimate_paper_costs(
                    entry, target, qty, exchange=exchange, synthetic=synthetic_demo,
                )
                target_distance = max(
                    target_distance,
                    (net_target_budget + float(target_costs["total"])) / qty,
                )
            target = round(entry + target_distance, 2)
            target_costs = estimate_paper_costs(
                entry, target, qty, exchange=exchange, synthetic=synthetic_demo,
            )
            expected_target_net = round((target - entry) * qty - float(target_costs["total"]), 2)

            stop = round(max(0.05, entry - stop_distance), 2)
            stop_costs = estimate_paper_costs(
                entry, stop, qty, exchange=exchange, synthetic=synthetic_demo,
            )
            expected_stop_net = round((stop - entry) * qty - float(stop_costs["total"]), 2)
            if target_distance > settings.scalp_max_target_points:
                reason = "NET_TARGET_EXCEEDS_SCALP_MAX_AFTER_COSTS"
                decision.update({
                    "action": "NO_TRADE", "reason": reason,
                    "executionGate": self._mark_signal_block(
                        live_observations, best, stage="SCALP_TARGET_RISK",
                        reason=reason, details={
                            "targetPoints": round(target_distance, 2),
                            "maximumTargetPoints": settings.scalp_max_target_points,
                        },
                    ),
                })
                self.state.last_decision = decision
                return decision
            if expected_target_net < net_target_budget - 1.0 or expected_stop_net < -net_stop_budget - 1.0:
                reason = "NET_TARGET_STOP_UNACHIEVABLE_AFTER_COSTS"
                decision.update({
                    "action": "NO_TRADE", "reason": reason,
                    "executionGate": self._mark_signal_block(
                        live_observations, best, stage="SCALP_NET_PNL",
                        reason=reason, details={
                            "deployedCapital": deployed_capital,
                            "targetBudget": round(net_target_budget, 2),
                            "expectedTargetNet": expected_target_net,
                            "stopBudget": round(net_stop_budget, 2),
                            "expectedStopNet": expected_stop_net,
                            "targetCosts": target_costs,
                            "stopCosts": stop_costs,
                        },
                    ),
                })
                self.state.last_decision = decision
                return decision
            initial_risk = round((entry - stop) * qty, 2)
            context = best.get("context") or {}
            chart_symbol = "BSE:SENSEX" if best["index"] == "SENSEX" else ("NSE:BANKNIFTY" if best["index"] == "BANKNIFTY" else "NSE:NIFTY")
            chart_url = f"https://www.tradingview.com/chart/?symbol={quote(chart_symbol, safe='')}"
            llm_review = ollama_advisor.analyze_trade({
                "index": best["index"],
                "direction": best["action"],
                "signalScore": best["score"],
                "strategy": strategy_name,
                "context": context,
                "patterns": best.get("patterns"),
                "underlyingPrice": best["underlyingPrice"],
                "previousCandleLow": previous_low,
                "previousCandleHigh": previous_high,
                "entry": entry,
                "stop": stop,
                "target": target,
                "quantity": qty,
                "lotSize": lot_size,
                "paperOnly": True,
            })
            meta = {
                "strategy": strategy_name,
                "learningArm": best.get("learningArm") or strategy_name,
                "displayName": option.get("displayName") or option["instrumentKey"],
                "contractName": option.get("displayName") or option["instrumentKey"],
                "priceSource": option.get("priceSource") or ("synthetic_estimate" if synthetic_demo else "exchange_option_chain"),
                "quoteTime": option.get("quoteTime") or datetime.now(IST).isoformat(),
                "entryPriceSource": entry_price_source,
                "entryBid": float(option.get("bid") or 0.0),
                "entryAsk": ask_price,
                "lastTradedPremium": float(option.get("ltp") or entry),
                "entryTime": datetime.now(IST).isoformat(),
                "tradeStyle": "SCALP" if is_scalp else "SWING",
                "stopModel": "ATR-floored swing structure mapped through delta/gamma/theta with spread buffer; whole-lot quantity reduced to fit rupee risk; stop never compressed to fit capital",
                "previousCandleLow": previous_low,
                "previousCandleHigh": previous_high,
                "structureStopDistance": round(stop_distance, 2),
                "initialStop": stop,
                "initialTarget": target,
                "initialStopDistance": round(entry - stop, 2),
                "stopPlan": {"underlying": underlying_stop_plan, "optionPremium": option_stop_plan},
                "stopRiskBudgetRupees": round(net_stop_budget, 2),
                "expectedStopNet": expected_stop_net,
                "expectedTargetNet": expected_target_net,
                "optionFilterTier": option.get("filterTier", "STRICT"),
                "moneyness": option.get("moneyness", "UNKNOWN"),
                "atmStrike": option.get("atmStrike"),
                "lotSizing": sizing_details,
                "paperRiskPctOfDeployed": settings.paper_net_stop_pct_of_deployed,
                "netTargetPctOfDeployed": settings.paper_net_target_pct_of_deployed,
                "netStopPctOfDeployed": settings.paper_net_stop_pct_of_deployed,
                "deployedCapital": deployed_capital,
                "plannedNetTarget": round(net_target_budget, 2),
                "expectedNetAtTarget": expected_target_net,
                "plannedNetStop": round(net_stop_budget, 2),
                "expectedNetAtStop": expected_stop_net,
                "estimatedTargetCosts": target_costs,
                "estimatedStopCosts": stop_costs,
                "exchange": exchange,
                "paperScalpPolicy": {"maxAllocationPct": min(90.0, max(0.0, settings.capital_usage_pct)), "maxRiskRupees": round(per_trade_budget, 2), "maxDailyTrades": min(settings.max_trades_per_day, 5), "target": "net_2.5pct_deployed_after_estimated_charges", "stop": "ATR_floored_structure_stop; whole_lot_quantity_sized_to_rupee_risk_budget"},
                "paperStopBufferPoints": buffer_points,
                "remainingLossHeadroomAtEntry": round(hard_headroom, 2),
                "firstTarget": target,
                "runnerTarget": target,
                "partialBookPct": 0.0 if is_scalp else settings.swing_partial_pct,
                "pullbackEntryPoints": settings.scalp_entry_pullback_points if is_scalp else 0.0,
                "chartSymbol": chart_symbol,
                "chartUrl": chart_url,
                "ollamaReview": llm_review,
                "signalScore": best["score"],
                "rawSignalScore": best.get("rawSignalScore", best["score"]),
                "neural": best.get("neural") or {},
                "neuralBlendWeight": best.get("neuralBlendWeight", 0.0),
                "entryReason": best.get("entryReason", "STANDARD_SIGNAL"),
                "entryThreshold": best.get("entryThreshold", settings.signal_min_score),
                "smcOverride": bool(best.get("smcOverride")),
                "smc": best.get("smc") or {},
                "index": best["index"],
                "underlyingKey": best["underlyingKey"],
                "underlyingPrice": round(float(best["underlyingPrice"]), 2),
                "underlyingEntryTime": datetime.now(IST).isoformat(),
                "contextKey": context.get("key", "UNKNOWN"),
                "context": context,
                "patterns": best.get("patterns"),
                "direction": best["action"],
                "expiry": expiry,
                "strike": option["strike"],
                "selectionScore": option["selectionScore"],
                "spreadPct": option["spreadPct"],
                "delta": option["delta"],
                "gamma": option.get("gamma"),
                "theta": option.get("theta"),
                "iv": option.get("iv"),
                "estimatedPremiumLossToStructure": option.get("estimatedPremiumLoss"),
                "structureRiskPct": option.get("structureRiskPct"),
                "thetaBurnPct": option.get("thetaBurnPct"),
                "underlyingStructureDistance": round(underlying_structure_distance, 2),
                "underlyingAtrPoints": round(underlying_atr_points, 2),
                "initialRisk": initial_risk,
                "riskLimit": round(risk_limit, 2),
                "capitalAtEntry": round(capital, 2),
                "syntheticDemo": synthetic_demo,
            }
            if synthetic_demo:
                meta.update({
                    "underlyingEntry": float(option["underlyingEntry"]),
                    "syntheticEntryPremium": entry,
                    "syntheticModel": "entryPremium + directional underlying move × fixed delta",
                    "syntheticWarning": "Strategy demo only; not real NSE option premium, Greeks, spread or exchange lot execution.",
                })

            sandbox = provider.place_sandbox_order(
                option["instrumentKey"],
                qty,
                "BUY",
                f"apex-entry-{best['index'].lower()}",
            )
            meta["sandboxEntryOrderId"] = sandbox.get("orderId")
            trade = self.open_paper_trade({
                "symbol": option["instrumentKey"],
                "direction": best["action"],
                "entry": entry,
                "stop": stop,
                "target": target,
                "lot_size": lot_size,
                "quantity": qty,
                "reason": json.dumps(meta),
            })
            if live_observations:
                matched = next((x for x in live_observations if x.get("instrument") == best.get("index") and x.get("action") == best.get("action")), live_observations[0])
                live_learning_service.attach_trade(int(matched["id"]), int(trade["id"]))
                meta["liveObservationId"] = matched["id"]
            decision.update({
                "action": best["action"],
                "trade": trade,
                "option": option,
                "sandbox": sandbox,
                "meta": meta,
                "executionGate": {
                    "status": "EXECUTED",
                    "stage": "PAPER_OPEN",
                    "reason": "paper trade opened",
                    "details": {"tradeId": trade.get("id"), "quantity": qty, "lotSize": lot_size},
                },
            })
            if synthetic_demo:
                decision["warning"] = "Synthetic fallback pricing is not real exchange option execution."
            self._audit("automation.trade_decision", decision)
        except ValueError as exc:
            decision["reason"] = str(exc)
            if not decision.get("executionGate"):
                best_signal = locals().get("best")
                signal_rows = locals().get("live_observations") or []
                if isinstance(best_signal, dict) and best_signal.get("action") in {"CE", "PE"}:
                    decision["executionGate"] = self._mark_signal_block(
                        signal_rows, best_signal, stage="ORDER_VALIDATION", reason=str(exc))
                else:
                    decision["executionGate"] = {"status": "BLOCKED", "stage": "ORDER_VALIDATION", "reason": str(exc)}
        except Exception as exc:
            self.state.last_error = str(exc)
            decision["reason"] = f"safe failure: {exc}"
            try:
                current_best = locals().get("best")
                current_observations = locals().get("live_observations") or []
                if isinstance(current_best, dict) and current_best.get("action") in {"CE", "PE"}:
                    decision["executionGate"] = self._mark_signal_block(
                        current_observations,
                        current_best,
                        stage="EXECUTION_ERROR",
                        reason=str(exc),
                    )
            except Exception:
                pass
            self._audit("automation.error", {"error": str(exc)})
        self.state.last_decision = decision
        return decision

    @staticmethod
    def _trade_dict(t: Trade) -> dict:
        try:
            meta = json.loads(t.reason or "{}")
        except json.JSONDecodeError:
            meta = {"note": t.reason}
        return {
            "id": t.id,
            "symbol": t.symbol,
            "direction": t.direction,
            "entry": t.entry,
            "stop": t.stop,
            "target": t.target,
            "quantity": t.quantity,
            "lotSize": t.lot_size,
            "currentPrice": t.current_price,
            "pnl": t.pnl,
            "grossPnl": meta.get("grossPnl", t.pnl),
            "estimatedCharges": meta.get("estimatedCharges", 0.0),
            "costModel": meta.get("costModel", {}),
            "status": t.status,
            "meta": meta,
            "openedAt": t.opened_at.isoformat() if t.opened_at else None,
            "closedAt": t.closed_at.isoformat() if t.closed_at else None,
            "chartUrl": meta.get("chartUrl") or ("https://www.tradingview.com/chart/?symbol=BSE%3ASENSEX" if str(meta.get("index") or "").upper() == "SENSEX" else None),
            "chartSymbol": meta.get("chartSymbol") or ("BSE:SENSEX" if str(meta.get("index") or "").upper() == "SENSEX" else None),
            "displayName": meta.get("displayName") or meta.get("contractName") or t.symbol,
            "expiry": meta.get("expiry"),
            "strike": meta.get("strike"),
            "priceSource": meta.get("priceSource"),
            "quoteTime": meta.get("quoteTime"),
        }

    def status(self, broker: dict, market: dict | None = None) -> dict:
        return {
            "project": "APEX Algo AI",
            "mode": self.state.mode,
            "liveOrdersAllowed": False,
            "killSwitch": self.state.killed,
            "patternReferences": pattern_reference_service.snapshot(),
            "automation": {
                "enabled": settings.auto_trading_enabled,
                "running": self.state.automation_running,
                "lastCycleAt": self.state.last_cycle_at,
                "scanLoop": {
                    "running": self.state.automation_running,
                    "intervalSeconds": max(15, settings.auto_scan_interval_seconds),
                    "lastAttemptAt": self.state.last_cycle_at,
                    "lastCompletedAt": self.state.last_cycle_completed_at,
                    "nextScanAt": self.state.next_scan_at,
                    "state": (
                        "RETRYING_STALE_FEED"
                        if self.state.automation_running and any(
                            str((row or {}).get("state") or "").upper() in {"STALE", "MISSING", "INVALID_TIMESTAMP"}
                            for row in (self.state.market_freshness or {}).values()
                        )
                        else "RUNNING" if self.state.automation_running else "STOPPED"
                    ),
                },
                "positionMonitor": {
                    "running": self.state.position_monitor_running,
                    "intervalSeconds": settings.position_monitor_interval_seconds,
                    "lastUpdateAt": self.state.last_position_update_at,
                },
                "lastDecision": self.state.last_decision,
                "lastError": self.state.last_error,
                "tradeWindow": f"{settings.trade_start_time}-{settings.stop_new_trade_time}",
                "forceExit": settings.force_exit_time,
                "researchTime": settings.daily_research_time,
                "premarketResearchTime": settings.premarket_plan_time,
                "learningWindow": f"{settings.learning_worker_window_start_time}-{settings.learning_worker_window_end_time}",
                "entryPolicy": {
                    "strategy": "APEX_EMA9_21_PULLBACK_SCALP",
                    "emaFast": 9, "emaSlow": 21,
                    "requiredSmc": "EMA21_PULLBACK_CONFIRMATION",
                    "scalpTargetMinPoints": settings.scalp_min_target_points,
                    "scalpTargetMaxPoints": settings.scalp_max_target_points,
                    "standardMinScore": settings.signal_min_score,
                    "smcOverrideMinScore": settings.smc_override_min_score,
                    "smcOverrideRule": "EMA9/EMA21 pullback + confirmation candle; neural model is advisory/shadow and cannot override execution rules",
                    "maxLiveCandleAgeSeconds": settings.live_trade_candle_max_age_seconds,
                    "staleDataPolicy": "NO_TRADE; stale candles never reach score/SMC execution gates",
                },
                "marketDataFreshness": self.state.market_freshness or {},
                "manualDoTrade": self.manual_do_trade_status(),
            },
            "marketResearch": self.state.market_research or {},
            "broker": broker,
            "market": market or {},
            "risk": self.risk_snapshot(),
            "performance": self.performance_snapshot(),
            "learning": adaptive_learner.snapshot(),
            "learningWorker": learning_worker.snapshot(),
            "liveLearning": live_learning_service.snapshot(),
            "researchIntelligence": research_engine.snapshot(),
            "neuralModel": neural_model_service.snapshot(),
            "datasetModel": dataset_model_service.snapshot(),
            "ollama": {
                "enabled": ollama_advisor.configured,
                "configured": ollama_advisor.configured,
                "provider": ollama_advisor.provider,
                "model": ollama_advisor.model,
                "webSearchEnabled": settings.ollama_web_search_enabled,
                "role": "advisory research/review only; hard risk remains deterministic",
            },
            "llm": {
                "configured": ollama_advisor.configured,
                "provider": ollama_advisor.provider,
                "model": ollama_advisor.model,
                "freeQuotaAware": ollama_advisor.provider == "openrouter",
            },
            "llmDiagnostics": ollama_advisor.snapshot(),
        }


trading_engine = TradingEngine()
