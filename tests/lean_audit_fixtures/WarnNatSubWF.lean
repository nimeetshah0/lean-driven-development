-- Multi-argument well-founded recursion: the body lives in `countDown._unary`.
def countDown (n acc : Nat) : Nat :=
  if h : n = 0 then acc else countDown (n - 1) (acc + 1)
termination_by n
decreasing_by omega

theorem countDown_zero (acc : Nat) : countDown 0 acc = acc := by
  unfold countDown
  simp
