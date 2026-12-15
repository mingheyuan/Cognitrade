from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from research_system.runtime import (
    VeighNaRuntime,
    localize_runtime_error,
    record_runtime_failure,
)

_MICRO = Decimal("0.000001")
_DEFAULT_HALF_SPREAD = Decimal("0.0005")


@dataclass(frozen=True)
class PaperMatch:
    status: str
    fill_price: Decimal | None
    bid_price: Decimal
    ask_price: Decimal
    engine: str


class VeighNaPaperAdapter(VeighNaRuntime):
    """Headless adapter around VeighNa PaperAccount's official crossing logic.

    PaperAccount intentionally does not calculate cash. Cognitrade therefore
    delegates order/tick modelling and price crossing to VeighNa while keeping
    cash, fees, A-share lot rules and T+1 settlement in its audited SQLite
    ledger.
    """

    def __init__(
        self,
        *,
        half_spread: Decimal = _DEFAULT_HALF_SPREAD,
        runtime_root: Path | None = None,
    ) -> None:
        self.half_spread = Decimal(half_spread)
        super().__init__(runtime_root)

    def match(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str,
        quote: dict[str, Any],
        limit_price: Decimal | None = None,
        moment: datetime | None = None,
    ) -> PaperMatch:
        latest = self._decimal(quote.get("latest_price"))
        bid = self._positive_decimal(quote.get("bid_price_1"))
        ask = self._positive_decimal(quote.get("ask_price_1"))
        bid = bid or (latest * (Decimal("1") - self.half_spread))
        ask = ask or (latest * (Decimal("1") + self.half_spread))
        bid = bid.quantize(_MICRO, rounding=ROUND_HALF_UP)
        ask = ask.quantize(_MICRO, rounding=ROUND_HALF_UP)

        if self._available:
            try:
                return self._match_with_veighna(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    order_type=order_type,
                    limit_price=limit_price,
                    bid=bid,
                    ask=ask,
                    latest=latest,
                    moment=moment or datetime.now(UTC),
                )
            except Exception as exc:  # noqa: BLE001 - Isolate the third-party crossing engine for this order.
                record_runtime_failure("paper.native_match", exc)
                # A framework import/runtime issue must not make the paper
                # account unusable. The status endpoint exposes the fallback.
                self._available = False
                self._load_error = localize_runtime_error(exc, fallback="VeighNa 撮合依赖加载失败。")

        return self._compatible_match(
            side=side,
            order_type=order_type,
            limit_price=limit_price,
            bid=bid,
            ask=ask,
        )

    def _match_with_veighna(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: Decimal | None,
        bid: Decimal,
        ask: Decimal,
        latest: Decimal,
        moment: datetime,
    ) -> PaperMatch:
        Direction = self._native["Direction"]
        Exchange = self._native["Exchange"]
        Offset = self._native["Offset"]
        OrderType = self._native["OrderType"]
        Product = self._native["Product"]
        ContractData = self._native["ContractData"]
        OrderRequest = self._native["OrderRequest"]
        TickData = self._native["TickData"]
        EVENT_TRADE = self._native["EVENT_TRADE"]
        PaperEngine = self._native["PaperEngine"]

        exchange = self._exchange(symbol, Exchange)
        direction = Direction.LONG if side == "buy" else Direction.SHORT
        offset = Offset.OPEN if side == "buy" else Offset.CLOSE
        vn_order_type = OrderType.MARKET if order_type == "market" else OrderType.LIMIT
        request = OrderRequest(
            symbol=symbol,
            exchange=exchange,
            direction=direction,
            type=vn_order_type,
            volume=quantity,
            price=float(limit_price or latest),
            offset=offset,
        )
        order = request.create_order_data("COGNITRADE", "PAPER")
        contract = ContractData(
            gateway_name="COGNITRADE",
            symbol=symbol,
            exchange=exchange,
            name=symbol,
            product=Product.EQUITY,
            size=1,
            pricetick=0.01,
            min_volume=100,
            net_position=True,
        )
        tick = TickData(
            gateway_name="COGNITRADE",
            symbol=symbol,
            exchange=exchange,
            datetime=moment,
            last_price=float(latest),
            bid_price_1=float(bid),
            ask_price_1=float(ask),
        )

        class _ContractLookup:
            @staticmethod
            def get_contract(_vt_symbol: str):
                return contract

        # Use real bound methods on a minimal PaperEngine subclass. Assigning
        # lambdas to an object created via object.__new__ worked for the
        # no-fill branch, but VeighNa's filled branch calls both methods as
        # instance methods and some releases reject the unbound shims.
        class _HeadlessPaperEngine(PaperEngine):
            def __init__(self) -> None:
                self.main_engine = _ContractLookup()
                self.trade_slippage = 0
                self.events: list[tuple[str, Any]] = []

            def put_event(self, event_type: str, data: object) -> None:
                self.events.append((event_type, data))

            def update_position(self, trade: object, current_contract: object) -> None:
                del trade, current_contract

        # Position and fund state remain in Cognitrade's audited SQLite
        # transaction; only VeighNa's official crossing function runs here.
        engine = _HeadlessPaperEngine()
        PaperEngine.cross_order(engine, order, tick)
        trade = next(
            (data for event_type, data in engine.events if event_type == EVENT_TRADE),
            None,
        )
        fill = (
            Decimal(str(trade.price)).quantize(_MICRO, rounding=ROUND_HALF_UP)
            if trade is not None
            else None
        )
        return PaperMatch(
            status="filled" if fill is not None else "pending",
            fill_price=fill,
            bid_price=bid,
            ask_price=ask,
            engine=self.engine_name,
        )

    def _compatible_match(
        self,
        *,
        side: str,
        order_type: str,
        limit_price: Decimal | None,
        bid: Decimal,
        ask: Decimal,
    ) -> PaperMatch:
        fill: Decimal | None = None
        if order_type == "market":
            fill = ask if side == "buy" else bid
        elif limit_price is not None:
            if side == "buy" and limit_price >= ask:
                fill = ask
            elif side == "sell" and limit_price <= bid:
                fill = bid
        return PaperMatch(
            status="filled" if fill is not None else "pending",
            fill_price=fill,
            bid_price=bid,
            ask_price=ask,
            engine="cognitrade-compatible",
        )

    @staticmethod
    def _exchange(symbol: str, exchange_type):
        if symbol.startswith(("4", "8", "92")):
            return exchange_type.BSE
        if symbol.startswith(("5", "6", "9")):
            return exchange_type.SSE
        return exchange_type.SZSE

    @staticmethod
    def _decimal(value: Any) -> Decimal:
        result = Decimal(str(value))
        if not result.is_finite() or result <= 0:
            raise ValueError("latest quote price 必须大于 0")
        return result

    @staticmethod
    def _positive_decimal(value: Any) -> Decimal | None:
        if value in (None, "") or isinstance(value, bool):
            return None
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            # Only parseable positive order-book levels may override the existing spread.
            record_runtime_failure("paper.book_level", exc)
            return None
        return result if result.is_finite() and result > 0 else None


__all__ = ["PaperMatch", "VeighNaPaperAdapter"]
