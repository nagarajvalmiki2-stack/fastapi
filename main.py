import hashlib
import hmac
import os
import time
from typing import Optional
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

API_KEY = os.getenv("BINANCE_FUTURES_TESTNET_API_KEY", "").strip()
API_SECRET = os.getenv("BINANCE_FUTURES_TESTNET_SECRET", "").strip()
BASE_URL = os.getenv(
    "BINANCE_FUTURES_BASE_URL", "https://testnet.binancefuture.com"
).rstrip("/")

app = FastAPI(title="Crypto Intel Pro - Binance Futures Demo Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class TestOrderRequest(BaseModel):
    symbol: str = Field(default="BTCUSDT", description="Trading pair, e.g., BTCUSDT")
    side: str = Field(..., pattern="^(BUY|SELL)$")
    quantity: float = Field(..., gt=0)
    leverage: int = Field(default=2, ge=1, le=2, description="Max 2x leverage enforced")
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


async def _binance_request(method: str, path: str, params: Optional[dict] = None, signed: bool = True):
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
    """ಸರ್ವರ್ ಮತ್ತು Binance Futures Testnet ಸಂಪರ್ಕ ಪರಿಶೀಲನೆ."""
    ping_status = "ok"
    try:
        await _binance_request("GET", "/fapi/v1/ping", signed=False)
    except HTTPException:
        ping_status = "unreachable"

    return {
        "status": "ok",
        "mode": "BINANCE_FUTURES_DEMO",
        "base_url": BASE_URL,
        "credentials_configured": bool(API_KEY and API_SECRET),
        "exchange_ping": ping_status,
    }


@app.get("/account/balance")
async def get_balance():
    """Futures Demo ಖಾತೆಯ ವರ್ಚುವಲ್ USDT ಬ್ಯಾಲೆನ್ಸ್ ಪಡೆಯುತ್ತದೆ."""
    balances = await _binance_request("GET", "/fapi/v2/balance", signed=True)
    usdt = next((b for b in balances if b.get("asset") == "USDT"), None)
    return {
        "status": "connected",
        "asset": "USDT",
        "balance": float(usdt["balance"]) if usdt else 0.0,
        "availableBalance": float(usdt["availableBalance"]) if usdt else 0.0,
        "all_balances": balances,
    }


@app.post("/order/test")
async def place_demo_order(order: TestOrderRequest):
    """ಗರಿಷ್ಠ 2x ಲೆವರೇಜ್ ಮಿತಿಯೊಂದಿಗೆ Futures Demo ಟೆಸ್ಟ್ ಆರ್ಡರ್ ಹಾಕುತ್ತದೆ."""
    # 1. ಗರಿಷ್ಠ 2x ಲೆವರೇಜ್ ಸೆಟ್ ಮಾಡಿ
    await _binance_request(
        "POST",
        "/fapi/v1/leverage",
        params={"symbol": order.symbol.upper(), "leverage": order.leverage},
        signed=True,
    )

    # 2. ಆರ್ಡರ್ ಪ್ಯಾರಾಮೀಟರ್‌ಗಳನ್ನು ಸಿದ್ಧಪಡಿಸಿ
    order_params = {
        "symbol": order.symbol.upper(),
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
