import hashlib
import hmac
import os
import time
from typing import Optional
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

API_KEY = os.getenv("BINANCE_FUTURES_TESTNET_API_KEY", "").strip()
API_SECRET = os.getenv("BINANCE_FUTURES_TESTNET_SECRET", "").strip()
BASE_URL = os.getenv(
    "BINANCE_FUTURES_BASE_URL", "https://fapi.binance.com"
).strip().rstrip("/")
APP_API_TOKEN = os.getenv("APP_API_TOKEN", "").strip()

app = FastAPI(title="Crypto Intel Pro - Binance Futures Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 5-second cache on read endpoints to prevent Binance -1003 IP rate-limit bans
_read_cache: dict = {}
CACHE_TTL_SECONDS = 5.0


def verify_app_token(x_api_token: Optional[str] = Header(default=None)) -> None:
    if APP_API_TOKEN and x_api_token != APP_API_TOKEN:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Invalid or missing X-API-TOKEN.",
        )


class TestOrderRequest(BaseModel):
    symbol: str = Field(default="BTCUSDT", description="Trading pair, e.g., BTCUSDT")
    side: str = Field(..., pattern="^(BUY|SELL)$")
    quantity: float = Field(..., gt=0)
    leverage: int = Field(default=2, ge=1, le=20, description="Leverage cap")
    order_type: str = Field(default="MARKET", pattern="^(MARKET|LIMIT)$")
    price: Optional[float] = Field(default=None, gt=0)


def _require_credentials() -> None:
    if not API_KEY or not API_SECRET:
        raise HTTPException(
            status_code=500,
            detail="Missing BINANCE_FUTURES_TESTNET_API_KEY or BINANCE_FUTURES_TESTNET_SECRET in environment.",
        )


def _sign_params(params: dict) -> str:
    params["timestamp"] = int(time.time() * 1000)
    params.setdefault("recvWindow", 5000)
    query_string = urlencode(params)
    signature = hmac.new(
        API_SECRET.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{query_string}&signature={signature}"


async def _binance_request(
    method: str, path: str, params: Optional[dict] = None, signed: bool = True
):
    params = dict(params or {})
    headers = {"X-MBX-APIKEY": API_KEY} if API_KEY else {}

    if signed:
        _require_credentials()
        signed_query = _sign_params(params)
        url = f"{BASE_URL}{path}?{signed_query}"
    else:
        query_string = urlencode(params)
        url = f"{BASE_URL}{path}" + (f"?{query_string}" if query_string else "")

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            response = await client.request(method, url, headers=headers)
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Binance network error: {exc}") from exc

    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text}

    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=data)

    return data


@app.get("/health")
async def health():
    ping_status = "ok"
    try:
        await _binance_request("GET", "/fapi/v1/ping", signed=False)
    except HTTPException:
        ping_status = "unreachable"

    return {
        "status": "ok",
        "mode": "LIVE" if "fapi.binance.com" in BASE_URL and "demo" not in BASE_URL else "DEMO",
        "base_url": BASE_URL,
        "credentials_configured": bool(API_KEY and API_SECRET),
        "token_protection_enabled": bool(APP_API_TOKEN),
        "exchange_ping": ping_status,
    }


@app.get("/account/balance", dependencies=[Depends(verify_app_token)])
async def get_balance():
    now = time.time()
    cached = _read_cache.get("balance")
    if cached and (now - cached["ts"]) < CACHE_TTL_SECONDS:
        return cached["data"]

    balances = await _binance_request("GET", "/fapi/v2/balance", signed=True)
    usdt = next((b for b in balances if b.get("asset") == "USDT"), None)
    total_usdt = float(usdt["balance"]) if usdt else 0.0
    avail_usdt = float(usdt["availableBalance"]) if usdt else 0.0
    result = {
        "status": "connected",
        "asset": "USDT",
        "balance": total_usdt,
        "availableBalance": avail_usdt,
        "all_balances": balances,
    }
    _read_cache["balance"] = {"ts": now, "data": result}
    return result


