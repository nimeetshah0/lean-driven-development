defmodule __PROJECT_NAMESPACE__.DiscountPolicy do
  @moduledoc """
  Pure discount calculation rules verified against Lean 4 specification.
  """

  defp clamp_percent(p), do: max(0, min(100, p))

  def evaluate_discount(%{
        subtotal_cents: subtotal_cents,
        tier: tier,
        coupon_percent: coupon_percent,
        hard_cap_percent: hard_cap_percent
      }) do
    safe_subtotal = max(0, subtotal_cents)
    tier_bonus = if tier == :vip, do: 10, else: 0
    raw_percent = clamp_percent(coupon_percent) + tier_bonus
    safe_cap = clamp_percent(hard_cap_percent)
    applied = min(raw_percent, safe_cap)
    discount = div(safe_subtotal * applied, 100)

    %{
      applied_percent: applied,
      final_cents: safe_subtotal - discount,
      capped: raw_percent > safe_cap
    }
  end
end
