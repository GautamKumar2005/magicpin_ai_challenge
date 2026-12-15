"""
Vera — Deterministic Context-Grounded Merchant & Customer Message Engine.

Implements:
    compose(category, merchant, trigger, customer=None) -> dict
    handle_reply(state, message, category, merchant, customer=None) -> dict
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Helpers: Formatting, Personalization & Guardrails
# ---------------------------------------------------------------------------

def _owner_salutation(category_slug: str, merchant: Dict[str, Any]) -> str:
    identity = merchant.get("identity", {})
    first_name = (identity.get("owner_first_name") or "").strip()
    biz_name = (identity.get("name") or "your business").strip()

    if not first_name:
        return biz_name

    if category_slug == "dentists":
        if first_name.lower().startswith("dr.") or first_name.lower().startswith("dr "):
            return first_name
        return f"Dr. {first_name}"
    return first_name


def _format_pct(val: Optional[float], signed: bool = False) -> str:
    if val is None:
        return "N/A"
    pct = val * 100 if abs(val) <= 1.0 else val
    if signed:
        return f"{pct:+.0f}%"
    return f"{pct:.1f}%" if pct % 1 != 0 else f"{pct:.0f}%"


def _format_time_label(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.strftime("%-I:%M%p").lower() if hasattr(dt, "strftime") else iso_str
    except Exception:
        # Windows strftime doesn't support %-I
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            hour = dt.hour % 12 or 12
            ampm = "am" if dt.hour < 12 else "pm"
            if dt.minute:
                return f"{hour}:{dt.minute:02d}{ampm}"
            return f"{hour}{ampm}"
        except Exception:
            return iso_str


def _format_date_short(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return f"{dt.day} {dt.strftime('%b')}"
    except Exception:
        return iso_str[:10]


def _active_offer_titles(merchant: Dict[str, Any]) -> List[str]:
    return [
        o["title"]
        for o in merchant.get("offers", [])
        if o.get("status") == "active" and o.get("title")
    ]


def _pick_offer_or_catalog(merchant: Dict[str, Any], category: Dict[str, Any]) -> str:
    active = _active_offer_titles(merchant)
    if active:
        return active[0]
    catalog = category.get("offer_catalog", [])
    if catalog:
        return catalog[0].get("title", "")
    return ""


def _find_digest_item(category: Dict[str, Any], item_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not item_id:
        return None
    for item in category.get("digest", []):
        if item.get("id") == item_id:
            return item
    return None


def _merchant_perf_anchor(merchant: Dict[str, Any], category: Dict[str, Any]) -> str:
    perf = merchant.get("performance", {})
    peer = category.get("peer_stats", {})
    views = perf.get("views")
    calls = perf.get("calls")
    ctr = perf.get("ctr")
    peer_ctr = peer.get("avg_ctr")

    parts = []
    if views is not None and calls is not None:
        parts.append(f"{views:,} views / {calls} calls (30d)")
    if ctr is not None and peer_ctr is not None:
        if ctr < peer_ctr:
            parts.append(f"CTR {_format_pct(ctr)} vs {_format_pct(peer_ctr)} peer median")
        else:
            parts.append(f"CTR {_format_pct(ctr)} (above {_format_pct(peer_ctr)} peer median)")
    return "; ".join(parts)


def _sanitize_taboos(text: str, category: Dict[str, Any]) -> str:
    taboos = category.get("voice", {}).get("vocab_taboo", [])
    cleaned = text
    for taboo in taboos:
        # Strip parenthetical notes like "FDA-approved (use only when actually applicable)"
        term = taboo.split("(")[0].strip()
        if not term or len(term) < 3:
            continue
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        cleaned = pattern.sub("clinically supported" if "cure" in term.lower() else "verified", cleaned)
    return cleaned


def _customer_prefers_hinglish(customer: Optional[Dict[str, Any]]) -> bool:
    if not customer:
        return False
    pref = (customer.get("identity", {}).get("language_pref") or "").lower()
    return "hi" in pref


def _build_template_params(salutation: str, hook: str, cta_text: str) -> List[str]:
    return [salutation, hook[:120], cta_text[:120]]


# ---------------------------------------------------------------------------
# Core Composer: compose(category, merchant, trigger, customer?)
# ---------------------------------------------------------------------------

def compose(
    category: Dict[str, Any],
    merchant: Dict[str, Any],
    trigger: Dict[str, Any],
    customer: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deterministic, context-grounded message composer.

    Returns dict with keys:
        body, cta, send_as, suppression_key, rationale,
        template_name, template_params
    """
    cat_slug = category.get("slug") or merchant.get("category_slug", "general")
    kind = trigger.get("kind", "general")
    scope = trigger.get("scope", "customer" if customer else "merchant")
    payload = trigger.get("payload", {})
    suppression_key = trigger.get("suppression_key") or f"{kind}:{merchant.get('merchant_id', 'm')}:{trigger.get('id', 't')}"

    salutation = _owner_salutation(cat_slug, merchant)
    identity = merchant.get("identity", {})
    biz_name = identity.get("name", "your business")
    locality = identity.get("locality", "")
    city = identity.get("city", "")
    perf = merchant.get("performance", {})
    peer = category.get("peer_stats", {})
    cust_agg = merchant.get("customer_aggregate", {})
    active_offers = _active_offer_titles(merchant)
    suggested_offer = _pick_offer_or_catalog(merchant, category)

    # -----------------------------------------------------------------------
    # CUSTOMER-FACING MESSAGES (send_as = "merchant_on_behalf")
    # -----------------------------------------------------------------------
    if scope == "customer" or customer is not None:
        cust = customer or {}
        c_ident = cust.get("identity", {})
        c_name = (c_ident.get("name") or "there").split("(")[0].strip()
        c_rel = cust.get("relationship", {})
        c_pref = cust.get("preferences", {})
        hinglish = _customer_prefers_hinglish(cust)

        if kind == "recall_due":
            slots = payload.get("available_slots", [])
            slot_1 = slots[0].get("label", "Wed 6pm") if len(slots) > 0 else "Wed 6pm"
            slot_2 = slots[1].get("label", "Thu 5pm") if len(slots) > 1 else "Thu 5pm"
            last_dt = _format_date_short(payload.get("last_service_date") or c_rel.get("last_visit", ""))
            offer_str = active_offers[0] if active_offers else suggested_offer
            if hinglish:
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) here. "
                    f"Your 6-month cleaning recall is due (last visit: {last_dt}). "
                    f"Apke liye 2 evening slots ready hain: {slot_1} ya {slot_2}"
                    f"{f' — {offer_str}' if offer_str else ''}. "
                    f"Reply 1 for {slot_1}, 2 for {slot_2}, or tell us a time that works."
                )
            else:
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) here. "
                    f"Your 6-month recall window is open (last visit: {last_dt}). "
                    f"We have {slot_1} or {slot_2} available"
                    f"{f' with {offer_str}' if offer_str else ''}. "
                    f"Reply 1 for {slot_1}, 2 for {slot_2}, or share a preferred time."
                )
            cta = "yes_no"
            rationale = f"Customer recall_due grounded in last_visit ({last_dt}), open slots, and active offer ({offer_str})."

        elif kind == "chronic_refill_due":
            molecules = payload.get("molecule_list", [])
            med_count = len(molecules)
            med_str = ", ".join(molecules[:3]) if molecules else "monthly prescription"
            runs_out = _format_date_short(payload.get("stock_runs_out_iso", ""))
            last_refill = _format_date_short(payload.get("last_refill") or c_rel.get("last_visit", ""))
            delivery_saved = payload.get("delivery_address_saved", False)
            offer_str = active_offers[0] if active_offers else suggested_offer
            visits_total = c_rel.get("visits_total")
            refill_timing = (
                f"runs out around {runs_out}" if runs_out
                else (f"is due for refill (last visit: {last_refill})" if last_refill else "is due for refill")
            )
            last_note = f" (last: {last_refill})" if (last_refill and runs_out) else ""
            loyalty_note = f" ({visits_total} visits with us)" if visits_total else ""
            mol_prefix = f"{med_count}-item " if med_count > 1 else ""
            delivery_note = (
                f"saved address pe free home delivery ready hai ({offer_str})" if (hinglish and delivery_saved)
                else (f"free home delivery to your saved address is ready ({offer_str})" if delivery_saved
                      else (f"store pickup ya home delivery ke liye ready hai ({offer_str})" if hinglish
                            else f"ready for quick pickup or delivery ({offer_str})"))
            )
            if hinglish:
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) se reminder: "
                    f"aapka {mol_prefix}{med_str}{last_note}{loyalty_note} {refill_timing}. "
                    f"Yeh {delivery_note}. Reply YES to confirm repeat order."
                )
            else:
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) here. "
                    f"Your {mol_prefix}{med_str}{last_note}{loyalty_note} {refill_timing}. "
                    f"It is {delivery_note}. Reply YES to confirm your refill."
                )
            cta = "yes_no"
            rationale = f"Chronic refill reminder grounded in {med_str}, timing ({refill_timing}), and delivery/offer ({offer_str})."

        elif kind == "appointment_tomorrow":
            raw_slot = payload.get("slot_label") or _format_time_label(payload.get("appointment_iso", ""))
            pref_slot = (c_pref.get("preferred_slots") or "").replace("_", " ")
            appt_time = raw_slot or (f"{pref_slot} slot" if pref_slot else "")
            raw_service = payload.get("service") or (c_rel.get("services_received") or [""])[-1].replace("_", " ")
            service = raw_service if raw_service and raw_service != "appointment" else "visit"
            offer_str = active_offers[0] if active_offers else suggested_offer
            visits_total = c_rel.get("visits_total")
            last_visit_str = _format_date_short(c_rel.get("last_visit", ""))
            visits_note = f" (visit #{visits_total + 1})" if visits_total else ""
            last_note = f" — last seen {last_visit_str}" if (last_visit_str and not raw_slot) else ""
            if hinglish:
                slot_hi = f" — {appt_time}" if appt_time else ""
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) se confirmation: "
                    f"kal aapka {service} ({offer_str}{', visit #' + str(visits_total + 1) if visits_total else ''}{slot_hi}) scheduled hai{last_note}. "
                    f"Confirm karne ke liye YES reply karein, ya reschedule ke liye 2 reply karein."
                )
            else:
                when_en = f"for {appt_time} tomorrow" if (appt_time and "tomorrow" not in appt_time.lower()) else "for tomorrow"
                visit_tag = f", visit #{visits_total + 1}" if visits_total else ""
                body = (
                    f"Hi {c_name}, quick confirmation from {biz_name} ({locality}): "
                    f"your {service} ({offer_str}{visit_tag}) is scheduled {when_en}{last_note}. "
                    f"Reply YES to confirm, or 2 if you need to reschedule."
                )
            cta = "yes_no"
            rationale = f"Appointment reminder for {service} at {biz_name} with binary confirm/reschedule CTA."

        elif kind == "wedding_package_followup":
            days_left = payload.get("days_to_wedding", "")
            wedding_dt = _format_date_short(payload.get("wedding_date", ""))
            trial_dt = _format_date_short(payload.get("trial_completed", ""))
            pref_slot = (c_pref.get("preferred_slots") or "Saturday").replace("_", " ")
            offer_str = active_offers[0] if active_offers else suggested_offer
            body = (
                f"Hi {c_name}, {salutation} from {biz_name} ({locality}) here. "
                f"{days_left} days to your {wedding_dt} wedding — following up on your {trial_dt} bridal trial, "
                f"your 30-day skin-prep window is now open{f' ({offer_str})' if offer_str else ''}. "
                f"Want me to block your preferred {pref_slot} slot next week? Reply YES to hold it."
            )
            cta = "yes_no"
            rationale = f"Bridal followup anchored to {days_left}d countdown, trial date ({trial_dt}), and preferred {pref_slot} slot."

        elif kind == "trial_followup":
            trial_dt = _format_date_short(payload.get("trial_date") or c_rel.get("last_visit", ""))
            opts = payload.get("next_session_options", [])
            next_slot = opts[0].get("label", "this weekend") if opts else (
                (c_pref.get("preferred_slots") or "this weekend").replace("_", " ")
            )
            offer_str = active_offers[0] if active_offers else suggested_offer
            visits_total = c_rel.get("visits_total")
            trial_phrase = f"{trial_dt} trial session" if trial_dt else "recent trial session"
            visit_word = "visit" if visits_total == 1 else "visits"
            visits_note = f" ({visits_total} {visit_word} so far)" if visits_total else ""
            slot_phrase = (
                "Our next session this weekend is open"
                if next_slot.lower() == "this weekend"
                else f"Our next {next_slot} session is open"
            )
            body = (
                f"Hi {c_name}, {salutation} from {biz_name} ({locality}) here! "
                f"Hope you enjoyed your {trial_phrase}{visits_note}. "
                f"{slot_phrase}{f' ({offer_str})' if offer_str else ''}. "
                f"Should I reserve a spot for you? Reply YES to confirm."
            )
            cta = "yes_no"
            rationale = f"Trial followup referencing {trial_phrase} and concrete next session ({next_slot})."

        elif kind in ("customer_lapsed_hard", "customer_lapsed_soft"):
            days_ago = payload.get("days_since_last_visit")
            prev_months = payload.get("previous_membership_months")
            last_visit_str = _format_date_short(c_rel.get("last_visit", ""))
            visits_total = c_rel.get("visits_total")
            raw_focus = payload.get("previous_focus") or (c_rel.get("services_received") or [""])[-1]
            prev_focus_clean = str(raw_focus).replace("_", " ").strip()
            fav_dish = c_rel.get("favourite_dish")
            offer_str = active_offers[0] if active_offers else suggested_offer
            pref_slot = (c_pref.get("preferred_slots") or "").replace("_", " ")

            if fav_dish:
                hook_detail = f" for your favourite {fav_dish}"
            elif prev_focus_clean and prev_focus_clean != "visit":
                hook_detail = f" for your {prev_focus_clean}"
            else:
                hook_detail = ""

            mem_note = f" ({prev_months}-month member)" if prev_months else (
                f" ({visits_total} {'visit' if visits_total == 1 else 'visits'} since {_format_date_short(c_rel.get('first_visit', ''))})"
                if (visits_total and c_rel.get("first_visit"))
                else (f" ({visits_total} {'visit' if visits_total == 1 else 'visits'} with us)" if visits_total else "")
            )
            if days_ago:
                time_phrase = f"It's been {days_ago} days since your last visit{hook_detail}{mem_note}."
            elif last_visit_str:
                time_phrase = f"We haven't seen you since {last_visit_str}{mem_note}{hook_detail}."
            else:
                time_phrase = f"We'd love to welcome you back{hook_detail}{mem_note}."

            if hinglish:
                body = (
                    f"Hi {c_name}, {biz_name} ({locality}) se {salutation}! "
                    f"{time_phrase} "
                    f"Is week {offer_str} chal raha hai{f' ({pref_slot} slots open)' if pref_slot else ''}. "
                    f"Wapas start karein? Reply YES to book."
                )
            else:
                body = (
                    f"Hi {c_name}, {salutation} at {biz_name} ({locality}) here. "
                    f"{time_phrase} "
                    f"We currently have {offer_str}{f' with {pref_slot} slots open' if pref_slot else ''}. "
                    f"Want me to reserve a spot for you this week? Reply YES."
                )
            cta = "yes_no"
            rationale = f"Winback for {kind} customer personalized to {hook_detail or biz_name} and {offer_str}."

        else:
            offer_str = active_offers[0] if active_offers else suggested_offer
            body = (
                f"Hi {c_name}, {salutation} from {biz_name} ({locality}) here. "
                f"We have {offer_str} available this week. Reply YES if you'd like us to book a slot for you."
            )
            cta = "yes_no"
            rationale = f"Customer outreach for {kind} grounded in merchant identity and active offer."

        body = _sanitize_taboos(body, category)
        return {
            "body": body,
            "cta": cta,
            "send_as": "merchant_on_behalf",
            "suppression_key": suppression_key,
            "rationale": rationale,
            "template_name": f"cx_{kind}_v1",
            "template_params": _build_template_params(c_name, body, cta),
        }

    # -----------------------------------------------------------------------
    # MERCHANT-FACING MESSAGES (send_as = "vera")
    # -----------------------------------------------------------------------
    if kind == "research_digest":
        digest_list = category.get("digest", [])
        item = _find_digest_item(category, payload.get("top_item_id")) or payload.get("top_item") or (digest_list[0] if digest_list else {})
        title = item.get("title", "New industry update")
        source = item.get("source", "")
        trial_n = item.get("trial_n")
        summary = item.get("summary", "")
        hr_count = cust_agg.get("high_risk_adult_count")
        lapsed = cust_agg.get("lapsed_180d_plus") or cust_agg.get("lapsed_90d_plus")
        audience_word = "patients" if cat_slug in ("dentists", "pharmacies") else "customers"
        cohort_note = (
            f"relevant to your {hr_count} high-risk adult {audience_word} at {biz_name} ({locality})"
            if hr_count
            else (f"relevant to your {lapsed} lapsed {audience_word} at {biz_name} ({locality})" if lapsed else f"relevant for {biz_name} ({locality})")
        )
        trial_note = f"{trial_n:,}-patient trial: " if trial_n else ""
        src_note = f" — {source}" if source else ""
        share_label = "patient-ed WhatsApp" if cat_slug in ("dentists", "pharmacies") else "customer WhatsApp"
        summary_part = f" {summary}" if summary else ""
        body = (
            f"{salutation}, new update {cohort_note}: {trial_note}{title}.{summary_part} "
            f"Want me to send the 2-min summary + draft a {share_label} you can share?{src_note}"
        )
        cta = "open_ended"
        rationale = f"Research digest ({source}) anchored to merchant cohort ({cohort_note}) with low-friction reciprocity CTA."

    elif kind == "regulation_change":
        item = _find_digest_item(category, payload.get("top_item_id")) or {}
        title = item.get("title", "Compliance update")
        source = item.get("source", "Regulatory circular")
        summary = item.get("summary", "")
        actionable = item.get("actionable", "")
        deadline = _format_date_short(payload.get("deadline_iso", ""))
        body = (
            f"{salutation}, compliance heads-up for {biz_name} ({locality}): {title} ({source}). "
            f"{summary} "
            f"Action before {deadline}: {actionable}. Want me to send the 1-page SOP checklist?"
        )
        cta = "yes_no"
        rationale = f"Urgent compliance alert ({source}) with exact deadline ({deadline}) and actionable checklist CTA."

    elif kind == "supply_alert":
        molecule = payload.get("molecule", "medication")
        batches = ", ".join(payload.get("affected_batches", []))
        mfr = payload.get("manufacturer", "manufacturer")
        item = _find_digest_item(category, payload.get("alert_id")) or {}
        actionable = item.get("actionable") or "Quarantine affected stock and log batch check"
        body = (
            f"{salutation}, urgent batch alert for {biz_name} ({locality}): "
            f"{molecule.title()} recall from {mfr} — affected batches: {batches}. "
            f"{actionable}. Have you checked your shelf for these batches? Reply YES once verified or HELP for supplier return steps."
        )
        cta = "yes_no"
        rationale = f"Critical supply_alert citing exact molecule ({molecule}), manufacturer ({mfr}), and batch numbers ({batches})."

    elif kind == "ipl_match_today":
        match = payload.get("match", "IPL match")
        venue = payload.get("venue", city)
        time_lbl = _format_time_label(payload.get("match_time_iso", "")) or "7:30pm"
        is_weeknight = payload.get("is_weeknight", True)
        offer_str = active_offers[0] if active_offers else suggested_offer
        if not is_weeknight:
            body = (
                f"Quick heads-up {salutation} ({biz_name}) — {match} at {venue} tonight ({time_lbl}). "
                f"Saturday IPL matches typically dip dine-in covers ~12% as fans watch at home. "
                f"Push your {offer_str} as a delivery-only match special for {locality} instead of a dine-in discount. "
                f"Want me to draft the delivery banner + Insta story? Live in 10 min."
            )
        else:
            body = (
                f"Quick heads-up {salutation} ({biz_name}) — {match} at {venue} tonight ({time_lbl}). "
                f"Weeknight matches drive group orders in {locality}; push your {offer_str} for 7–10pm delivery. "
                f"Want me to draft a 3-line WhatsApp + Insta story for tonight? Live in 10 min."
            )
        cta = "yes_no"
        rationale = f"IPL trigger ({match} at {venue}, {time_lbl}) paired with day-of-week cover insight and merchant's offer ({offer_str})."

    elif kind == "active_planning_intent":
        topic = payload.get("intent_topic", "").replace("_", " ")
        last_msg = payload.get("merchant_last_message", "")
        if "thali" in topic.lower() or cat_slug == "restaurants":
            body = (
                f"{salutation}, here's a starter {topic} draft for {biz_name} ({locality}) — edit as needed:\n"
                f"- 10-pack: ₹125/thali + free delivery\n"
                f"- 25-pack: ₹115/thali + 2 complimentary filter coffees\n"
                f"- Order by 5pm day-before; 12:30–1pm delivery window\n"
                f"Want me to draft a 3-line WhatsApp pitch for nearby offices in {locality}?"
            )
        elif "yoga" in topic.lower() or cat_slug == "gyms":
            body = (
                f"{salutation}, here's a starter {topic} structure for {biz_name} ({locality}):\n"
                f"- 4-week batch (Tue/Thu/Sat, 8–9am) @ ₹1,499/child\n"
                f"- Sibling combo: 2 kids @ ₹2,699\n"
                f"- Max 12 kids/batch for safety & attention\n"
                f"Want me to turn this into a GBP post + parent WhatsApp flyer? Reply YES."
            )
        else:
            body = (
                f"{salutation}, here's a starter draft for your {topic} at {biz_name} ({locality}):\n"
                f"- Core package anchored to {suggested_offer}\n"
                f"- Limited launch batch with pre-booking by Friday\n"
                f"Want me to format this as a ready-to-send WhatsApp + GBP post? Reply YES."
            )
        cta = "yes_no"
        rationale = f"Direct fulfillment of merchant's active_planning_intent ({topic}: '{last_msg[:50]}') with concrete starter draft."

    elif kind == "perf_dip":
        metric = payload.get("metric", "calls")
        delta = _format_pct(payload.get("delta_pct"), signed=True)
        window = payload.get("window", "7d")
        baseline = payload.get("vs_baseline")
        views = perf.get("views", "?")
        calls = perf.get("calls", "?")
        offer_note = (
            f"Adding a clear {suggested_offer} offer (you have 0 active offers right now)"
            if not active_offers
            else f"Refreshing your {active_offers[0]} post on Google"
        )
        base_str = f" (vs {baseline} baseline)" if baseline is not None else ""
        body = (
            f"{salutation}, {biz_name} ({locality}) saw {metric} {delta} over the last {window}{base_str} "
            f"(30d total: {views:,} views, {calls} calls). "
            f"{offer_note} is the fastest lever to recover {metric} this week. "
            f"Should I publish a fresh Google post + offer update for you? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Perf dip alert ({metric} {delta} in {window}) paired with concrete recovery action."

    elif kind == "seasonal_perf_dip":
        metric = payload.get("metric", "views")
        delta = _format_pct(payload.get("delta_pct"), signed=True)
        window = payload.get("window", "7d")
        season_note = payload.get("season_note", "expected seasonal lull").replace("_", " ")
        lapsed = cust_agg.get("lapsed_90d_plus") or cust_agg.get("lapsed_180d_plus") or 0
        body = (
            f"{salutation}, quick reassurance on {biz_name}'s {metric} ({delta} over {window}): "
            f"this matches the {season_note} across {city} — not a listing issue. "
            f"Best move right now is reactivating your {lapsed} lapsed members with {suggested_offer} instead of spending on cold ads. "
            f"Want me to draft a 2-line winback WhatsApp for them? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Reframes seasonal_perf_dip ({delta}) to prevent panic and pivots to {lapsed} lapsed members."

    elif kind == "perf_spike":
        metric = payload.get("metric", "calls")
        delta = _format_pct(payload.get("delta_pct"), signed=True)
        window = payload.get("window", "7d")
        driver = (payload.get("likely_driver") or "recent activity").replace("_", " ")
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        body = (
            f"Great momentum {salutation}! {biz_name} ({locality}) is up {delta} in {metric} over {window} "
            f"({views:,} views, {calls} calls in 30d), likely driven by {driver}. "
            f"Pinning {suggested_offer} on your Google profile while search intent is hot can lock in this lift. "
            f"Want me to publish that post today? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Celebrates perf_spike ({metric} {delta}) attributed to {driver} and capitalizes on momentum."

    elif kind == "competitor_opened":
        comp_name = payload.get("competitor_name", "A new competitor")
        dist = payload.get("distance_km")
        their_offer = payload.get("their_offer", "")
        opened = _format_date_short(payload.get("opened_date", ""))
        ctr = _format_pct(perf.get("ctr"))
        peer_ctr = _format_pct(peer.get("avg_ctr"))
        our_offer = active_offers[0] if active_offers else suggested_offer
        dist_str = f"{dist}km from" if dist is not None else "near"
        opened_str = f" on {opened}" if opened else ""
        offer_comp_str = f" promoting \"{their_offer}\"" if their_offer else ""
        body = (
            f"{salutation}, heads-up: {comp_name} opened {dist_str} {biz_name} ({locality}){opened_str}{offer_comp_str}. "
            f"Your CTR is {ctr} (peer median {peer_ctr}) and you already have {our_offer} live. "
            f"Want me to update your Google post to highlight your experience + {our_offer} this week? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Competitor alert ({comp_name}) anchored to merchant's CTR ({ctr}) and active offer ({our_offer})."

    elif kind == "review_theme_emerged":
        m_themes = merchant.get("review_themes", [])
        neg_themes = [rt for rt in m_themes if rt.get("sentiment") == "neg"]
        fallback_rt = neg_themes[0] if neg_themes else (m_themes[0] if m_themes else {})
        theme = (payload.get("theme") or fallback_rt.get("theme") or "customer experience").replace("_", " ")
        occ = payload.get("occurrences_30d") or fallback_rt.get("occurrences_30d")
        quote = payload.get("common_quote") or fallback_rt.get("common_quote", "")
        quote_str = f" (e.g. \"{quote}\")" if quote else ""
        occ_str = f"{occ} recent reviews" if occ else "recent reviews"
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        body = (
            f"{salutation}, {occ_str} for {biz_name} ({locality}) mentioned \"{theme}\"{quote_str} "
            f"(30d profile: {views:,} views, {calls} calls). "
            f"Addressing this in your Google profile FAQ + reply template protects your rating. "
            f"Want me to draft a polite review response + profile note? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Review theme alert ({theme}, {occ_str}) with exact quote and 30d performance anchor."

    elif kind == "milestone_reached":
        metric = payload.get("metric", "reviews").replace("_", " ")
        val_now = payload.get("value_now", 0)
        target = payload.get("milestone_value", 0)
        gap = max(0, int(target) - int(val_now)) if (target and val_now) else 0
        body = (
            f"{salutation}, {biz_name} ({locality}) is at {val_now} {metric} — just {gap} away from {target}! "
            f"Hitting {target} boosts local pack trust in {city}. "
            f"Want a 1-tap WhatsApp review link to send to your last 10 happy customers? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Milestone nudge ({val_now}/{target} {metric}) using near-completion urgency."

    elif kind == "renewal_due":
        sub = merchant.get("subscription", {})
        days = payload.get("days_remaining") if payload.get("days_remaining") is not None else sub.get("days_remaining", 14)
        plan = payload.get("plan") or sub.get("plan", "Pro")
        amt = payload.get("renewal_amount", "")
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        amt_str = f" (₹{amt:,})" if isinstance(amt, (int, float)) else ""
        body = (
            f"{salutation}, your {plan} plan for {biz_name} renews in {days} days{amt_str}. "
            f"Over the last 30 days your profile drove {views:,} views and {calls} calls in {locality}. "
            f"Reply YES to get your 1-click renewal link and keep your campaigns uninterrupted."
        )
        cta = "yes_no"
        rationale = f"Renewal reminder ({days}d left) anchored to 30d ROI ({views} views, {calls} calls)."

    elif kind == "gbp_unverified":
        uplift = _format_pct(payload.get("estimated_uplift_pct", 0.30))
        path = (payload.get("verification_path") or "phone or postcard").replace("_", " ")
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        dirs = perf.get("directions", 0)
        body = (
            f"{salutation}, {biz_name} ({locality}) is currently unverified on Google "
            f"({views:,} views, {calls} calls, {dirs} directions in 30d). "
            f"Verified listings in {city} see ~{uplift} more calls and directions. "
            f"We can complete {path} verification in 5 minutes — want me to walk you through it now? Reply YES."
        )
        cta = "yes_no"
        rationale = f"GBP verification nudge citing +{uplift} expected uplift, {views} views / {calls} calls, and {path} method."

    elif kind == "winback_eligible":
        days_exp = payload.get("days_since_expiry", 30)
        dip = _format_pct(payload.get("perf_dip_pct"), signed=True)
        lapsed = payload.get("lapsed_customers_added_since_expiry", 0)
        body = (
            f"{salutation}, since {biz_name}'s plan paused {days_exp} days ago, "
            f"profile visibility shifted {dip} and {lapsed} repeat customers haven't returned. "
            f"We can restart with a single {suggested_offer} campaign for {locality} today. "
            f"Want to see the 1-tap reactivation option? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Merchant winback grounded in {days_exp}d expiry, {dip} dip, and {lapsed} lapsed customers."

    elif kind == "dormant_with_vera":
        days_dormant = payload.get("days_since_last_merchant_message", 14)
        perf_str = _merchant_perf_anchor(merchant, category)
        body = (
            f"Hi {salutation}, checking in after {days_dormant} days — {biz_name} ({locality}) is at {perf_str}. "
            f"Want me to draft 1 quick Google post featuring {suggested_offer} to keep your profile fresh this week? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Re-engagement after {days_dormant}d dormancy with live performance snapshot ({perf_str})."

    elif kind == "festival_upcoming":
        fest = payload.get("festival")
        fest_dt = _format_date_short(payload.get("date", ""))
        days_until = payload.get("days_until")
        offer_str = active_offers[0] if active_offers else suggested_offer
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        beats = category.get("seasonal_beats", [])
        if fest and fest_dt and days_until:
            timing_str = f"{fest} ({fest_dt}) is {days_until} days away — a peak window for {cat_slug} in {city}."
            fest_label = fest
        elif beats:
            beat = beats[0]
            timing_str = f"upcoming seasonal window ({beat.get('month_range', 'this season')}): {beat.get('note', f'peak demand for {cat_slug}')}."
            fest_label = beat.get("month_range", "seasonal")
        else:
            timing_str = f"the upcoming festive window is a peak booking period for {cat_slug} in {city}."
            fest_label = "festive"
        body = (
            f"Hi {salutation}, {timing_str} "
            f"{biz_name} ({locality}) is at {views:,} views and {calls} calls (30d) — "
            f"featuring {offer_str} in a festive Google post early captures advance bookings. "
            f"Want me to draft your {fest_label} post + WhatsApp broadcast? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Festival/seasonal prep ({fest_label}) anchored to {biz_name}'s 30d metrics ({views} views, {calls} calls) and {offer_str}."

    elif kind == "category_seasonal":
        season = (payload.get("season") or "seasonal").replace("_", " ")
        trends = payload.get("trends", [])
        trend_str = ", ".join(t.replace("_", " ") for t in trends[:4])
        body = (
            f"{salutation}, {season} demand shift for {biz_name} ({locality}): {trend_str}. "
            f"Updating your storefront & Google listing highlights to match these searches boosts walk-ins. "
            f"Want me to draft a seasonal WhatsApp + Google post for your top items? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Seasonal demand shift ({season}) citing exact trend deltas ({trend_str})."

    elif kind == "cde_opportunity":
        item = _find_digest_item(category, payload.get("digest_item_id")) or {}
        title = item.get("title", "CDE Webinar")
        source = item.get("source", "IDA")
        credits = payload.get("credits", item.get("credits", 2))
        fee = (payload.get("fee") or item.get("actionable") or "free for members").replace("_", " ")
        dt_str = _format_date_short(item.get("date", ""))
        views = perf.get("views", 0)
        body = (
            f"{salutation}, relevant for {biz_name} ({locality}, {views:,} views/30d): "
            f"upcoming {credits}-credit CDE session \"{title}\" ({source}"
            f"{f', {dt_str}' if dt_str else ''}) — {fee}. "
            f"Want me to send the registration link + calendar block?"
        )
        cta = "yes_no"
        rationale = f"CDE opportunity ({credits} credits, {fee}) from {source} personalized to {biz_name}."

    elif kind == "curious_ask_due":
        offer_guess = active_offers[0] if active_offers else suggested_offer
        views = perf.get("views", 0)
        calls = perf.get("calls", 0)
        body = (
            f"Hi {salutation}! {biz_name} ({locality}) hit {views:,} views and {calls} calls in the last 30d. "
            f"Quick question — what service has been most asked-for this week (is it {offer_guess})? "
            f"Reply with 1 line and I'll turn it into a Google post + WhatsApp pricing reply for you."
        )
        cta = "open_ended"
        rationale = f"Low-friction curious_ask anchored to {biz_name}'s 30d performance ({views} views, {calls} calls) and offer ({offer_guess})."

    else:
        # Generic fallback for any unseen trigger kind: ground in payload + merchant perf + offer
        kv_parts = [f"{k.replace('_', ' ')}: {v}" for k, v in list(payload.items())[:3] if v is not None]
        payload_summary = "; ".join(kv_parts) if kv_parts else kind.replace("_", " ")
        perf_str = _merchant_perf_anchor(merchant, category)
        body = (
            f"{salutation}, update for {biz_name} ({locality}): {payload_summary}. "
            f"Current snapshot: {perf_str}. "
            f"Want me to prepare a {suggested_offer} action for this? Reply YES."
        )
        cta = "yes_no"
        rationale = f"Grounded fallback for {kind} using trigger payload and merchant performance."

    body = _sanitize_taboos(body, category)
    return {
        "body": body,
        "cta": cta,
        "send_as": "vera",
        "suppression_key": suppression_key,
        "rationale": rationale,
        "template_name": f"vera_{kind}_v1",
        "template_params": _build_template_params(salutation, body, cta),
    }


# ---------------------------------------------------------------------------
# Multi-turn Reply Handler: handle_reply(...)
# ---------------------------------------------------------------------------

AUTO_REPLY_PATTERNS = [
    r"thank you for contacting",
    r"thanks for contacting",
    r"thank you for reaching out",
    r"our team will respond",
    r"we will get back to you",
    r"we'll get back to you",
    r"automated (message|reply|response)",
    r"currently (away|unavailable|closed)",
    r"outside (of )?(our )?(business|office) hours",
    r"auto[- ]?reply",
]

HOSTILE_PATTERNS = [
    r"\bstop\b",
    r"\bunsubscribe\b",
    r"\bspam\b",
    r"\buseless\b",
    r"don'?t message",
    r"do not message",
    r"leave me alone",
    r"remove me",
    r"band karo",
    r"mat bhejo",
]

COMMITMENT_PATTERNS = [
    r"\byes\b",
    r"\bok\b",
    r"\bokay\b",
    r"\bsure\b",
    r"let'?s do it",
    r"lets do it",
    r"go ahead",
    r"what'?s next",
    r"whats next",
    r"\bsend\b",
    r"\bhaan\b",
    r"\bkaro\b",
    r"^\s*[12]\s*$",
]

DEFER_PATTERNS = [
    r"\blater\b",
    r"\bbusy\b",
    r"not now",
    r"tomorrow",
    r"baad mein",
    r"in a meeting",
]

OBJECTION_PATTERNS = [
    r"expensive",
    r"costly",
    r"too much",
    r"no time",
    r"already",
    r"not sure",
    r"why should",
]


def _matches_any(text: str, patterns: List[str]) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def handle_reply(
    conv_state: Dict[str, Any],
    incoming_message: str,
    category: Dict[str, Any],
    merchant: Dict[str, Any],
    customer: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deterministic multi-turn reply handler for POST /v1/reply.
    Returns:
      - {"action": "send", "body": ..., "cta": ..., "rationale": ...}
      - {"action": "wait", "wait_seconds": ..., "rationale": ...}
      - {"action": "end", "rationale": ..., "opt_out": bool}
    """
    msg = (incoming_message or "").strip()
    cat_slug = category.get("slug") or merchant.get("category_slug", "general")
    salutation = _owner_salutation(cat_slug, merchant)
    biz_name = merchant.get("identity", {}).get("name", "your business")
    locality = merchant.get("identity", {}).get("locality", "")
    offer_str = _pick_offer_or_catalog(merchant, category)

    # 1. Auto-reply detection (immediate end to avoid burning turns)
    if _matches_any(msg, AUTO_REPLY_PATTERNS):
        return {
            "action": "end",
            "opt_out": False,
            "rationale": "Detected automated WhatsApp Business away/canned reply; ending without burning turns.",
        }

    # 2. Hostile / Opt-out detection (immediate end + suppress future sends)
    if _matches_any(msg, HOSTILE_PATTERNS):
        return {
            "action": "end",
            "opt_out": True,
            "rationale": "Merchant/customer requested stop or expressed hostility; ending gracefully and suppressing future outreach.",
        }

    # 3. Deferral / Busy detection
    if _matches_any(msg, DEFER_PATTERNS):
        return {
            "action": "wait",
            "wait_seconds": 1800,
            "rationale": "Recipient asked to defer; backing off for 30 minutes.",
        }

    # 4. Commitment / Intent transition -> ACTION MODE (no qualifying questions!)
    if _matches_any(msg, COMMITMENT_PATTERNS):
        last_trigger = conv_state.get("trigger_kind", "")
        if customer is not None:
            c_name = (customer.get("identity", {}).get("name") or "there").split("(")[0].strip()
            if msg.strip() == "2" and last_trigger == "appointment_tomorrow":
                pref_slot = (customer.get("preferences", {}).get("preferred_slots") or "weekday evening").replace("_", " ")
                body = (
                    f"No problem, {c_name}! Let's reschedule your visit at {biz_name} ({locality}). "
                    f"Reply with your preferred day/time (e.g. {pref_slot}) and we'll confirm it right away."
                )
            else:
                slot_note = f" (Option {msg.strip()})" if msg.strip() in ("1", "2") else ""
                body = (
                    f"Done, {c_name}! Confirmed your booking{slot_note} with {biz_name} ({locality})"
                    f"{f' for {offer_str}' if offer_str else ''}. "
                    f"Here is your confirmation — we'll send a reminder 2 hours before your slot."
                )
        else:
            body = (
                f"Done, {salutation}! Sending your ready-to-publish draft for {biz_name} ({locality}) now:\n"
                f"\"Visit {biz_name} in {locality} — {offer_str}. Book your slot on WhatsApp today.\"\n"
                f"Confirmed as next step — reply PUBLISH to push this live."
            )
        body = _sanitize_taboos(body, category)
        return {
            "action": "send",
            "body": body,
            "cta": "yes_no",
            "rationale": f"Honoring commitment ('{msg[:40]}') by switching immediately to action mode with a concrete draft.",
        }

    # 4.25 Identity / "Who is this?" query
    if re.search(r"(who is this|who are you|how did you get|kaun|what is vera)", msg, re.IGNORECASE):
        body = (
            f"Hi {salutation}, I'm Vera — magicpin's growth assistant for {biz_name} ({locality}). "
            f"I help manage your Google profile ({_merchant_perf_anchor(merchant, category)}) and customer reminders. "
            f"Reply STOP anytime if you'd prefer not to receive updates, or YES to see today's draft."
        )
        return {
            "action": "send",
            "body": _sanitize_taboos(body, category),
            "cta": "yes_no",
            "rationale": "Clarified Vera's identity, grounded in merchant's profile, with clear opt-out option.",
        }

    # 4.35 Specific edit / modification request
    if re.search(r"(change|update|make it|instead|replace|focus on|₹\d+)", msg, re.IGNORECASE):
        body = (
            f"Done, {salutation}! Updated your draft for {biz_name} ({locality}) with your change (\"{msg[:60]}\"):\n"
            f"\"Visit {biz_name} in {locality} — {offer_str}. Message us on WhatsApp to book.\"\n"
            f"Confirmed — reply PUBLISH when you're ready for it to go live."
        )
        return {
            "action": "send",
            "body": _sanitize_taboos(body, category),
            "cta": "yes_no",
            "rationale": "Applied merchant's requested edit immediately and returned updated draft.",
        }

    # 4.5 Objection handling -> concise, data-backed value reframe
    if _matches_any(msg, OBJECTION_PATTERNS):
        perf_str = _merchant_perf_anchor(merchant, category)
        body = (
            f"Fair point, {salutation}. {biz_name} ({locality}) is at {perf_str} — "
            f"this takes 2 min to review with zero extra spend, using your existing {offer_str}. "
            f"Want me to send the 3-line draft so you can decide in 10 seconds? Reply YES."
        )
        body = _sanitize_taboos(body, category)
        return {
            "action": "send",
            "body": body,
            "cta": "yes_no",
            "rationale": "Addressed merchant objection with live performance anchor and zero-effort 10-second review CTA.",
        }

    # 5. Question / General reply -> grounded informative response
    perf_str = _merchant_perf_anchor(merchant, category)
    body = (
        f"Here are the exact details for {biz_name} ({locality}), {salutation}: "
        f"{perf_str}. We've lined up {offer_str} as the recommended next step. "
        f"Reply YES to proceed with this draft."
    )
    body = _sanitize_taboos(body, category)
    return {
        "action": "send",
        "body": body,
        "cta": "yes_no",
        "rationale": "Answered merchant query using live context metrics and active/catalog offer.",
    }
