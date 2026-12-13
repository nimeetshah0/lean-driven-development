namespace __PROJECT_NAMESPACE__.DiscountPolicy

inductive CustomerTier where
  | standard
  | vip

structure DiscountInput where
  subtotalCents : Int
  tier : CustomerTier
  couponPercent : Int
  hardCapPercent : Int

structure DiscountDecision where
  appliedPercent : Int
  finalCents : Int
  capped : Bool

def clampPercent (p : Int) : Int :=
  if p < 0 then 0 else if p > 100 then 100 else p

private theorem clampPercent_bounds (p : Int) : 0 ≤ clampPercent p ∧ clampPercent p ≤ 100 := by
  unfold clampPercent; grind

def evaluateDiscount (input : DiscountInput) : DiscountDecision :=
  let safeSubtotal := if input.subtotalCents < 0 then 0 else input.subtotalCents
  let tierBonus := match input.tier with | .vip => 10 | .standard => 0
  let rawPercent := clampPercent input.couponPercent + tierBonus
  let safeCap := clampPercent input.hardCapPercent
  let applied := if rawPercent > safeCap then safeCap else rawPercent
  let discount := (safeSubtotal * applied) / 100
  {
    appliedPercent := applied
    finalCents := safeSubtotal - discount
    capped := rawPercent > safeCap
  }

theorem applied_percent_never_exceeds_cap (input : DiscountInput) :
    (evaluateDiscount input).appliedPercent ≤ clampPercent input.hardCapPercent := by
  unfold evaluateDiscount; dsimp only; split <;> omega

theorem final_cents_non_negative (input : DiscountInput) :
    0 ≤ (evaluateDiscount input).finalCents := by
  unfold evaluateDiscount; dsimp only
  have hCap := clampPercent_bounds input.hardCapPercent
  have hCoupon := clampPercent_bounds input.couponPercent
  have hMul : (if input.subtotalCents < 0 then (0 : Int) else input.subtotalCents) *
      (if clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0) > clampPercent input.hardCapPercent then clampPercent input.hardCapPercent else clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0)) ≤
      (if input.subtotalCents < 0 then (0 : Int) else input.subtotalCents) * 100 := by
    apply Int.mul_le_mul_of_nonneg_left <;> grind
  omega

theorem zero_cap_forces_zero_discount (input : DiscountInput)
    (hZeroCap : input.hardCapPercent ≤ 0) :
    (evaluateDiscount input).appliedPercent = 0 := by
  unfold evaluateDiscount clampPercent; grind

end __PROJECT_NAMESPACE__.DiscountPolicy
