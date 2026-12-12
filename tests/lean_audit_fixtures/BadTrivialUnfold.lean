def Safe : Prop := True

-- `Safe` unfolds to `True`.
theorem safe_holds : Safe := trivial

def idInt2 (x : Int) : Int := x

-- Sides are equal after unfolding `idInt2` once.
theorem id_unfold (x : Int) : idInt2 x = x := rfl

-- Conclusion restates the hypothesis.
theorem restate (x : Int) (h : idInt2 x > 0) : idInt2 x > 0 := h
