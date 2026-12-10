inductive Mode where
  | fast
  | safe
  deriving Repr, DecidableEq

def addOne (x : Nat) : Nat := x + 1

theorem addOne_gt (x : Nat) : addOne x > x := by
  unfold addOne
  omega
