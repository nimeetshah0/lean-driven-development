def subClamp (a b : Nat) : Nat := a - b

theorem subClamp_self (a : Nat) : subClamp a a = 0 := by
  unfold subClamp
  omega
