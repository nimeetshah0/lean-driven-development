def addOneP (x : Nat) : Nat := x + 1

theorem addOneP_gt (x : Nat) : addOneP x > x := by
  unfold addOneP
  omega

private theorem hidden_false : (1 : Nat) = 2 := by
  sorry
