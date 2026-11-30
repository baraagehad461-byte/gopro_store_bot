# GoPro Store Exported API (`/api/v1`) Developer Documentation

Versioned REST JSON API allowing authorized external bots, websites, and software systems to query authorized products, check balances, and place automated orders without operating a Telegram account.

> **Security Note:** All credentials below are placeholders. Never commit real production API keys or webhook secrets to source control.

---

## 1. Base URL & HTTPS Requirement

- **Base URL:** `https://YOUR_DOMAIN.example/api/v1`
- In production (`GOPRO_REQUIRE_HTTPS=1`), plain HTTP requests are rejected with `403 HTTPS_REQUIRED`.

---

## 2. Authentication

Pass your API key in **either** header:

- `Authorization: Bearer gp_live_YOUR_API_KEY_HERE`
- `X-API-Key: gp_live_YOUR_API_KEY_HERE`

API keys are shown **only once** at creation or rotation and stored as SHA-256 hashes on the server.

---

## 3. Rate Limits

- Each API client has a configurable per-minute sliding-window rate limit (default `60` requests/minute).
- Exceeding the limit returns `429 Too Many Requests` with error code `RATE_LIMITED`.

---

## 4. Endpoints

### 4.1 List Authorized Products
`GET /api/v1/products`

Returns only products and variants explicitly authorized for your API key (with your configured API-specific prices when set).

**Example Response (`200 OK`):**
```json
{
  "products": [
    {
      "product_id": "canva",
      "name": "🎨 كانفا برو (Canva Pro)",
      "description": "اشتراك كانفا برو الرسمي",
      "variants": [
        {
          "package_id": "canva_1y",
          "label": "سنة كاملة",
          "price": 180.0,
          "currency": "EGP",
          "requires_email": true,
          "available": true
        }
      ]
    }
  ]
}
```

### 4.2 Get Single Product
`GET /api/v1/products/{product_id}`

Returns product details and authorized variants, or `404 PRODUCT_NOT_FOUND` if the product does not exist or is not authorized for your key.

### 4.3 Check Client Balance & Payment Policy
`GET /api/v1/balance`

**Example Response (`200 OK`):**
```json
{
  "client_name": "Partner Store",
  "payment_policy": "prepaid",
  "balance": 1500.0,
  "credit_limit": 0.0,
  "currency": "EGP"
}
```

### 4.4 Create Order
`POST /api/v1/orders`

**Headers:**
- `Content-Type: application/json`
- `Idempotency-Key: unique-request-id-12345` *(required, or pass `idempotency_key` in JSON body)*

**Product Selection Methods:**
Select the item using `product_id` + `package_id` (or alias `variant_id`) returned by `GET /api/v1/products`.

**Request Body:**
```json
{
  "product_id": "canva",
  "package_id": "canva_1y",
  "quantity": 1,
  "customer_email": "customer@example.com",
  "customer_ref": "ext-cust-789",
  "idempotency_key": "order-2026-0001"
}
```

**Example Response (`201 Created`):**
```json
{
  "order_id": "API-A1B2C3D4",
  "product_id": "canva",
  "package_id": "canva_1y",
  "quantity": 1,
  "total_price": 180.0,
  "currency": "EGP",
  "payment_status": "payment_confirmed",
  "fulfillment_status": "completed",
  "status": "completed",
  "customer_ref": "ext-cust-789",
  "delivery": {
    "result": "INVITE_OR_LICENSE_DETAILS"
  },
  "created_at": "2026-11-30T17:00:00+00:00",
  "updated_at": "2026-11-30T17:00:02+00:00",
  "completed_at": "2026-11-30T17:00:02+00:00"
}
```

### 4.5 Get Order Status
`GET /api/v1/orders/{order_id}`

Accepts the `order_id` reference (e.g. `API-A1B2C3D4`). Strictly enforces order ownership—only orders belonging to the authenticated API client are returned.

---

## 5. Balance & Payment Behavior

- **`prepaid`:** Balance is atomically validated and debited in a serialized database transaction before fulfillment starts. Insufficient funds return `402 INSUFFICIENT_BALANCE` with zero deduction.
- **`postpaid`:** Debits up to `-credit_limit`. Exceeding credit limit returns `402 CREDIT_LIMIT_EXCEEDED`.
- **`manual` / unverified:** Orders are created in `awaiting_payment` and are **never** auto-fulfilled until verified.

---

## 6. Idempotency Usage

Always send a unique `Idempotency-Key` per logical purchase (`>= 4` characters).
Repeating `POST /api/v1/orders` with the same `Idempotency-Key` for the same client returns `200 OK` with `"idempotent_replay": true` and the original order—preventing double charges and duplicate fulfillment.

---

## 7. Order Status Definitions

