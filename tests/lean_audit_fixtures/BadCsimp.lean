def f1 (x : Nat) : Nat := x + 1

def f2 (_x : Nat) : Nat := 0

@[csimp] private theorem swap_f : @f1 = @f2 := by
  sorry

theorem f1_one : f1 1 = 2 := rfl
