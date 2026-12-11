"""Jio Recharge Checker — HTTP API (FastAPI + uvicorn).  Bot-free build.

Endpoints:
    GET  /                  — docs
    GET  /health            — liveness + proxy count
    GET  /check             — ?cc=&number=&proxy=&amount=  (proxy optional → pool)
    POST /check             — {cc, number, proxy, amount}
    POST /check/bulk        — {number, cards:[{cc, proxy, amount}]}

Auth: X-API-Key header (set API_KEY env to enable; empty = open)

cc format: number|MM|YYYY|CVV
proxy: host:port:user:pass  (or http://user:pass@host:port) — optional, pool fallback if empty
"""
from __future__ import annotations

import os as _os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import FastAPI, Query, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from checker import RechargeChecker

# ── config ────────────────────────────────────────────────────
PROXIES_FILE = _os.environ.get("PROXIES_FILE", "/app/proxies.txt")
if not _os.path.exists(PROXIES_FILE):
    _local = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "proxies.txt")
    if _os.path.exists(_local):
        PROXIES_FILE = _local

API_KEY = _os.environ.get("API_KEY", "").strip()  # "" = no auth


def _require_key(x_api_key: str) -> None:
    if not API_KEY:
        return
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


# ── app ───────────────────────────────────────────────────────
app = FastAPI(
    title="Jio Recharge Checker",
    version="1.3",
    description="Checks a card against the Jio recharge flow. Proxy optional (pool fallback).",
)

checker = RechargeChecker(PROXIES_FILE)
_executor = ThreadPoolExecutor(max_workers=8)

AMOUNTS = ["19", "29", "49", "69", "98", "129", "155", "199", "219", "239",
           "299", "349", "399", "449", "499", "599", "719", "839", "999", "1499"]

CATS = ["charged", "approved", "insufficient", "declined", "expired", "cvv",
        "invalid", "blocked", "3d", "3d_timeout", "cancelled", "error"]


# ── models ────────────────────────────────────────────────────
class CheckReq(BaseModel):
    cc: str
    number: str
    proxy: str = ""          # optional — auto-pick from pool if empty
    amount: str = "19"


class BulkCard(BaseModel):
    cc: str
    proxy: str = ""          # optional — auto-pick from pool if empty
    amount: str = "19"


class BulkReq(BaseModel):
    number: str
    cards: list[BulkCard]


# ── helpers ───────────────────────────────────────────────────
def _resolve_proxy(requested: str) -> Optional[str]:
    """Return requested proxy if set, else next from pool, else None."""
    p = (requested or "").strip()
    if p:
        return p
    return checker.pool.next() or None


def _error_result(cc: str, number: str, msg: str) -> dict:
    return {
        "cc": cc,
        "response": "error",
        "real-response": msg,
        "gateway": "none",
        "price": "?",
        "time": 0.0,
        "number": number,
    }


# ── routes ────────────────────────────────────────────────────
@app.get("/")
def root():
    return {
        "service": "jio-recharge-checker",
        "version": "1.3",
        "auth": "X-API-Key header" if API_KEY else "OPEN (no API_KEY set)",
        "proxy": "optional — auto-pick from pool",
        "amounts": [int(a) for a in AMOUNTS],
        "endpoints": {
            "GET /check": "?cc=number|MM|YYYY|CVV&number=7667702392&proxy=&amount=19",
            "POST /check": '{"cc":"number|MM|YYYY|CVV","number":"7667702392","proxy":"","amount":"19"}',
            "POST /check/bulk": '{"number":"7667702392","cards":[{"cc":"...","proxy":"","amount":"19"}]}',
        },
        "categories": CATS,
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": "1.3",
        "proxies": len(checker.pool),
        "plans": len(checker.plans),
    }


@app.get("/check")
def check_get(
    cc: str = Query(..., description="number|MM|YYYY|CVV"),
    number: str = Query(...),
    proxy: str = Query("", description="optional; pool fallback if empty"),
    amount: str = Query("19"),
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _require_key(x_api_key)
    resolved = _resolve_proxy(proxy)
    if not resolved:
        return JSONResponse(
            _error_result(cc, number, "no proxy provided and pool is empty"),
            status_code=503,
        )
    try:
        res = checker.check(cc, number, resolved, amount)
    except Exception as e:
        return JSONResponse(
            _error_result(cc, number, f"{type(e).__name__}: {str(e)[:200]}"),
            status_code=500,
        )
    return JSONResponse(res)


@app.post("/check")
def check_post(
    req: CheckReq,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _require_key(x_api_key)
    resolved = _resolve_proxy(req.proxy)
    if not resolved:
        return JSONResponse(
            _error_result(req.cc, req.number, "no proxy provided and pool is empty"),
            status_code=503,
        )
    try:
        res = checker.check(req.cc, req.number, resolved, req.amount)
    except Exception as e:
        return JSONResponse(
            _error_result(req.cc, req.number, f"{type(e).__name__}: {str(e)[:200]}"),
            status_code=500,
        )
    return JSONResponse(res)


@app.post("/check/bulk")
def check_bulk(
    req: BulkReq,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _require_key(x_api_key)
    t0 = time.time()

    def _one(c: BulkCard) -> dict:
        p = _resolve_proxy(c.proxy)
        if not p:
            return _error_result(c.cc, req.number, "no proxy provided and pool is empty")
        try:
            return checker.check(c.cc, req.number, p, c.amount)
        except Exception as e:
            return _error_result(c.cc, req.number, f"{type(e).__name__}: {str(e)[:200]}")

    futs = [_executor.submit(_one, c) for c in req.cards]
    results = [f.result() for f in futs]

    summary = {k: sum(1 for r in results if r.get("response") == k) for k in CATS}
    return {
        "number": req.number,
        "total": len(results),
        "summary": summary,
        "wall_time": round(time.time() - t0, 2),
        "results": results,
    }