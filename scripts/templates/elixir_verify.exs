# Standalone Elixir conformance runner (no application/Ecto boot).
# Run vectors-only (zero Lean required):
#   mix run --no-start formal/elixir_verify.exs
# Run live against compiled Lean oracle:
#   mix run --no-start formal/elixir_verify.exs --live

defmodule Ldd.JsonCodec do
  if Code.ensure_loaded?(:json) do
    def encode!(term), do: :json.encode(term) |> IO.iodata_to_binary()
    def decode!(bin), do: :json.decode(bin)
  else
    def encode!(term), do: Jason.encode!(term)
    def decode!(bin), do: Jason.decode!(bin)
  end
end

defmodule Ldd.ExampleHost do
  # Replace this with a call to your pure Elixir business-logic module.
  def evaluate_op("evaluateDiscount", %{
        "subtotalCents" => subtotal,
        "tier" => tier,
        "couponPercent" => coupon,
        "hardCapPercent" => cap
      }) do
    clamp = fn p -> max(0, min(100, p)) end
    safe_subtotal = max(0, subtotal)
    tier_bonus = if tier == "vip", do: 10, else: 0
    raw_percent = clamp.(coupon) + tier_bonus
    safe_cap = clamp.(cap)
    applied = min(raw_percent, safe_cap)
    discount = div(safe_subtotal * applied, 100)

    %{
      "appliedPercent" => applied,
      "finalCents" => safe_subtotal - discount,
      "capped" => raw_percent > safe_cap
    }
  end
end

defmodule Ldd.ElixirVerify do
  @vectors_path Path.expand("vectors.ndjson", __DIR__)
  @oracle_bin Path.expand(".lake/build/bin/oracle", __DIR__)

  def run(args) do
    cond do
      "--update-vectors" in args ->
        update_vectors!()

      "--live" in args ->
        verify_vectors!()
        verify_live!()

      true ->
        verify_vectors!()
    end
  end

  defp verify_vectors! do
    lines =
      @vectors_path
      |> File.read!()
      |> String.split(~r/\r?\n/, trim: true)

    if lines == [] do
      raise "formal/vectors.ndjson must contain at least one vector"
    end

    Enum.with_index(lines, 1)
    |> Enum.each(fn {line, idx} ->
      vec = Ldd.JsonCodec.decode!(line)
      actual = Ldd.ExampleHost.evaluate_op(vec["op"], vec["input"])
      expected = vec["expected"]

      if actual != expected do
        raise "Vector mismatch at line #{idx} (#{vec["scenario"] || vec["op"]}): expected=#{inspect(expected)} actual=#{inspect(actual)}"
      end
    end)

    IO.puts("✓ Vectors conformance passed (#{length(lines)} cases, no Lean required)")
  end

  defp update_vectors! do
    {out, 0} = System.cmd(@oracle_bin, ["--emit-vectors"])
    File.write!(@vectors_path, out)
    IO.puts("✓ Updated formal/vectors.ndjson from Lean oracle")
  end

  defp verify_live! do
    port =
      Port.open({:spawn_executable, @oracle_bin}, [
        :binary,
        :exit_status,
        {:line, 1_048_576},
        {:args, ["--eval"]}
      ])

    :rand.seed(:exsplus, {2026, 12, 10})

    for id <- 1..1000 do
      input = %{
        "subtotalCents" => Enum.random([-100, 0, 1, 99, 100, 999, 10000, 250_000]),
        "tier" => Enum.random(["standard", "vip"]),
        "couponPercent" => Enum.random([-10, 0, 5, 25, 50, 95, 120]),
        "hardCapPercent" => Enum.random([-5, 0, 10, 30, 50, 100, 120])
      }

      req = %{"id" => id, "op" => "evaluateDiscount", "input" => input}
      Port.command(port, Ldd.JsonCodec.encode!(req) <> "\n")

      resp =
        receive do
          {^port, {:data, {:eol, line}}} ->
            Ldd.JsonCodec.decode!(line)

          {^port, {:exit_status, status}} ->
            raise "Lean oracle exited prematurely with status #{status}"
        after
          10_000 ->
            raise "Timed out waiting for Lean oracle response on case #{id}"
        end

      if resp["id"] != id or resp["ok"] != true do
        raise "Oracle error on case #{id}: #{inspect(resp)}"
      end

      actual = Ldd.ExampleHost.evaluate_op("evaluateDiscount", input)

      if actual != resp["result"] do
        raise "Lean ↔ Elixir mismatch on case #{id}: input=#{inspect(input)} lean=#{inspect(resp["result"])} elixir=#{inspect(actual)}"
      end
    end

    Port.close(port)
    IO.puts("✓ Live streaming differential fuzzing passed (1000/1000 matches)")
  end
end

Ldd.ElixirVerify.run(System.argv())
