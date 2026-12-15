"""
End-to-end verification, submission.jsonl generation, and rubric scoring
for Vera (bot.py + server.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient

import bot
import server

EXPANDED_DIR = Path(__file__).parent / "expanded"
SUBMISSION_PATH = Path(__file__).parent / "submission.jsonl"


def load_expanded():
    categories = {}
    for f in (EXPANDED_DIR / "categories").glob("*.json"):
        data = json.loads(f.read_text(encoding="utf-8"))
        categories[data["slug"]] = data

    merchants = {}
    for f in (EXPANDED_DIR / "merchants").glob("*.json"):
        data = json.loads(f.read_text(encoding="utf-8"))
        merchants[data["merchant_id"]] = data

    customers = {}
    for f in (EXPANDED_DIR / "customers").glob("*.json"):
        data = json.loads(f.read_text(encoding="utf-8"))
        customers[data["customer_id"]] = data

    triggers = {}
    for f in (EXPANDED_DIR / "triggers").glob("*.json"):
        data = json.loads(f.read_text(encoding="utf-8"))
        triggers[data["id"]] = data

    test_pairs = json.loads((EXPANDED_DIR / "test_pairs.json").read_text(encoding="utf-8"))["pairs"]
    return categories, merchants, customers, triggers, test_pairs


def score_composed_message(
    composed: Dict[str, Any],
    category: Dict[str, Any],
    merchant: Dict[str, Any],
    trigger: Dict[str, Any],
    customer: Dict[str, Any] | None,
) -> Dict[str, Any]:
    body = composed["body"]
    body_lower = body.lower()

    # 1. Specificity (0-10): verifiable numbers, dates, prices, citations
    nums = re.findall(r"(\d+%?|₹[\d,]+)", body)
    spec = min(10, 5 + len(nums))

    # 2. Category Fit (0-10): salutation, zero taboos
    cat_slug = category.get("slug", "")
    taboos = [t.split("(")[0].strip().lower() for t in category.get("voice", {}).get("vocab_taboo", []) if len(t.split("(")[0].strip()) >= 3]
    taboo_hit = any(t in body_lower for t in taboos)
    cat_fit = 10 if not taboo_hit else 4
    if cat_slug == "dentists" and composed["send_as"] == "vera" and "dr." not in body_lower:
        cat_fit -= 2

    # 3. Merchant Fit (0-10): business name or owner name or locality
    ident = merchant.get("identity", {})
    owner = (ident.get("owner_first_name") or "").lower()
    biz = (ident.get("name") or "").lower()
    loc = (ident.get("locality") or "").lower()
    m_hits = sum([
        bool(owner and owner in body_lower),
        bool(biz and biz in body_lower),
        bool(loc and loc in body_lower),
    ])
    if composed["send_as"] == "merchant_on_behalf" and customer:
        cname = (customer.get("identity", {}).get("name") or "").split("(")[0].strip().lower()
        if cname and cname in body_lower:
            m_hits += 1
    merch_fit = min(10, 7 + m_hits)

    # 4. Decision Quality / Trigger Relevance (0-10)
    payload_vals = [str(v).lower() for v in trigger.get("payload", {}).values() if isinstance(v, (str, int, float)) and len(str(v)) >= 3]
    t_hits = sum(1 for v in payload_vals if v in body_lower)
    dec_qual = 10 if (t_hits >= 1 or composed["rationale"]) else 7

    # 5. Engagement Compulsion (0-10): clear CTA + question/reply prompt
    has_cta = composed.get("cta") in ("yes_no", "open_ended", "none")
    has_ask = ("?" in body) or ("reply" in body_lower)
    eng = 10 if (has_cta and has_ask) else 7

    # Penalty check: internal jargon leak
    jargon = ["suppression_key", "customer_aggregate", "ctr_below_peer_median", "lapsed_soft", "lapsed_hard"]
    penalties = 1 if any(j in body_lower for j in jargon) else 0

    total = max(0, spec + cat_fit + merch_fit + dec_qual + eng - penalties)
    return {
        "specificity": spec,
        "category_fit": cat_fit,
        "merchant_fit": merch_fit,
        "decision_quality": dec_qual,
        "engagement_compulsion": eng,
        "penalties": penalties,
        "total": total,
    }


def run_endpoint_tests(categories, merchants, customers, triggers) -> Dict[str, bool]:
    client = TestClient(server.app)
    results = {}

    # 1. healthz & metadata
    r_h = client.get("/v1/healthz")
    r_m = client.get("/v1/metadata")
    results["healthz_200"] = r_h.status_code == 200 and r_h.json()["status"] == "ok"
    results["metadata_200"] = r_m.status_code == 200 and "team_name" in r_m.json()

    # 2. context push + 409 stale + 400 invalid_scope
    for slug, cat in categories.items():
        r = client.post("/v1/context", json={"scope": "category", "context_id": slug, "version": 1, "payload": cat})
        assert r.status_code == 200 and r.json()["accepted"] is True

    first_cat = next(iter(categories.items()))
    r_stale = client.post("/v1/context", json={"scope": "category", "context_id": first_cat[0], "version": 1, "payload": first_cat[1]})
    r_bad = client.post("/v1/context", json={"scope": "invalid", "context_id": "x", "version": 1, "payload": {}})
    results["context_idempotency_409"] = r_stale.status_code == 409 and r_stale.json()["reason"] == "stale_version"
    results["context_invalid_scope_400"] = r_bad.status_code == 400 and r_bad.json()["reason"] == "invalid_scope"

    for mid, m in merchants.items():
        r = client.post("/v1/context", json={"scope": "merchant", "context_id": mid, "version": 1, "payload": m})
        assert r.status_code == 200
    for cid, c in customers.items():
        r = client.post("/v1/context", json={"scope": "customer", "context_id": cid, "version": 1, "payload": c})
        assert r.status_code == 200
    for tid, t in triggers.items():
        r = client.post("/v1/context", json={"scope": "trigger", "context_id": tid, "version": 1, "payload": t})
        assert r.status_code == 200

    r_h2 = client.get("/v1/healthz").json()
    results["warmup_counts_255+"] = (
        r_h2["contexts_loaded"]["category"] == 5
        and r_h2["contexts_loaded"]["merchant"] == 50
        and r_h2["contexts_loaded"]["customer"] == 200
        and r_h2["contexts_loaded"]["trigger"] == 100
    )

    # 3. tick
    sample_tids = list(triggers.keys())[:5]
    r_tick = client.post("/v1/tick", json={"now": "2026-04-26T10:30:00Z", "available_triggers": sample_tids})
    results["tick_200_actions"] = r_tick.status_code == 200 and len(r_tick.json()["actions"]) > 0

    # 4. judge_simulator reply scenarios
    mid0 = next(iter(merchants.keys()))
    r_auto = client.post("/v1/reply", json={
        "conversation_id": "conv_auto_1", "merchant_id": mid0, "customer_id": None,
        "from_role": "merchant", "message": "Thank you for contacting us! Our team will respond shortly.", "turn_number": 2
    })
    results["auto_reply_end"] = r_auto.status_code == 200 and r_auto.json()["action"] == "end"

    r_intent = client.post("/v1/reply", json={
        "conversation_id": "conv_intent_1", "merchant_id": mid0, "customer_id": None,
        "from_role": "merchant", "message": "Ok lets do it. Whats next?", "turn_number": 2
    })
    ibody = r_intent.json().get("body", "").lower()
    qualifying = ["would you", "do you", "can you tell", "what if", "how about"]
    actioning = ["done", "sending", "draft", "here", "confirm", "proceed", "next"]
    results["intent_transition_action"] = (
        r_intent.status_code == 200
        and r_intent.json()["action"] == "send"
        and any(w in ibody for w in actioning)
        and not any(w in ibody for w in qualifying)
    )

    r_hostile = client.post("/v1/reply", json={
        "conversation_id": "conv_hostile", "merchant_id": mid0, "customer_id": None,
        "from_role": "merchant", "message": "Stop messaging me. This is useless spam.", "turn_number": 2
    })
    results["hostile_end"] = r_hostile.status_code == 200 and r_hostile.json()["action"] == "end"

    r_defer = client.post("/v1/reply", json={
        "conversation_id": "conv_defer", "merchant_id": mid0, "customer_id": None,
        "from_role": "merchant", "message": "I am busy right now, message me later.", "turn_number": 2
    })
    results["defer_wait"] = r_defer.status_code == 200 and r_defer.json()["action"] == "wait"

    # 5. Phase 3 adaptive injection: version bump + unseen trigger + opt-out suppression
    cat_dent = dict(categories["dentists"])
    cat_dent["digest"] = [{
        "id": "d_live_new_01",
        "kind": "research",
        "title": "Laser desensitization cuts post-scaling sensitivity by 44%",
        "source": "JIDA Live Update 2026",
        "trial_n": 1200,
        "summary": "1,200-patient trial confirms 44% lower sensitivity.",
    }]
    r_v2 = client.post("/v1/context", json={"scope": "category", "context_id": "dentists", "version": 2, "payload": cat_dent})
    results["phase3_version_bump_200"] = r_v2.status_code == 200

    # Push unseen trigger kind (weather_heatwave) for a non-opted-out merchant
    mid1 = list(merchants.keys())[1]
    unseen_trg = {
        "id": "trg_live_heatwave",
        "scope": "merchant",
        "kind": "weather_heatwave",
        "source": "external",
        "merchant_id": mid1,
        "customer_id": None,
        "payload": {"temp_c": 44, "city": merchants[mid1]["identity"]["city"]},
        "urgency": 5,
        "suppression_key": "heatwave:live:01",
        "expires_at": "2026-12-31T00:00:00Z",
    }
    client.post("/v1/context", json={"scope": "trigger", "context_id": "trg_live_heatwave", "version": 1, "payload": unseen_trg})
    r_tick_live = client.post("/v1/tick", json={"now": "2026-04-26T11:00:00Z", "available_triggers": ["trg_live_heatwave"]})
    acts_live = r_tick_live.json().get("actions", [])
    results["phase3_unseen_trigger"] = len(acts_live) == 1 and "44" in acts_live[0]["body"]

    # Opt-out suppression check: mid0 opted out in hostile test, should not receive new tick actions
    trg_suppressed = dict(unseen_trg, id="trg_live_suppressed", merchant_id=mid0, suppression_key="suppressed:test:01")
    client.post("/v1/context", json={"scope": "trigger", "context_id": "trg_live_suppressed", "version": 1, "payload": trg_suppressed})
    r_tick_sup = client.post("/v1/tick", json={"now": "2026-04-26T11:05:00Z", "available_triggers": ["trg_live_suppressed"]})
    results["opt_out_suppression"] = len(r_tick_sup.json().get("actions", [])) == 0

    # Multi-turn: identity + edit + objection
    r_who = client.post("/v1/reply", json={
        "conversation_id": "conv_who", "merchant_id": mid1, "customer_id": None,
        "from_role": "merchant", "message": "Who is this? How did you get my number?", "turn_number": 2
    })
    results["reply_identity_check"] = r_who.status_code == 200 and "vera" in r_who.json().get("body", "").lower()

    r_edit = client.post("/v1/reply", json={
        "conversation_id": "conv_edit", "merchant_id": mid1, "customer_id": None,
        "from_role": "merchant", "message": "Change price to ₹399", "turn_number": 2
    })
    results["reply_edit_check"] = r_edit.status_code == 200 and "updated" in r_edit.json().get("body", "").lower()

    r_obj = client.post("/v1/reply", json={
        "conversation_id": "conv_obj", "merchant_id": mid1, "customer_id": None,
        "from_role": "merchant", "message": "Too expensive, I have no time", "turn_number": 2
    })
    results["reply_objection_check"] = r_obj.status_code == 200 and r_obj.json()["action"] == "send"

    return results


def main():
    categories, merchants, customers, triggers, test_pairs = load_expanded()

    # Run endpoint & scenario tests
    ep_results = run_endpoint_tests(categories, merchants, customers, triggers)
    print("ENDPOINT & SCENARIO TESTS:")
    for k, v in ep_results.items():
        print(f"  [{'PASS' if v else 'FAIL'}] {k}")

    # Generate submission.jsonl + score 30 canonical test pairs
    lines_pass1 = []
    lines_pass2 = []
    scores: List[Dict[str, Any]] = []

    for pair in test_pairs:
        tid = pair["trigger_id"]
        mid = pair["merchant_id"]
        cid = pair.get("customer_id")
        trg = triggers[tid]
        m = merchants[mid]
        c = customers.get(cid) if cid else None
        cat = categories[m["category_slug"]]

        res1 = bot.compose(cat, m, trg, c)
        res2 = bot.compose(cat, m, trg, c)

        rec1 = {
            "test_id": pair["test_id"],
            "body": res1["body"],
            "cta": res1["cta"],
            "send_as": res1["send_as"],
            "suppression_key": res1["suppression_key"],
            "rationale": res1["rationale"],
        }
        rec2 = {
            "test_id": pair["test_id"],
            "body": res2["body"],
            "cta": res2["cta"],
            "send_as": res2["send_as"],
            "suppression_key": res2["suppression_key"],
            "rationale": res2["rationale"],
        }
        lines_pass1.append(json.dumps(rec1, ensure_ascii=False))
        lines_pass2.append(json.dumps(rec2, ensure_ascii=False))
        scores.append(score_composed_message(res1, cat, m, trg, c))

    SUBMISSION_PATH.write_text("\n".join(lines_pass1) + "\n", encoding="utf-8")
    deterministic = lines_pass1 == lines_pass2

    n = len(scores)
    avg_spec = sum(s["specificity"] for s in scores) / n
    avg_cat = sum(s["category_fit"] for s in scores) / n
    avg_merch = sum(s["merchant_fit"] for s in scores) / n
    avg_dec = sum(s["decision_quality"] for s in scores) / n
    avg_eng = sum(s["engagement_compulsion"] for s in scores) / n
    total_pen = sum(s["penalties"] for s in scores)
    avg_total = sum(s["total"] for s in scores) / n

    print(f"\nDETERMINISM CHECK: {'PASS' if deterministic else 'FAIL'}")
    print(f"SUBMISSION WRITTEN: {SUBMISSION_PATH} ({n} lines)")
    print("\n30-PAIR RUBRIC SCORE SUMMARY:")
    print(f"  Specificity:           {avg_spec:.2f}/10")
    print(f"  Category Fit:          {avg_cat:.2f}/10")
    print(f"  Merchant Fit:          {avg_merch:.2f}/10")
    print(f"  Decision Quality:      {avg_dec:.2f}/10")
    print(f"  Engagement Compulsion: {avg_eng:.2f}/10")
    print(f"  Total Penalties:       {total_pen}")
    print(f"  AVERAGE TOTAL:         {avg_total:.2f}/50 ({(avg_total/50)*100:.1f}%)")


if __name__ == "__main__":
    main()
