def broken (x : Int) : Int := by
  sorry

def addTwoD (x : Int) : Int := x + 2

theorem addTwoD_gt (x : Int) : addTwoD x > x := by
  unfold addTwoD
  omega
