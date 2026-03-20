# Contributing

Contributions welcome. Here's how to get involved.

## Getting started

1. Fork the repo
2. Clone your fork
3. Create a virtual environment: `python3 -m venv venv && source venv/bin/activate`
4. Install dependencies: `pip install -r requirements.txt`
5. Copy `.env.example` to `.env` and fill in your Kalshi API credentials

## What to work on

Check the [issues](../../issues) for open tasks. Good first contributions:

- **New strategies** — Add a strategy class in `strategies.py` or a new file. Register it in `STRATEGIES` dict.
- **Better features** — Improve `feature_engine.py` with additional technical indicators.
- **More exchanges** — Add exchange endpoints in `price_aggregator.py`.
- **Tests** — There aren't enough. Any test coverage helps.
- **Documentation** — Improve docstrings, add examples.
- **Bug fixes** — If something breaks, fix it and PR.

## Adding a new strategy

1. Create a class that inherits from `Strategy` in `strategies.py`
2. Implement the `evaluate(self, ticker, market_data, client)` method
3. Return a dict with `signal`, `confidence`, `reason`, and optionally `suggested_price`
4. Register it in the `STRATEGIES` dict at the bottom of `strategies.py`

```python
class MyStrategy(Strategy):
    name = "my_strategy"
    description = "What it does in one line"

    def evaluate(self, ticker, market_data, client):
        # Your logic here
        return {
            "signal": Signal.BUY_YES,
            "confidence": 0.7,
            "reason": "Why this trade makes sense",
            "suggested_price": 45,
        }
```

## Code style

- No linter enforced yet. Just be consistent with existing code.
- Docstrings on modules and classes.
- Type hints appreciated but not required.
- Keep it simple. This isn't enterprise software.

## Pull requests

1. Branch from `main`
2. Keep PRs focused — one feature or fix per PR
3. Test your changes with paper trading before submitting
4. Describe what you changed and why

## Secrets

Never commit API keys, private keys, or `.env` files. The `.gitignore` is set up to prevent this, but double-check before pushing.

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
