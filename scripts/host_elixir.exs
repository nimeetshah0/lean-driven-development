defmodule Ldd.HostCodec do
  @codec_error "host_elixir: no JSON codec available. Use OTP >= 27 (built-in :json) or add {:jason, \"~> 1.4\"} to your mix.exs deps."

  def codec_error_message, do: @codec_error

  cond do
    Code.ensure_loaded?(:json) ->
      def available?, do: true

      def encode!(term) do
        :json.encode(term, &encode_value/2) |> IO.iodata_to_binary()
      end

      def decode!(bin) do
        bin |> :json.decode() |> null_to_nil()
      end

      defp encode_value(nil, _encoder), do: "null"
      defp encode_value(other, encoder), do: :json.encode_value(other, encoder)

      defp null_to_nil(:null), do: nil
      defp null_to_nil(list) when is_list(list), do: Enum.map(list, &null_to_nil/1)
      defp null_to_nil(map) when is_map(map), do: Map.new(map, fn {k, v} -> {k, null_to_nil(v)} end)
      defp null_to_nil(other), do: other

    Code.ensure_loaded?(Jason) ->
      def available?, do: true
      def encode!(term), do: Jason.encode!(term)
      def decode!(bin), do: Jason.decode!(bin)

    true ->
      def available?, do: false
      def encode!(_term), do: raise(@codec_error)
      def decode!(_bin), do: raise(@codec_error)
  end
end

