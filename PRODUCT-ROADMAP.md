# Product Roadmap

## Current state (v1.0 — open source)

Free, self-hosted Kalshi trading bot. Users bring their own API keys, run locally, keep all profits. Full paper trading + live trading with risk controls.

---

## Paid signals tier (v2.0)

### Concept

Offer a **hosted signal service** that tells subscribers what trades the bot would make — without them needing to run any code.

### What changes

1. **Signal API server** — New FastAPI/Flask service that runs the analysis pipeline (price aggregation, feature engineering, ML prediction, edge detection) and exposes signals via API/webhook.

2. **Signal format** — Each signal includes:
   - Ticker, side (YES/NO), suggested price
   - Edge size (cents), model confidence
   - Strategy that generated it
   - Time-to-close on the market
   - Entry/exit zones

3. **Delivery channels:**
   - REST API (poll)
   - WebSocket (real-time push)
   - Telegram bot
   - Discord webhook
   - Email digest (daily summary)

4. **Tiering:**
   | Tier | Price | What you get |
   |---|---|---|
   | Free | $0 | Open source bot, run it yourself |
   | Signals | $29/mo | Real-time trade signals via API/Telegram/Discord |
   | Pro | $99/mo | Signals + model confidence scores + portfolio suggestions + priority support |
   | Enterprise | Custom | Custom strategies, dedicated infrastructure, API rate limits |

5. **Auth layer** — API key system for paid subscribers. Rate limiting per tier.

6. **Signal history dashboard** — Web UI showing past signals, hit rate, P&L if you'd followed them.

### Code changes needed

| File/Module | Change |
|---|---|
| `signal_server.py` (new) | FastAPI app exposing `/signals`, `/signals/stream` (WebSocket), `/signals/history` |
| `auth.py` (new) | API key validation, tier checking, rate limiting |
| `notifier.py` (new) | Telegram bot, Discord webhook, email sender |
| `signal_store.py` (new) | PostgreSQL/Redis for signal history + subscriber management |
| `predictor.py` | Add `to_signal()` method that formats predictions as publishable signals |
| `edge_finder.py` | Add `to_signal()` on Edge class |
| `config.py` | Add signal server config (port, auth settings, notification endpoints) |
| `requirements.txt` | Add fastapi, uvicorn, redis, stripe (payments), python-telegram-bot |
| `docker-compose.yml` (new) | Containerized deployment for signal server |

### Revenue model

- Stripe for subscriptions
- 30-day free trial on Signals tier
- Annual discount (2 months free)
- Affiliate program: subscribers get 20% revenue share for referrals

### What NOT to sell

- Don't sell the bot itself. Keep it open source. The signal service is the product.
- Don't guarantee returns. Sell access to analysis, not financial advice.
- Don't manage other people's money. Signals only.

---

## Future (v3.0+)

- **Multi-asset expansion** — S&P 500, ETH, weather, politics
- **Backtesting framework** — Historical data replay for strategy testing
- **Strategy marketplace** — Users publish custom strategies, earn rev share when others subscribe
- **Mobile app** — iOS/Android signal viewer with push notifications
- **Copy trading** — Opt-in to mirror a top performer's trades (legal review needed)
