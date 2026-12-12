def idInt (x : Int) : Int := x

theorem triv (_x : Int) : True := trivial

theorem reflId (x : Int) : idInt x = idInt x := rfl