defmodule Ldd.HostRunner do
  def main(argv) do
    cfg_path = List.last(argv)
    if is_nil(cfg_path) or not File.exists?(cfg_path) do
      IO.puts(:stderr, "Usage: mix run --no-start host_elixir.exs -- <bindings-json-file>")
      System.halt(2)
    end

    unless Ldd.HostCodec.available?() do
      IO.puts(:stderr, Ldd.HostCodec.codec_error_message())
      System.halt(2)
    end

    cfg = cfg_path |> File.read!() |> Ldd.HostCodec.decode!()

    dispatch =
      Map.new(cfg["bindings"] || [], fn b ->
        {mod, fun, arity} = parse_mfa!(b["host"])
        {b["lean"], Map.merge(b, %{"mod" => mod, "fun" => fun, "arity" => arity})}
      end)

    loop(dispatch)
  end

  defp loop(dispatch) do
    case IO.read(:stdio, :line) do
      :eof ->
        :ok

      {:error, reason} ->
        IO.puts(:stderr, "host_elixir read error: #{inspect(reason)}")
        System.halt(1)

      line ->
        trimmed = String.trim(line)

        if trimmed != "" do
          IO.write("\nLDD_JSON:" <> safe_handle(trimmed, dispatch) <> "\n")
        end

        loop(dispatch)
    end
  end

  # Never let a request crash the BEAM worker: bad JSON, throw/exit from host code,
  # and un-encodable results (tuples, PIDs, invalid UTF-8, structs without encoders)
  # are all reported as {ok: false} responses.
  defp safe_handle(line, dispatch) do
    req_id = extract_id(line)

    resp =
      try do
        handle_line(line, dispatch)
      rescue
        e -> %{"id" => req_id, "ok" => false, "error" => Exception.message(e)}
      catch
        kind, val -> %{"id" => req_id, "ok" => false, "error" => "#{kind}: #{inspect(val)}"}
      end

    try do
      Ldd.HostCodec.encode!(resp)
    rescue
      e -> encode_error(resp, "Unencodable host result: " <> Exception.message(e))
    catch
      kind, val -> encode_error(resp, "Unencodable host result: #{kind}: #{inspect(val)}")
    end
  end

  defp encode_error(resp, msg) do
    id = if is_map(resp), do: Map.get(resp, "id"), else: nil
    id = if is_integer(id) or is_binary(id), do: id, else: nil
    base = if is_map(resp) and Map.has_key?(resp, "cmd"), do: %{"cmd" => resp["cmd"]}, else: %{"id" => id}
    Ldd.HostCodec.encode!(Map.merge(base, %{"ok" => false, "error" => msg}))
  end

  defp extract_id(line) do
    case Regex.run(~r/"id"\s*:\s*(-?\d+)/, line) do
      [_, digits] -> String.to_integer(digits)
      _ -> nil
    end
  end

  defp handle_line(line, dispatch) do
    req = Ldd.HostCodec.decode!(line)

    unless is_map(req) do
      raise "Expected a JSON object request, got: #{inspect(req)}"
    end

    case req["cmd"] do
      "load_mutant" ->
        try do
          Code.put_compiler_option(:ignore_module_conflict, true)
          Code.compile_file(req["mutantPath"])
          %{"cmd" => "load_mutant", "ok" => true}
        rescue
          e ->
            %{"cmd" => "load_mutant", "ok" => false, "error" => Exception.message(e)}
        catch
          kind, val ->
            %{"cmd" => "load_mutant", "ok" => false, "error" => "#{kind}: #{inspect(val)}"}
        end

      _ ->
        dispatch_eval(req, dispatch)
    end
  end

  defp dispatch_eval(req, dispatch) do
    req_id = req["id"]

    case Map.get(dispatch, req["fn"]) do
      nil ->
        %{"id" => req_id, "ok" => false, "error" => "Unbound function: #{req["fn"]}"}

      b ->
        try do
          params = b["params"] || []
          arg_structs = b["argStructs"] || []
          key_style = b["keyStyle"] || "snake_atom"
          enum_style = b["enumStyle"] || "atom"
          raw_args = req["args"] || []

          converted_args =
            raw_args
            |> Enum.with_index()
            |> Enum.map(fn {val, idx} ->
              schema = Enum.at(params, idx, %{})["type"] || %{}
              struct_mod = Enum.at(arg_structs, idx)
              to_elixir(val, schema, key_style, enum_style, struct_mod)
            end)

          if length(converted_args) != b["arity"] do
            raise "Arity mismatch for #{b["host"]}: expected #{b["arity"]}, got #{length(converted_args)}"
          end

          raw_result = apply(b["mod"], b["fun"], converted_args)
          json_result = to_json_shape(raw_result, b["returnType"] || %{})
          %{"id" => req_id, "ok" => true, "result" => json_result}
        rescue
          e ->
            %{"id" => req_id, "ok" => false, "error" => Exception.message(e)}
        catch
          kind, val ->
            %{"id" => req_id, "ok" => false, "error" => "#{kind}: #{inspect(val)}"}
        end
    end
  end

  defp parse_mfa!(spec) do
    case Regex.run(~r/^(.+)\.([a-zA-Z0-9_!?]+)\/(\d+)$/, spec) do
      [_, mod_str, fun_str, arity_str] ->
        mod =
          mod_str
          |> String.split(".")
          |> Module.concat()

        fun = String.to_atom(fun_str)
        arity = String.to_integer(arity_str)
        {mod, fun, arity}

      _ ->
        raise "Invalid Elixir host binding '#{spec}'. Expected 'MyApp.Module.fun_name/arity'."
    end
  end

  defp to_elixir(nil, %{"kind" => "option"}, _ks, _es, _sm), do: nil
  defp to_elixir(val, %{"kind" => "option", "inner" => inner}, ks, es, sm), do: to_elixir(val, inner, ks, es, sm)

  defp to_elixir(val, %{"kind" => "list", "inner" => inner}, ks, es, _sm) when is_list(val) do
    Enum.map(val, &to_elixir(&1, inner, ks, es, nil))
  end

  defp to_elixir(val, %{"kind" => "enum"}, _ks, "atom", _sm) when is_binary(val), do: String.to_atom(val)
  defp to_elixir(val, %{"kind" => "enum"}, _ks, _es, _sm), do: val

  defp to_elixir(val, %{"kind" => "struct", "fields" => fields}, ks, es, struct_mod) when is_map(val) do
    field_map = Map.new(fields, fn f -> {f["name"], f["type"]} end)

    mapped =
      Map.new(val, fn {k, v} ->
        f_schema = Map.get(field_map, k, %{})
        converted_v = to_elixir(v, f_schema, ks, es, nil)
        {convert_key(k, ks), converted_v}
      end)

    if is_binary(struct_mod) and struct_mod != "" do
      mod = struct_mod |> String.split(".") |> Module.concat()
      struct!(mod, mapped)
    else
      mapped
    end
  end

  defp to_elixir(val, _schema, _ks, _es, _sm), do: val

  defp to_json_shape(nil, %{"kind" => "option"}), do: nil
  defp to_json_shape(val, %{"kind" => "option", "inner" => inner}), do: to_json_shape(val, inner)

  defp to_json_shape(val, %{"kind" => "list", "inner" => inner}) when is_list(val) do
    Enum.map(val, &to_json_shape(&1, inner))
  end

  defp to_json_shape(val, %{"kind" => "enum"}) when is_atom(val), do: Atom.to_string(val)
  defp to_json_shape(val, %{"kind" => "enum"}), do: val

  defp to_json_shape(%_{} = struct_val, schema) do
    struct_val |> Map.from_struct() |> to_json_shape(schema)
  end

  defp to_json_shape(val, %{"kind" => "struct", "fields" => fields}) when is_map(val) do
    field_map = Map.new(fields, fn f -> {f["name"], f["type"]} end)

    Map.new(val, fn {k, v} ->
      camel_k = to_camel(to_string(k))
      f_schema = Map.get(field_map, camel_k, %{})
      {camel_k, to_json_shape(v, f_schema)}
    end)
  end

  defp to_json_shape(val, _schema), do: val

  defp convert_key(k, "camel_string"), do: k
  defp convert_key(k, "snake_string"), do: to_snake(k)
  defp convert_key(k, "snake_atom"), do: k |> to_snake() |> String.to_atom()

  defp to_snake(str) do
    str
    |> String.replace(~r/([A-Z]+)([A-Z][a-z])/, "\\1_\\2")
    |> String.replace(~r/([a-z\d])([A-Z])/, "\\1_\\2")
    |> String.downcase()
  end

  defp to_camel(str) do
    case String.split(str, "_") do
      [first | rest] ->
        first <> Enum.map_join(rest, "", &String.capitalize/1)

      _ ->
        str
    end
  end
end

Ldd.HostRunner.main(System.argv())
