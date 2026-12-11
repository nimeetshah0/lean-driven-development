namespace __PROJECT_NAMESPACE__.DiscountPolicy

inductive CustomerTier where
  | standard
  | vip
  deriving Repr, DecidableEq

structure DiscountInput where
  subtotalCents : Int
  tier : CustomerTier
  couponPercent : Int
  hardCapPercent : Int
  deriving Repr, DecidableEq

structure DiscountDecision where
  appliedPercent : Int
  finalCents : Int
  capped : Bool
  deriving Repr, DecidableEq

def clampPercent (p : Int) : Int :=
  if p < 0 then 0 else if p > 100 then 100 else p

private theorem clampPercent_bounds (p : Int) : 0 ≤ clampPercent p ∧ clampPercent p ≤ 100 := by
  unfold clampPercent
  by_cases hNeg : p < 0
  · simp [hNeg]
  · by_cases hHigh : p > 100
    · simp [hNeg, hHigh]
    · simp [hNeg, hHigh]; omega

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
  unfold evaluateDiscount
  dsimp only
  split <;> omega

theorem final_cents_non_negative (input : DiscountInput) :
    0 ≤ (evaluateDiscount input).finalCents := by
  unfold evaluateDiscount
  dsimp only
  have hCap := clampPercent_bounds input.hardCapPercent
  have hCoupon := clampPercent_bounds input.couponPercent
  have hSub0 : 0 ≤ (if input.subtotalCents < 0 then (0 : Int) else input.subtotalCents) := by
    split <;> omega
  have hApp100 : (if clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0) > clampPercent input.hardCapPercent then clampPercent input.hardCapPercent else clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0)) ≤ 100 := by
    split <;> omega
  have hMul : (if input.subtotalCents < 0 then (0 : Int) else input.subtotalCents) *
      (if clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0) > clampPercent input.hardCapPercent then clampPercent input.hardCapPercent else clampPercent input.couponPercent + (match input.tier with | .vip => 10 | .standard => 0)) ≤
      (if input.subtotalCents < 0 then (0 : Int) else input.subtotalCents) * 100 :=
    Int.mul_le_mul_of_nonneg_left hApp100 hSub0
  omega

theorem zero_cap_forces_zero_discount (input : DiscountInput)
    (hZeroCap : input.hardCapPercent ≤ 0) :
    (evaluateDiscount input).appliedPercent = 0 := by
  unfold evaluateDiscount
  dsimp only
  have hCap0 : clampPercent input.hardCapPercent = 0 := by
    unfold clampPercent
    by_cases hNeg : input.hardCapPercent < 0
    · simp [hNeg]
    · have hEq : input.hardCapPercent = 0 := by omega
      simp [hEq]
  have hCoupon := clampPercent_bounds input.couponPercent
  rw [hCap0]
  split <;> omega

end __PROJECT_NAMESPACE__.DiscountPolicy
