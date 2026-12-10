# Architecture Record · Day 24 · Track 3

## 1. System overview

Hệ thống điều tra khiếu nại theo mô hình multi-agent dựa trên MCP Evidence Gateway:

```text
inputs/<case_id>.json
   │
   ▼
Coordinator (solve_case) ──[task_assigned]──► Order-Agent ──► get_order, get_order_items
   │                                                                   │
   ├──[task_assigned]──► Payment-Agent ──► get_payments                │
   ├──[task_assigned]──► Refund-Agent  ──► get_refunds                 │
   ├──[task_assigned]──► Shipment-Agent ─► get_shipment                │
   └──[task_assigned]──► Policy-Agent  ──► get_policy(topic)           │
                                                                       ▼
   Coordinator ◄──[handoff + evidence_refs]────────────────── ResilientGateway ──► MCP Server
        │
        ▼
   Verifier (_verify_output) ──[verification_completed]──► outputs/<case_id>.json + traces/trace.jsonl
```

Mỗi case được cô lập theo `case_id`. Mọi dữ liệu thực tế đều đi qua `ResilientGateway` tới MCP Evidence Gateway và trả về `evidence_ref` có thể kiểm chứng trong `audit.jsonl`.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ ý định khiếu nại, giao việc theo trạng thái đơn và ý định, tổng hợp output nháp | `task_assigned` tới từng specialist, gửi draft tới `verifier` |
| Order/item (`order-agent`) | `case_id`, `order_id` | Gọi `get_order`, `get_order_items`; kiểm tra tồn tại đơn (`found`), trích xuất `item_id`, `seller_id`, `price`, `freight_value`, `shipping_limit_date` | `tool_result_consumed`, `handoff` (`ORDER_FOUND` hoặc `ORDER_NOT_FOUND`) |
| Payment (`payment-agent`) | `case_id`, `order_id` | Gọi `get_payments`; tổng hợp các giao dịch `captured`, phát hiện `duplicate_charge` (cùng `authorization_id` + `payment_value`), `payment_mismatch` hoặc `valid_split_payment` | `tool_result_consumed`, `handoff` (`PAYMENTS_CHECKED`) |
| Refund (`refund-agent`) | `case_id`, `order_id` | Gọi `get_refunds` cho đơn `canceled`/`unavailable`; xác định trạng thái `pending` hoặc `failed` | `tool_result_consumed`, `handoff` (`REFUNDS_CHECKED`) |
| Shipment (`shipment-agent`) | `case_id`, `order_id` | Gọi `get_shipment`; kiểm tra `delivered_at`, `estimated_delivery_date`, `handed_to_carrier_at`, `carrier_id` và phát hiện xung đột với `order` | `tool_result_consumed`, `handoff` (`SHIPMENT_CHECKED`) |
| Policy (`policy-agent`) | `case_id`, `topic` | Gọi `get_policy(topic)` (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) để áp dụng luật nghiệp vụ và phân giải xung đột nguồn | `tool_result_consumed`, `policy_decided`, `handoff` (`POLICY_APPLIED` / `DATA_CONFLICT_RESOLVED`) |
| Verifier (`verifier`) | Output nháp, `consumed_refs`, `known_entities` | Không gọi MCP tool; kiểm tra bất biến trước khi chốt và hạ cấp về `insufficient_evidence` nếu vi phạm | `verification_completed` (`PASS` hoặc `DOWNGRADE_...`) |

Quyền gọi tool được tách biệt theo miền: chỉ specialist phụ trách miền đó mới được gọi tool tương ứng; `coordinator` và `verifier` không gọi MCP tool trực tiếp.

## 3. Giao tiếp giữa các agent

- **Correlation**: Mọi event và lời gọi tool đều gắn `case_id`. `ResilientGateway.forget_case(case_id)` xóa cache khi kết thúc mỗi case để không rò rỉ dữ liệu giữa các case.
- **Điều kiện handoff**:
  - `order-agent` chạy đầu tiên: nếu `found == false` thì `handoff(ORDER_NOT_FOUND)` và kết thúc sớm ở `insufficient_evidence`; nếu `found == true` thì `handoff(ORDER_FOUND)`.
  - Đơn `canceled` hoặc `unavailable` luôn đi qua `refund-agent` và `payment-agent`, sau đó `policy-agent`.
  - Đơn `delivered` đi qua `payment-agent` (nếu khiếu nại liên quan thanh toán) hoặc `shipment-agent` (nếu khiếu nại giao hàng/chung), sau đó `policy-agent`.
