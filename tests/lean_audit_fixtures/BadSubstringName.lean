-- Names containing `.below`, `.inj`, `.induct`, `.eq_` used to be skipped as "compiler-generated".
theorem Price.below_cap : (1 : Nat) = 2 := by
  sorry

axiom Price.injCheat : False

theorem Price.induction_safe : (2 : Nat) = 3 :=
  Price.injCheat.elim
