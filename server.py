"""
Vera HTTP Server — Implements the 5 endpoints required by the magicpin AI Challenge:
  POST /v1/context
  POST /v1/tick
  POST /v1/reply
  GET  /v1/healthz
  GET  /v1/metadata
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import bot

START_TIME = time.time()
MAX_ACTIONS_PER_TICK = 20

VALID_SCOPES = {"category", "merchant", "customer", "trigger"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------------------
# Stateful In-Memory Store (Thread-Safe)
# ---------------------------------------------------------------------------

class BotState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.contexts: Dict[str, Dict[str, Dict[str, Any]]] = {
            "category": {},
            "merchant": {},
            "customer": {},
            "trigger": {},
        }
        self.versions: Dict[str, Dict[str, int]] = {
            "category": {},
            "merchant": {},
            "customer": {},
            "trigger": {},
        }
        self.sent_suppression_keys: set[str] = set()
        self.opted_out_merchants: set[str] = set()
        self.opted_out_customers: set[str] = set()
        self.conversations: Dict[str, Dict[str, Any]] = {}

    def counts(self) -> Dict[str, int]:
        with self.lock:
            return {scope: len(items) for scope, items in self.contexts.items()}


STATE = BotState()


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class ContextPushRequest(BaseModel):
    scope: str
    context_id: str
    version: int = 1
    payload: Dict[str, Any]
    delivered_at: Optional[str] = None


class TickRequest(BaseModel):
    now: str
    available_triggers: List[str] = Field(default_factory=list)


class ReplyRequest(BaseModel):
    conversation_id: str
    merchant_id: str
    customer_id: Optional[str] = None
    from_role: str = "merchant"
    message: str
    received_at: Optional[str] = None
    turn_number: int = 1


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------

app = FastAPI(title="Vera — magicpin AI Challenge Bot", version="1.0.0")


@app.get("/v1/healthz")
def healthz() -> Dict[str, Any]:
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - START_TIME),
        "contexts_loaded": STATE.counts(),
    }


@app.get("/v1/metadata")
def metadata() -> Dict[str, Any]:
    return {
        "team_name": os.getenv("TEAM_NAME", "Vera Deterministic"),
        "team_members": [os.getenv("TEAM_MEMBER", "Gautam")],
        "model": "deterministic-context-composer-v1",
        "approach": "Deterministic 4-context composition engine with category voice/taboo enforcement, dynamic trigger dispatch, and stateful auto-reply/intent/hostile handling",
        "contact_email": os.getenv("CONTACT_EMAIL", "team@example.com"),
        "version": "1.0.0",
        "submitted_at": "2026-04-26T08:00:00Z",
    }


@app.post("/v1/context")
def push_context(req: ContextPushRequest):
    if req.scope not in VALID_SCOPES:
        return JSONResponse(
            status_code=400,
            content={
                "accepted": False,
                "reason": "invalid_scope",
                "details": f"scope must be one of {sorted(VALID_SCOPES)}",
            },
        )

    with STATE.lock:
        current_ver = STATE.versions[req.scope].get(req.context_id)
        if current_ver is not None and req.version <= current_ver:
            return JSONResponse(
                status_code=409,
                content={
                    "accepted": False,
                    "reason": "stale_version",
                    "current_version": current_ver,
                },
            )

        STATE.contexts[req.scope][req.context_id] = req.payload
        STATE.versions[req.scope][req.context_id] = req.version

    return {
        "accepted": True,
        "ack_id": f"ack_{req.context_id}_v{req.version}",
        "stored_at": _utc_now_iso(),
    }


def _is_expired(trigger: Dict[str, Any], now_iso: str) -> bool:
    exp = trigger.get("expires_at")
    if not exp or not now_iso:
        return False
    try:
        dt_exp = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        dt_now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        if dt_exp.tzinfo is None:
            dt_exp = dt_exp.replace(tzinfo=timezone.utc)
        if dt_now.tzinfo is None:
            dt_now = dt_now.replace(tzinfo=timezone.utc)
        return dt_now > dt_exp
    except Exception:
        return False


def _has_customer_consent(customer: Optional[Dict[str, Any]]) -> bool:
    if not customer:
        return True
    prefs = customer.get("preferences", {})
    if prefs.get("reminder_opt_in") is False:
        return False
    consent = customer.get("consent", {})
    if consent and not consent.get("scope"):
        return False
    return True


@app.post("/v1/tick")
def tick(req: TickRequest) -> Dict[str, Any]:
    actions: List[Dict[str, Any]] = []

    with STATE.lock:
        candidate_ids = req.available_triggers or list(STATE.contexts["trigger"].keys())
        candidates: List[tuple[str, Dict[str, Any]]] = []
        for tid in candidate_ids:
            trg = STATE.contexts["trigger"].get(tid)
            if trg:
                candidates.append((tid, trg))

        # Deterministic priority sort: urgency desc, then trigger_id asc
        candidates.sort(key=lambda item: (-int(item[1].get("urgency", 1)), item[0]))

        for tid, trg in candidates:
            if len(actions) >= MAX_ACTIONS_PER_TICK:
                break

            if _is_expired(trg, req.now):
                continue

            mid = trg.get("merchant_id") or trg.get("payload", {}).get("merchant_id")
            if not mid or mid in STATE.opted_out_merchants:
                continue

            merchant = STATE.contexts["merchant"].get(mid)
            if not merchant:
                continue

            cat_slug = merchant.get("category_slug") or trg.get("payload", {}).get("category", "")
            category = STATE.contexts["category"].get(cat_slug, {"slug": cat_slug, "voice": {}, "offer_catalog": []})

            cid = trg.get("customer_id")
            customer = STATE.contexts["customer"].get(cid) if cid else None
            if cid and (cid in STATE.opted_out_customers or not _has_customer_consent(customer)):
                continue

            supp_key = trg.get("suppression_key") or f"{trg.get('kind')}:{mid}:{tid}"
            if supp_key in STATE.sent_suppression_keys:
                continue

            composed = bot.compose(category, merchant, trg, customer)
            conv_id = f"conv_{uuid.uuid4().hex[:12]}"

            STATE.sent_suppression_keys.add(composed["suppression_key"])
            STATE.conversations[conv_id] = {
                "conversation_id": conv_id,
                "merchant_id": mid,
                "customer_id": cid,
                "trigger_id": tid,
                "trigger_kind": trg.get("kind"),
                "history": [{"from": composed["send_as"], "body": composed["body"]}],
            }

            actions.append({
                "conversation_id": conv_id,
                "merchant_id": mid,
                "customer_id": cid,
                "send_as": composed["send_as"],
                "trigger_id": tid,
                "template_name": composed["template_name"],
                "template_params": composed["template_params"],
                "body": composed["body"],
                "cta": composed["cta"],
                "suppression_key": composed["suppression_key"],
                "rationale": composed["rationale"],
            })

    return {"actions": actions}


@app.post("/v1/reply")
def reply(req: ReplyRequest) -> Dict[str, Any]:
    with STATE.lock:
        conv = STATE.conversations.setdefault(
            req.conversation_id,
            {
                "conversation_id": req.conversation_id,
                "merchant_id": req.merchant_id,
                "customer_id": req.customer_id,
                "trigger_kind": "general",
                "history": [],
            },
        )
        conv["history"].append({"from": req.from_role, "body": req.message, "turn": req.turn_number})

        merchant = STATE.contexts["merchant"].get(
            req.merchant_id,
            {"merchant_id": req.merchant_id, "identity": {"name": "your business"}, "offers": [], "performance": {}},
        )
        cat_slug = merchant.get("category_slug", "")
        category = STATE.contexts["category"].get(cat_slug, {"slug": cat_slug, "voice": {}, "offer_catalog": []})
        customer = STATE.contexts["customer"].get(req.customer_id) if req.customer_id else None

        result = bot.handle_reply(conv, req.message, category, merchant, customer)

        if result.get("opt_out"):
            if req.customer_id:
                STATE.opted_out_customers.add(req.customer_id)
            else:
                STATE.opted_out_merchants.add(req.merchant_id)

        if result["action"] == "send":
            conv["history"].append({"from": "vera", "body": result["body"]})

    # Return only contract-defined fields
    resp: Dict[str, Any] = {
        "action": result["action"],
        "rationale": result["rationale"],
    }
    if result["action"] == "send":
        resp["body"] = result["body"]
        resp["cta"] = result.get("cta", "open_ended")
    elif result["action"] == "wait":
        resp["wait_seconds"] = result.get("wait_seconds", 1800)
    return resp


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