| Status | Meaning |
| :--- | :--- |
| `awaiting_payment` | Payment authorization not yet verified |
| `payment_confirmed` | Payment verified/debited, awaiting fulfillment |
| `fulfillment_pending` | Queued for fulfillment |
| `processing` | External fulfillment in progress |
| `supplier_outcome_unknown` | Upstream timeout; awaiting safe reconciliation (do not duplicate) |
| `requires_admin_attention` | Manual delivery or admin review required |
| `completed` | Fulfilled; `delivery` contains result |
| `failed` | Confirmed failed before fulfillment |
| `cancelled` | Cancelled |
| `refunded` | Refunded |

---

## 8. Error Codes

All errors follow:
```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "Human-readable description"
  }
}
```

| HTTP | Code | Description |
| :--- | :--- | :--- |
| 400 | `INVALID_JSON` / `MISSING_PRODUCT_FIELDS` / `INVALID_QUANTITY` / `EMAIL_REQUIRED` / `MISSING_IDEMPOTENCY_KEY` | Request validation failure |
| 401 | `MISSING_API_KEY` / `INVALID_API_KEY` | Missing or invalid credential |
| 402 | `INSUFFICIENT_BALANCE` / `MIN_BALANCE_NOT_MET` / `CREDIT_LIMIT_EXCEEDED` | Insufficient funds, below min balance, or credit limit exceeded |
| 403 | `HTTPS_REQUIRED` / `CREDENTIAL_REVOKED` / `ACCOUNT_PENDING_APPROVAL` / `ACCOUNT_SUSPENDED` / `OPERATION_FORBIDDEN` / `PRODUCT_NOT_AUTHORIZED` | Authorization, account status, or transport security failure |
| 404 | `PRODUCT_NOT_FOUND` / `VARIANT_NOT_FOUND` / `ORDER_NOT_FOUND` | Resource missing or outside client scope |
| 429 | `RATE_LIMITED` / `DAILY_LIMIT_EXCEEDED` | Per-minute rate limit or daily order limit exceeded |

---

## 9. Webhook Signature Verification

If a `webhook_url` is configured on your API client, signed POST requests are sent with headers:
- `X-GoPro-Event`: e.g. `order.completed`, `order.refunded`
- `X-GoPro-Timestamp`: Unix epoch seconds
- `X-GoPro-Signature`: `v1=<hex_hmac_sha256>`

Signed payload format: `f"{timestamp}.{raw_body}"` using HMAC-SHA256 with your `whsec_YOUR_WEBHOOK_SECRET_HERE`.
Reject requests if `abs(now - timestamp) > 300` to prevent replay attacks.

```python
import hmac, hashlib, time

def verify_gopro_webhook(secret: str, timestamp: str, raw_body: bytes, signature: str) -> bool:
    if abs(int(time.time()) - int(timestamp)) > 300:
        return False
    msg = timestamp.encode("utf-8") + b"." + raw_body
    expected = "v1=" + hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())
```

---

## 10. Integration Examples

### cURL
```bash
curl -s -X POST "https://YOUR_DOMAIN.example/api/v1/orders" \
  -H "Authorization: Bearer gp_live_YOUR_API_KEY_HERE" \
  -H "Idempotency-Key: order-1001" \
  -H "Content-Type: application/json" \
  -d '{"product_id":"canva","package_id":"canva_1y","quantity":1,"customer_email":"user@example.com"}'
```

### Python
```python
import requests

BASE = "https://YOUR_DOMAIN.example/api/v1"
HEADERS = {"Authorization": "Bearer gp_live_YOUR_API_KEY_HERE"}

products = requests.get(f"{BASE}/products", headers=HEADERS, timeout=15).json()
order = requests.post(
    f"{BASE}/orders",
    headers={**HEADERS, "Idempotency-Key": "order-1001"},
    json={"product_id": "canva", "package_id": "canva_1y", "quantity": 1, "customer_email": "user@example.com"},
    timeout=20,
).json()
```

---

## 11. Self-Service Customer API Management (Telegram Bot)

Customers can manage their API access directly from the Telegram bot via **🔑 إدارة API**:

- **إنشاء مفتاح API:** Generates a unique key (`gp_live_...`) shown once in private chat (requires auto-approval or admin approval depending on store policy).
- **تغيير مفتاح API:** Immediately revokes the previous key hash and issues a new key while preserving balance, order history, and product permissions.
- **إلغاء مفتاح API:** Immediately disables the key without deleting balance or orders.
- **المنتجات المتاحة للربط / رصيد حسابي / طلبات API / سجل المعاملات:** Live catalog IDs, personalized prices/discounts, balance, orders, and ledger history.
- **شحن الرصيد:** Submits a top-up receipt for manual administrator confirmation before crediting API balance.
