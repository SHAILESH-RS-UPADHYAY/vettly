# Contributing

Bug reports and small fixes are welcome.

1. Open an issue first for anything bigger than a small fix, so we can agree on the approach.
2. Run the app locally as described in the README.
3. Before you send a pull request, run the lint and the tests:
   ```bash
   ruff check . && ruff format --check .
   cd backend && python -m tests
   ```
4. Keep changes small and focused. Never commit `.env` files or real keys.
