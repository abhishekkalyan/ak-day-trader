# Alpaca paper trading spike (slice 4)

Status: written from the engineer's recollection of Alpaca's Trading API reference, not re-read from the live docs, and nothing here was called over the network. Treat each item as a claim to confirm against the API reference before the executor slice relies on it.

## Rate limits

- Believed: 200 requests per minute per account on the Trading API, with HTTP 429 when exceeded. The client does no throttling yet. The executor polls a handful of times per minute, well under that. Confirm.

## Read-back endpoints (as used by `broker.PaperClient`)

- Orders: `GET /v2/orders?status=all&nested=true`, and `GET /v2/orders:by_client_order_id?client_order_id=...` (404 when unknown).
- Positions: `GET /v2/positions`.
- Fills: `GET /v2/account/activities/FILL`.
- Account: `GET /v2/account`.

## Idempotency

- `client_order_id` is unique per account. A repeat POST with the same id is believed to return 422. The gate derives the id from the proposal hash, looks the id up before posting, and re-reads on a 422, so the same proposal creates one order.

## S8 (sell half at target, then stop to entry)

- A bracket order has one take-profit leg and one stop-loss leg for the full quantity, so it cannot sell half and then move the stop. Slice 4 sends a full-size bracket so the mandatory stop is attached from the start.
- Suggested for the executor slice: after the entry fills, cancel the bracket's legs and place two separate orders (sell half at the target, stop for the whole position), then when the half fills, replace the stop with a stop at entry for the remainder. Replacing legs of an order-triggers-order (OTO) order is documented as unsupported, so this needs the separate-order route. Open: wash-trade protection and "held for orders" quantity rules may reject a stop plus a limit sell that together cover more than the position; the two exit orders must be sized to fit, or placed as an OCO pair.
