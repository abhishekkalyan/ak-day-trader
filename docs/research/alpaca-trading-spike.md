# Alpaca paper trading spike (slice 4)

Status: the original note was written from the engineer's recollection of Alpaca's Trading API reference. It has since been checked against the live docs by a research pass (fetched 2026-12-20). Each claim below is marked CONFIRMED (with the official page) or UNCONFIRMED.

Caveat on the checking: the research summariser read the pages second-hand (the pages were summarised by a small model), so quotes are as it returned them and some are close to paraphrase. Check every load-bearing quote by eye against the page before the executor slice relies on it. Nothing here was called over the network.

Page shorthand used below:

- Orders page: https://docs.alpaca.markets/docs/orders-at-alpaca
- Create order reference: https://docs.alpaca.markets/reference/postorder
- Paper trading page: https://docs.alpaca.markets/docs/paper-trading
- Websocket streaming page: https://docs.alpaca.markets/docs/websocket-streaming
- Cancel order reference: https://docs.alpaca.markets/reference/deleteorderbyorderid-1
- Common errors article (Alpaca's learn site, secondary): https://alpaca.markets/learn/how-to-fix-common-trading-api-errors-at-alpaca

## Paper base URL

- CONFIRMED: `https://paper-api.alpaca.markets` (Paper trading page and Create order reference).

## Rate limits

- UNCONFIRMED: 200 requests per minute per account on the Trading API. The only official rate-limits page found (https://docs.alpaca.markets/docs/rate-limits) is for the Broker API and gives no Trading API number. The 200 figure appeared only in forum and aggregator results.
- CONFIRMED (Broker rate-limits page only): the status line "HTTP 429 Too Many Requests". Whether the Trading API uses 429 the same way is not confirmed there.
- The client does no throttling yet. The executor polls a handful of times per minute.

## Read-back endpoints (as used by `broker.PaperClient`)

- `GET /v2/orders:by_client_order_id`: PARTIAL. The endpoint is listed at https://docs.alpaca.markets/reference/getorderbyclientorderid but the page content was not read. The "404 when unknown" behaviour is UNCONFIRMED.
- `GET /v2/orders?status=all&nested=true`, `GET /v2/positions`, `GET /v2/account/activities/FILL`, `GET /v2/account`: UNCONFIRMED. The research did not check these.
- Order status `partially_filled` ("The order has been partially filled."): CONFIRMED on the Orders page. Polling as the way to detect fills is UNCONFIRMED as a recommendation.

## Idempotency

- `client_order_id` accepts up to 128 characters and is generated if not sent: CONFIRMED (Create order reference).
- "Unique per account": UNCONFIRMED. The common errors article says a unique `client_order_id` is needed "for each active order", so uniqueness across all time is not established.
- A repeat POST returning 422: supported only by the common errors article (message "client_order_id must be unique"). It is not in the API reference, and the exact error code is UNCONFIRMED. The API reference documents 422 only as "Input parameters are not recognized." (CONFIRMED). The design of looking the id up before posting is sensible either way.
- The gate's design (`src/daytrader/gate.py`), not a claim about Alpaca: it derives `client_order_id` from the proposal hash, looks the id up before posting, and re-reads it on a 422, with the aim that the same proposal creates only one order.

## Stop-limit entries

Decision status: the human has decided on a stop-limit entry (buy only if price breaks above the signal high, with a mandatory stop loss and profit target). The human has NOT yet chosen between the two designs below.

### What the docs say

- stop_limit needs both prices: CONFIRMED. `stop_price` is "required if type is `stop` or `stop_limit`" and `limit_price` is "Required if type is `limit` or `stop_limit`" (Create order reference; Orders page).
- stop_limit semantics: CONFIRMED. "Once the stop price is reached, the stop-limit order becomes a limit order to buy or sell at the limit price or better." (Orders page).
- Time in force `day` and `gtc` are valid for equities: CONFIRMED (Create order reference; the other values listed are opg, cls, ioc, fok).
- Extended hours accept only limit orders: CONFIRMED. "Only limit orders with `time_in_force` set to `day` or `gtc` orders are accepted as extended hours eligible." Any other type is rejected, so a stop_limit entry cannot be extended-hours (Orders page).
- Whether a bracket or OTO parent may be `stop` or `stop_limit`: UNCONFIRMED. The docs neither say it is allowed nor forbid it. The examples use a market entry (Orders page) and a limit entry (Create order reference). Do not rely on it until a paper experiment shows it works.
- OTO is a variant of bracket with one of `take_profit` or `stop_loss` required: CONFIRMED. The parent type for OTO is UNCONFIRMED, as above.
- OCO is exit-only and its type must be limit: CONFIRMED. "currently only exit order is supported" and "The type parameter must always be \"limit\"" (Orders page).
- Bracket legs stay inactive until the entry fully fills: CONFIRMED. "The second and third orders won't be active until the first order is completely filled." (Orders page).
- Bracket: no extended hours, time in force `day` or `gtc`: CONFIRMED (Orders page).
- Bracket price relation for a buy (`take_profit.limit_price` above `stop_loss.stop_price`): CONFIRMED (Orders page).
- Stop-loss leg base-price rule: CONFIRMED that the stop must be at least $0.01 below the base price for a sell stop-loss, and that the base price is the entry's limit price when the entry type is limit. What the base price is for a stop or stop_limit entry is UNCONFIRMED.
- A partially filled take-profit shrinks the stop-loss quantity to the remainder: CONFIRMED (Orders page).
- When one exit order fills the other is canceled, but in very fast markets both may fill before the cancel lands: CONFIRMED (Orders page).
- Cancelling one order in a bracket group cancels the remaining open orders in the group: CONFIRMED on the Orders page. The cancel reference page is silent about legs.
- Validation of stop and limit against the market price (for example buy limit versus stop): UNCONFIRMED. The only rule found is that stop limit orders require both prices.
- Paper support for stop_limit: UNCONFIRMED. The Paper trading page does not list order types beyond limit. The Create order reference lists stop_limit with no paper exclusion.
- Behaviour of a manual OCO sized against a partly filled entry: UNCONFIRMED. The Paper trading page says about 10% of eligible fills are partial.
- The two-step "entry then exits on fill" pattern as a documented recommendation: UNCONFIRMED. The only support is a code comment on https://docs.alpaca.markets/docs/working-with-orders suggesting the order be split in two.

### Fill detection and cancel

- The `trade_updates` websocket stream carries the events `new`, `fill`, `partial_fill` and `canceled` (also `expired` and `replaced`): CONFIRMED (Websocket streaming page). Paper endpoint `wss://paper-api.alpaca.markets/stream`.
- Cancel (`DELETE /v2/orders/{id}`) returns 204 when accepted and 422 when the order is no longer cancelable: CONFIRMED (Cancel order reference).

### The two designs under consideration

Design A, stop-limit parent bracket (one call). Send `order_class=bracket` with a `stop_limit` parent, so the stop and target are attached from the start. This is only acceptable if a paper experiment shows that paper accepts it, that the legs activate only on full fill, and what base price the stop-loss validation uses. Until that is verified it must not ship.

Design B, two-step. Place a simple `stop_limit` buy (`stop_price` at the signal high, `limit_price` a small buffer above, `time_in_force=day`, unique `client_order_id`, no extended hours). On `fill` from `trade_updates` (with polling `GET /v2/orders/{id}` as fallback), place a sell OCO sized to the filled quantity (take-profit limit plus stop-loss; the research gives the stop-loss leg as a `stop` or a `stop_limit`, without quoting a page for that). This relies only on documented order types, though partial-fill exit sizing is undocumented. It has a window between the fill and the exit placement in which no stop is live. Mitigate by placing the exits immediately and treating a failure to place them as an emergency close. On `partial_fill`, do not rely on Alpaca to size the exits: wait for `fill`, or resize to the filled quantity. If the entry is unfilled at the deadline, cancel it; a 422 means it already filled or is not cancelable, so reconcile positions.

In both designs the app must reject any proposal without a stop before the entry is sent, and never leave a filled position without an exit order. A stop_limit entry that gaps past its limit stays unfilled, which is acceptable for a breakout.

Decision needed from the human: choose Design A (subject to the paper experiment) or Design B.

## S8 (sell half at target, then stop to entry)

- A bracket order has one take-profit leg and one stop-loss leg for the full quantity, so it cannot sell half and then move the stop: consistent with the confirmed leg behaviour above (a partial take-profit shrinks the stop quantity). Slice 4 sends a full-size bracket so the mandatory stop is attached from the start.
- Suggested for the executor slice: after the entry fills, cancel the bracket's legs and place two separate orders (sell half at the target, stop for the whole position), then when the half fills, replace the stop with a stop at entry for the remainder.
- Replacing legs of an OTO order is unsupported: CONFIRMED ("Like bracket orders, order replacement is not supported yet.", Orders page). The separate-order route is therefore needed.
- Wash-trade and held-for-orders rules: PARTLY CONFIRMED. The Create order reference 403 text covers a limit that "would cross an open order on the other side of the same symbol" (wash trade). The common errors article notes that bracket child orders reserve shares, so a new sell requires cancelling the legs first. The suggestion that an OCO pair avoids the problem is UNCONFIRMED, so the two exit orders must be sized to fit.

## Still not verified

Stop-limit price validation against the market, paper support for stop_limit, an official source for 200 requests per minute, the exact duplicate `client_order_id` error code, manual OCO behaviour after a partial entry fill, the content of the by-client-order-id page and its 404, and the read-back endpoints other than by-client-order-id.
