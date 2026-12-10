# Elixir Adapter Guide

## Avoiding Application / Ecto Boot Overhead

Many Phoenix/Elixir repositories call `Application.ensure_all_started(:my_app)` and initialize the Ecto SQL Sandbox on line 1–4 of `test/test_helper.exs`. Because `mix test --no-start` still executes `test/test_helper.exs`, it will still boot the application and database pool.

To keep LDD verification isolated and fast, run the standalone script directly via:
```bash
mix run --no-start formal/elixir_verify.exs
mix run --no-start formal/elixir_verify.exs --live
```

## JSON & Persistent Port Streaming

- **JSON:** `elixir_verify.exs` auto-detects OTP 27+ built-in `:json` and falls back to `Jason`, requiring zero changes to `mix.exs` or `mix.lock`.
- **Port streaming:** `Port.open({:spawn_executable, oracle_bin}, [:binary, :exit_status, {:line, 1_048_576}, {:args, ["--eval"]}])` keeps a single Lean oracle process alive across all 1,000+ cases.
- **Optional `StreamData`:** Once the pure Elixir module is extracted, you can wrap the persistent `Port` inside an `ExUnit` `StreamData` property for automatic counterexample shrinking.