@app.get("/positions", dependencies=[Depends(verify_app_token)])
async def get_positions():
    now = time.time()
    cached = _read_cache.get("positions")
    if cached and (now - cached["ts"]) < CACHE_TTL_SECONDS:
        return cached["data"]

    positions = await _binance_request("GET", "/fapi/v2/positionRisk", signed=True)
    active = [p for p in positions if float(p.get("positionAmt", "0")) != 0.0]
    result = {"status": "ok", "count": len(active), "positions": active}
    _read_cache["positions"] = {"ts": now, "data": result}
    return result


@app.post("/order/test", dependencies=[Depends(verify_app_token)])
async def place_order(order: TestOrderRequest):
    symbol = order.symbol.upper()
    _read_cache.clear()

    try:
        await _binance_request(
            "POST",
            "/fapi/v1/marginType",
            params={"symbol": symbol, "marginType": "ISOLATED"},
            signed=True,
        )
    except HTTPException:
        pass

    await _binance_request(
        "POST",
        "/fapi/v1/leverage",
        params={"symbol": symbol, "leverage": order.leverage},
        signed=True,
    )

    order_params = {
        "symbol": symbol,
        "side": order.side,
        "type": order.order_type,
        "quantity": order.quantity,
    }
    if order.order_type == "LIMIT":
        if order.price is None:
            raise HTTPException(status_code=400, detail="LIMIT order requires a price.")
        order_params["price"] = order.price
        order_params["timeInForce"] = "GTC"

    result = await _binance_request("POST", "/fapi/v1/order", params=order_params, signed=True)
    return {"status": "submitted", "order": result}


@app.post("/e-stop", dependencies=[Depends(verify_app_token)])
@app.post("/estop", dependencies=[Depends(verify_app_token)])
@app.post("/emergency-stop", dependencies=[Depends(verify_app_token)])
@app.post("/api/e-stop", dependencies=[Depends(verify_app_token)])
@app.post("/liquidate", dependencies=[Depends(verify_app_token)])
async def emergency_stop():
    _read_cache.clear()
    cancelled_symbols = []
    closed_positions = []
    errors = []

    try:
        open_orders = await _binance_request("GET", "/fapi/v1/openOrders", signed=True)
        symbols_with_orders = sorted({o["symbol"] for o in open_orders if "symbol" in o})
        for sym in symbols_with_orders:
            try:
                await _binance_request(
                    "DELETE", "/fapi/v1/allOpenOrders", params={"symbol": sym}, signed=True
                )
                cancelled_symbols.append(sym)
            except HTTPException as exc:
                errors.append({"symbol": sym, "action": "cancel_orders", "detail": exc.detail})
    except HTTPException as exc:
        errors.append({"action": "fetch_open_orders", "detail": exc.detail})

    positions = await _binance_request("GET", "/fapi/v2/positionRisk", signed=True)
    for pos in positions:
        raw_amt = str(pos.get("positionAmt", "0")).strip()
        amt = float(raw_amt)
        if amt == 0.0:
            continue

        sym = pos["symbol"]
        close_side = "SELL" if amt > 0 else "BUY"
        qty = raw_amt.lstrip("-")
        position_side = pos.get("positionSide", "BOTH")

        close_params = {
            "symbol": sym,
            "side": close_side,
            "type": "MARKET",
            "quantity": qty,
        }
        if position_side in ("LONG", "SHORT"):
            close_params["positionSide"] = position_side
        else:
            close_params["reduceOnly"] = "true"

        try:
            res = await _binance_request("POST", "/fapi/v1/order", params=close_params, signed=True)
            closed_positions.append({"symbol": sym, "side": close_side, "quantity": qty, "order": res})
        except HTTPException as exc:
            errors.append({"symbol": sym, "action": "close_position", "detail": exc.detail})

    return {
        "status": "liquidated" if not errors else "partial_error",
        "cancelled_symbols": cancelled_symbols,
        "closed_positions": closed_positions,
        "errors": errors,
    }