- **Tránh vòng lặp & timeout**: Luồng thực thi là DAG có thứ tự cố định (Order → Domain Specialists → Policy → Verifier), không có chu trình handoff. Mỗi lời gọi MCP có `call_timeout=60.0s` và tối đa `max_attempts=3`.
- **Trace**: Chỉ ghi `event_type`, `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs`; không ghi prompt hay PII.

## 4. Evidence lifecycle

1. Mọi response từ MCP server được `mcp_gateway.py` kiểm tra theo schema `mcp-evidence-response-v1`.
2. Ngay khi nhận kết quả, agent gọi `tr.consumed(actor, tool_name, evidence)` để ghi `tool_result_consumed` và thêm `evidence_ref` vào tập `consumed_refs` của case.
3. Output cuối cùng chỉ đưa vào `evidence_refs` các ref đã nằm trong `consumed_refs` của chính `case_id` đó (tối đa 30 ref, khử trùng lặp).
4. `verifier` đối chiếu lại toàn bộ `evidence_refs` trong output với `consumed_refs`.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`503 service unavailable, try again`) | Có: tối đa 3 lần, exponential backoff + jitter (`base_delay=0.5s`, `max_delay=8.0s`, `call_timeout=60s` trong `resilience.py`) | Hết retry thì `GatewayError(transient)`, CLI chuyển case sang `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found (`not found` / `unknown order` hoặc `data.found=false`) | Không: cache âm theo idempotency key | Nếu `data.found=false`, `order-agent` kết luận `insufficient_evidence` và trích dẫn chính ref vắng mặt đó | `handoff(ORDER_NOT_FOUND)`, `verification_completed(PASS)` |
| Response sai evidence contract | Không | `GatewayError(invalid_response)`, CLI fallback không dùng dữ liệu lỗi | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (`_classify_intent` bằng regex) | Không trace prompt |
| Source conflict (`order.delivered_at != shipment.delivered_at`) | Không (dữ liệu hợp lệ nhưng lệch nguồn) | `policy-agent` gọi `get_policy(topic="data_sources")`, chọn nguồn `shipment` (carrier tracking) và ghi vào `data_conflicts` | `policy_decided(PREFER_CARRIER_TRACKING)`, `handoff(DATA_CONFLICT_RESOLVED)` |
| Invalid specialist result / invariant failure | Không | `verifier` hạ cấp kết luận về `insufficient_evidence` / `needs_investigation`, `recommended_refund_brl=0.0`, `confidence=0.25` | `verification_completed(DOWNGRADE_...)` |

Kiểm thử offline: `day24 simulate` và `pytest -q` (xem `docs/resilience.md`).

## 6. Verification invariants

Trước khi finalize, `_verify_output` kiểm tra các bất biến sau:

1. **Case scope**: `output["case_id"] == case_id`.
2. **Evidence ownership**: `evidence_refs` không rỗng (trừ khi thiếu `referenced_order_ids`) và mọi ref đều thuộc `consumed_refs` của chính case này.
3. **Entity scope**: Mọi ID trong `affected_entities` (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) phải xuất hiện trong evidence đã nhận.
4. **Money totals**: `abs(recommended_refund_brl - sum(refund_lines[].amount_brl)) <= 0.01`.
5. **Status & action consistency**: `no_action` phải có `recommended_refund_brl == 0`; `action_required` phải có ít nhất một hành động trong `resolution_actions`; `insufficient_evidence` phải có `recommended_refund_brl == 0` và `confidence <= 0.5`.
6. **Confidence bounds**: `0.0 <= confidence <= 1.0`.

## 7. Reproducibility

- **Cấu hình**: Rules-only (`LLM_PROVIDER=` để trống trong `.env`), `MCP_ENDPOINT=http://127.0.0.1:8001/mcp`.
- **Dependencies**: Khai báo trong `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`), chạy trên Python 3.14 trong `.venv` cục bộ.
- **Concurrency & retry**: Xử lý tuần tự từng case trong `day24 run`, `RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, jitter=0.25, call_timeout=60.0)`.
- **Lệnh chạy tái lập**:
  - `pytest -q`
  - `day24 simulate`
  - `day24 mock-server` (terminal riêng)
  - `day24 run --note "final" && day24 validate && day24 package && day24 verify --mssv 2A202603979`
