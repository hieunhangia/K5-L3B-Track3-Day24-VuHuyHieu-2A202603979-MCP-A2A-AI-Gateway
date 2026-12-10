from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_LATE_KEYWORDS = re.compile(
    r"\b(late|promised|arrived|never received|package|shipping|delivery|days)\b",
    re.IGNORECASE,
)
_PAYMENT_KEYWORDS = re.compile(
    r"\b(charge|charged|twice|double|payment|payments|statement|more than|match|price)\b",
    re.IGNORECASE,
)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _calendar_day(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip()[:10]


def _classify_intent(message: str) -> str:
    if _PAYMENT_KEYWORDS.search(message):
        return "payment"
    if _LATE_KEYWORDS.search(message):
        return "delivery"
    return "general"


class _TraceHelper:
    """Emit observable multi-agent trace events without prompts or PII."""

    def __init__(self, trace: TraceWriter, case_id: str) -> None:
        self._trace = trace
        self._cid = case_id
        self.consumed_refs: set[str] = set()

    def assign(self, target: str, decision_code: str) -> None:
        self._trace.emit(
            case_id=self._cid,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def consumed(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        self.consumed_refs.add(ref)
        self._trace.emit(
            case_id=self._cid,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return ref

    def handoff(self, actor: str, decision_code: str) -> None:
        self._trace.emit(
            case_id=self._cid,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def policy_decided(self, decision_code: str, refs: list[str]) -> None:
        self._trace.emit(
            case_id=self._cid,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=refs[:20],
        )

    def verified(self, decision_code: str, refs: list[str]) -> None:
        self._trace.emit(
            case_id=self._cid,
            event_type="verification_completed",
            actor="verifier",
            decision_code=decision_code,
            evidence_refs=refs[:20],
        )


def _verify_output(
    draft: dict[str, Any],
    *,
    case_id: str,
    consumed_refs: set[str],
    known_entities: dict[str, set[str]],
) -> tuple[dict[str, Any], str]:
    """Check invariants and downgrade conclusions if any invariant fails."""
    reasons: list[str] = []

    if draft.get("case_id") != case_id:
        reasons.append("CASE_ID_MISMATCH")

    refs = draft.get("evidence_refs", [])
    if not refs or any(r not in consumed_refs for r in refs):
        reasons.append("UNCONSUMED_EVIDENCE_REF")

    entities = draft.get("affected_entities", {})
    for key in ("order_ids", "item_ids", "seller_ids", "payment_references", "shipment_ids"):
        allowed = known_entities.get(key, set())
        if any(val not in allowed for val in entities.get(key, [])):
            reasons.append(f"UNKNOWN_{key.upper()}")

    fin = draft.get("financial_resolution", {})
    lines = fin.get("refund_lines", [])
    rec = round(float(fin.get("recommended_refund_brl", 0.0)), 2)
    lines_sum = round(sum(float(line.get("amount_brl", 0.0)) for line in lines), 2)
    if abs(rec - lines_sum) > 0.01:
        reasons.append("REFUND_SUM_MISMATCH")

    assessment = draft.get("assessment", {})
    status = assessment.get("case_status")
    issue = assessment.get("primary_issue")
    conf = float(assessment.get("confidence", 0.0))

    if status == "no_action" and rec > 0:
        reasons.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not draft.get("resolution_actions"):
        reasons.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if issue == "insufficient_evidence" and (rec > 0 or conf > 0.5):
        reasons.append("INSUFFICIENT_EVIDENCE_INVALID_STATE")
    if not (0.0 <= conf <= 1.0):
        reasons.append("CONFIDENCE_OUT_OF_RANGE")

    if not reasons:
        return draft, "PASS"

    downgraded = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": "insufficient_evidence",
            "case_status": "needs_investigation",
            "confidence": 0.25,
        },
        "affected_entities": {
            "order_ids": sorted(known_entities.get("order_ids", set())),
            "item_ids": [],
            "seller_ids": [],
            "payment_references": [],
            "shipment_ids": [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": f"VERIFIER_{reasons[0]}"[:80], "rank": 1}],
            "responsible_parties": [{"party_type": "unknown", "party_id": None}],
        },
        "evidence_refs": [r for r in refs if r in consumed_refs][:30],
        "data_conflicts": draft.get("data_conflicts", []),
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
        },
        "resolution_actions": ["ESCALATE_TO_MANUAL_REVIEW"],
    }
    return downgraded, f"DOWNGRADE_{reasons[0]}"[:80]


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Multi-agent coordinator + specialist workflow for L3A complaint investigation."""
    cid = case["case_id"]
    tr = _TraceHelper(trace, cid)
    order_ids = case.get("referenced_order_ids") or []
    order_id = order_ids[0] if order_ids else None

    known_entities: dict[str, set[str]] = {
        "order_ids": set(),
        "item_ids": set(),
        "seller_ids": set(),
        "payment_references": set(),
        "shipment_ids": set(),
    }

    if not order_id:
        draft = {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": cid,
            "assessment": {
                "primary_issue": "insufficient_evidence",
                "case_status": "needs_investigation",
                "confidence": 0.2,
            },
            "affected_entities": {k: [] for k in known_entities},
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": "MISSING_ORDER_REFERENCE", "rank": 1}],
                "responsible_parties": [{"party_type": "unknown", "party_id": None}],
            },
            "evidence_refs": [],
            "data_conflicts": [],
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
            },
            "resolution_actions": ["ESCALATE_TO_MANUAL_REVIEW"],
        }
        tr.verified("MISSING_ORDER_REFERENCE", [])
        return draft

    known_entities["order_ids"].add(order_id)

    # 1. Order Agent: look up order
    tr.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await gateway.call("get_order", case_id=cid, order_id=order_id)
    order_ref = tr.consumed("order-agent", "get_order", order_ev)
    order_data = order_ev["data"]

    if order_data.get("found") is False:
        tr.handoff("order-agent", "ORDER_NOT_FOUND")
        draft = {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": cid,
            "assessment": {
                "primary_issue": "insufficient_evidence",
                "case_status": "needs_investigation",
                "confidence": 0.25,
            },
            "affected_entities": {
                "order_ids": [order_id],
                "item_ids": [],
                "seller_ids": [],
                "payment_references": [],
                "shipment_ids": [],
            },
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": "ORDER_NOT_FOUND", "rank": 1}],
                "responsible_parties": [{"party_type": "unknown", "party_id": None}],
            },
            "evidence_refs": [order_ref],
            "data_conflicts": [],
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
            },
            "resolution_actions": ["ESCALATE_TO_MANUAL_REVIEW"],
        }
        final_out, ver_code = _verify_output(
            draft, case_id=cid, consumed_refs=tr.consumed_refs, known_entities=known_entities
        )
        tr.verified(ver_code, final_out["evidence_refs"])
        return final_out

    order_status = order_data.get("order_status", "")
    refs: list[str] = [order_ref]

    # Fetch order items in order-agent for item/seller/freight/price context
    items_ev = await gateway.call("get_order_items", case_id=cid, order_id=order_id)
    refs.append(tr.consumed("order-agent", "get_order_items", items_ev))
    items: list[dict[str, Any]] = items_ev["data"].get("items", [])
    for it in items:
        if it.get("item_id"):
            known_entities["item_ids"].add(it["item_id"])
        if it.get("seller_id"):
            known_entities["seller_ids"].add(it["seller_id"])
    tr.handoff("order-agent", "ORDER_FOUND")

    data_conflicts: list[dict[str, Any]] = []
    intent = _classify_intent(case.get("customer_message", ""))

    # 2. Canceled / Unavailable orders -> Refund + Payment + Policy
    if order_status in ("canceled", "unavailable"):
        tr.assign("refund-agent", "CHECK_REFUNDS")
        ref_ev = await gateway.call("get_refunds", case_id=cid, order_id=order_id)
        refs.append(tr.consumed("refund-agent", "get_refunds", ref_ev))
        refunds: list[dict[str, Any]] = ref_ev["data"].get("refunds", [])
        tr.handoff("refund-agent", "REFUNDS_CHECKED")

        tr.assign("payment-agent", "CHECK_PAYMENTS")
        pay_ev = await gateway.call("get_payments", case_id=cid, order_id=order_id)
        refs.append(tr.consumed("payment-agent", "get_payments", pay_ev))
        payments: list[dict[str, Any]] = pay_ev["data"].get("payments", [])
        for p in payments:
            if p.get("payment_reference"):
                known_entities["payment_references"].add(p["payment_reference"])
        tr.handoff("payment-agent", "PAYMENTS_CHECKED")

        captured = [p for p in payments if p.get("status", "captured") == "captured"]
        total_captured = round(sum(float(p["payment_value"]) for p in captured), 2)

        failed_refs = [r for r in refunds if r.get("status") == "failed"]
        pending_refs = [r for r in refunds if r.get("status") == "pending"]

        if failed_refs:
            tr.assign("policy-agent", "CHECK_POLICY_REFUND_SLA")
            pol_ev = await gateway.call("get_policy", case_id=cid, topic="refund_sla")
            pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
            refs.append(pol_ref)
            tr.policy_decided("REISSUE_FAILED_REFUND", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            rf = failed_refs[0]
            amt = round(float(rf.get("amount", total_captured)), 2)
            primary_issue = "refund_failed"
            case_status = "action_required"
            cause_code = "REFUND_FAILED_PAYMENT_PROVIDER"
            parties = [{"party_type": "payment_provider", "party_id": None}]
            refund_lines = [
                {
                    "reason_code": "REISSUE_FAILED_REFUND",
                    "amount_brl": amt,
                    "entity_id": rf.get("refund_id") or order_id,
                }
            ]
            rec_refund = amt
            actions = ["REISSUE_REFUND"]
        elif pending_refs:
            tr.assign("policy-agent", "CHECK_POLICY_REFUND_SLA")
            pol_ev = await gateway.call("get_policy", case_id=cid, topic="refund_sla")
            pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
            refs.append(pol_ref)
            tr.policy_decided("REFUND_PENDING_WITHIN_SLA", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            primary_issue = "refund_pending"
            case_status = "no_action"
            cause_code = "REFUND_PENDING_WITHIN_SLA"
            parties = [{"party_type": "payment_provider", "party_id": None}]
            refund_lines = []
            rec_refund = 0.0
            actions = ["INFORM_CUSTOMER_REFUND_PENDING"]
        elif total_captured > 0:
            tr.assign("policy-agent", "CHECK_POLICY_REFUND")
            pol_ev = await gateway.call("get_policy", case_id=cid, topic="refund")
            pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
            refs.append(pol_ref)
            tr.policy_decided("FULL_REFUND_FOR_NON_DELIVERED_ORDER", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            if order_status == "canceled":
                primary_issue = "canceled_order_paid"
                cause_code = "CANCELED_ORDER_CAPTURED"
                parties = [{"party_type": "platform", "party_id": None}]
                reason_code = "CANCELED_ORDER_REFUND"
            else:
                primary_issue = "unavailable_order_paid"
                cause_code = "UNAVAILABLE_ORDER_CAPTURED"
                seller_list = sorted(known_entities["seller_ids"])
                parties = [
                    {
                        "party_type": "seller" if seller_list else "platform",
                        "party_id": seller_list[0] if seller_list else None,
                    }
                ]
                reason_code = "UNAVAILABLE_ORDER_REFUND"
            case_status = "action_required"
            refund_lines = [
                {"reason_code": reason_code, "amount_brl": total_captured, "entity_id": order_id}
            ]
            rec_refund = total_captured
            actions = ["ISSUE_FULL_REFUND"]
        else:
            primary_issue = "unsupported_claim"
            case_status = "no_action"
            cause_code = "NO_CAPTURED_PAYMENT_FOUND"
            parties = [{"party_type": "customer", "party_id": None}]
            refund_lines = []
            rec_refund = 0.0
            actions = ["NO_REFUND_CLAIM_UNSUPPORTED"]

        confidence = 0.95

    # 3. Payment investigation (for delivered orders with payment complaint)
    elif intent == "payment":
        tr.assign("payment-agent", "CHECK_PAYMENTS")
        pay_ev = await gateway.call("get_payments", case_id=cid, order_id=order_id)
        refs.append(tr.consumed("payment-agent", "get_payments", pay_ev))
        payments = pay_ev["data"].get("payments", [])
        for p in payments:
            if p.get("payment_reference"):
                known_entities["payment_references"].add(p["payment_reference"])
        tr.handoff("payment-agent", "PAYMENTS_CHECKED")

        tr.assign("policy-agent", "CHECK_POLICY_PAYMENTS")
        pol_ev = await gateway.call("get_policy", case_id=cid, topic="payments")
        pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
        refs.append(pol_ref)

        captured = [p for p in payments if p.get("status", "captured") == "captured"]
        total_captured = round(sum(float(p["payment_value"]) for p in captured), 2)
        expected_total = round(
            sum(float(it["price"]) + float(it["freight_value"]) for it in items), 2
        )

        # Detect duplicate captures: same (authorization_id, payment_value)
        seen_auth: dict[tuple[str | None, float], list[dict[str, Any]]] = {}
        for p in captured:
            key = (p.get("authorization_id"), round(float(p["payment_value"]), 2))
            seen_auth.setdefault(key, []).append(p)

        duplicates = [group[1:] for group in seen_auth.values() if len(group) > 1]
        if duplicates:
            dup_items = [p for sub in duplicates for p in sub]
            dup_amount = round(sum(float(p["payment_value"]) for p in dup_items), 2)
            tr.policy_decided("DUPLICATE_CAPTURE", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            primary_issue = "duplicate_charge"
            case_status = "action_required"
            cause_code = "DUPLICATE_PAYMENT_CAPTURE"
            parties = [{"party_type": "payment_provider", "party_id": None}]
            refund_lines = [
                {
                    "reason_code": "DUPLICATE_CAPTURE_REFUND",
                    "amount_brl": round(float(p["payment_value"]), 2),
                    "entity_id": p.get("payment_reference") or order_id,
                }
                for p in dup_items
            ]
            rec_refund = dup_amount
            actions = ["REFUND_DUPLICATE_CHARGE"]
        elif total_captured > expected_total + 0.01:
            overcharge = round(total_captured - expected_total, 2)
            tr.policy_decided("OVERCHARGE", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            primary_issue = "payment_mismatch"
            case_status = "action_required"
            cause_code = "PAYMENT_OVERCHARGE"
            parties = [{"party_type": "payment_provider", "party_id": None}]
            target_entity = (
                captured[0]["payment_reference"]
                if len(captured) == 1 and captured[0].get("payment_reference")
                else order_id
            )
            refund_lines = [
                {
                    "reason_code": "OVERCHARGE_REFUND",
                    "amount_brl": overcharge,
                    "entity_id": target_entity,
                }
            ]
            rec_refund = overcharge
            actions = ["REFUND_OVERCHARGE"]
        elif len(captured) > 1 and abs(total_captured - expected_total) <= 0.01:
            tr.policy_decided("VALID_SPLIT_PAYMENT", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            primary_issue = "valid_split_payment"
            case_status = "no_action"
            cause_code = "VALID_SPLIT_PAYMENT"
            parties = [{"party_type": "customer", "party_id": None}]
            refund_lines = []
            rec_refund = 0.0
            actions = ["EXPLAIN_SPLIT_PAYMENT"]
        else:
            tr.policy_decided("PAYMENT_MATCHES_TOTAL", [pol_ref])
            tr.handoff("policy-agent", "POLICY_APPLIED")

            primary_issue = "unsupported_claim"
            case_status = "no_action"
            cause_code = "PAYMENT_MATCHES_ORDER_TOTAL"
            parties = [{"party_type": "customer", "party_id": None}]
            refund_lines = []
            rec_refund = 0.0
            actions = ["NO_REFUND_CLAIM_UNSUPPORTED"]

        confidence = 0.95

    # 4. Delivery / Shipment investigation
    else:
        tr.assign("shipment-agent", "CHECK_SHIPMENT")
        ship_ev = await gateway.call("get_shipment", case_id=cid, order_id=order_id)
        refs.append(tr.consumed("shipment-agent", "get_shipment", ship_ev))
        ship_data = ship_ev["data"]
        if ship_data.get("shipment_id"):
            known_entities["shipment_ids"].add(ship_data["shipment_id"])
        tr.handoff("shipment-agent", "SHIPMENT_CHECKED")

        if ship_data.get("found") is False:
            primary_issue = "insufficient_evidence"
            case_status = "needs_investigation"
            cause_code = "SHIPMENT_NOT_FOUND"
            parties = [{"party_type": "unknown", "party_id": None}]
            refund_lines = []
            rec_refund = 0.0
            actions = ["ESCALATE_TO_MANUAL_REVIEW"]
            confidence = 0.3
        else:
            order_deliv = order_data.get("order_delivered_customer_date")
            ship_deliv = ship_data.get("delivered_at")
            if order_deliv and ship_deliv and order_deliv != ship_deliv:
                tr.assign("policy-agent", "RESOLVE_DATA_CONFLICT")
                ds_ev = await gateway.call("get_policy", case_id=cid, topic="data_sources")
                ds_ref = tr.consumed("policy-agent", "get_policy", ds_ev)
                refs.append(ds_ref)
                tr.policy_decided("PREFER_CARRIER_TRACKING", [ds_ref])
                tr.handoff("policy-agent", "DATA_CONFLICT_RESOLVED")
                data_conflicts.append(
                    {
                        "field": "delivered_at",
                        "sources": ["order", "shipment"],
                        "selected_source": "shipment",
                        "resolution_code": "PREFER_CARRIER_TRACKING",
                    }
                )

            auth_delivered = ship_deliv or order_deliv
            estimated = ship_data.get("estimated_delivery_date") or order_data.get(
                "order_estimated_delivery_date"
            )
            deliv_day = _calendar_day(auth_delivered)
            est_day = _calendar_day(estimated)

            tr.assign("policy-agent", "CHECK_POLICY_LATE_DELIVERY")
            pol_ev = await gateway.call("get_policy", case_id=cid, topic="late_delivery")
            pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
            refs.append(pol_ref)

            if deliv_day and est_day and deliv_day > est_day:
                handed_dt = _parse_dt(ship_data.get("handed_to_carrier_at"))
                limit_dts = [
                    dt
                    for it in items
                    if (dt := _parse_dt(it.get("shipping_limit_date"))) is not None
                ]
                max_limit_dt = max(limit_dts) if limit_dts else None
                freight_total = round(
                    sum(float(it["freight_value"]) for it in items), 2
                )

                if handed_dt and max_limit_dt and handed_dt > max_limit_dt:
                    tr.policy_decided("LATE_DELIVERY_SELLER", [pol_ref])
                    tr.handoff("policy-agent", "POLICY_APPLIED")
                    primary_issue = "late_delivery_seller"
                    cause_code = "SELLER_LATE_HANDOFF"
                    sellers = sorted(known_entities["seller_ids"])
                    parties = [
                        {
                            "party_type": "seller",
                            "party_id": sellers[0] if sellers else None,
                        }
                    ]
                else:
                    tr.policy_decided("LATE_DELIVERY_LOGISTICS", [pol_ref])
                    tr.handoff("policy-agent", "POLICY_APPLIED")
                    primary_issue = "late_delivery_logistics"
                    cause_code = "CARRIER_TRANSIT_DELAY"
                    parties = [
                        {
                            "party_type": "logistics_provider",
                            "party_id": ship_data.get("carrier_id"),
                        }
                    ]

                case_status = "action_required"
                refund_lines = [
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                        "amount_brl": freight_total,
                        "entity_id": order_id,
                    }
                ]
                rec_refund = freight_total
                actions = ["REFUND_SHIPPING_FEE"]
            else:
                tr.policy_decided("DELIVERED_ON_TIME", [pol_ref])
                tr.handoff("policy-agent", "POLICY_APPLIED")
                primary_issue = "unsupported_claim"
                case_status = "no_action"
                cause_code = "DELIVERED_ON_TIME"
                parties = [{"party_type": "customer", "party_id": None}]
                refund_lines = []
                rec_refund = 0.0
                actions = ["NO_REFUND_CLAIM_UNSUPPORTED"]

            confidence = 0.95

    draft = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": confidence,
        },
        "affected_entities": {k: sorted(v) for k, v in known_entities.items()},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": parties,
        },
        "evidence_refs": list(dict.fromkeys(refs))[:30],
        "data_conflicts": data_conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": rec_refund,
            "refund_lines": refund_lines,
        },
        "resolution_actions": actions,
    }

    final_out, ver_code = _verify_output(
        draft, case_id=cid, consumed_refs=tr.consumed_refs, known_entities=known_entities
    )
    tr.verified(ver_code, final_out["evidence_refs"])
    return final_out
