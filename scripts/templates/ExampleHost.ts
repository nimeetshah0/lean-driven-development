export type CustomerTier = "standard" | "vip";

export interface DiscountInput {
  subtotalCents: number;
  tier: CustomerTier;
  couponPercent: number;
  hardCapPercent: number;
}

export interface DiscountDecision {
  appliedPercent: number;
  finalCents: number;
  capped: boolean;
}

function clampPercent(p: number): number {
  return p < 0 ? 0 : p > 100 ? 100 : p;
}

export function evaluateDiscount(input: DiscountInput): DiscountDecision {
  const safeSubtotal = input.subtotalCents < 0 ? 0 : Math.trunc(input.subtotalCents);
  const tierBonus = input.tier === "vip" ? 10 : 0;
  const rawPercent = clampPercent(Math.trunc(input.couponPercent)) + tierBonus;
  const safeCap = clampPercent(Math.trunc(input.hardCapPercent));
  const applied = rawPercent > safeCap ? safeCap : rawPercent;
  const discount = Math.trunc((safeSubtotal * applied) / 100);
  return {
    appliedPercent: applied,
    finalCents: safeSubtotal - discount,
    capped: rawPercent > safeCap,
  };
}
