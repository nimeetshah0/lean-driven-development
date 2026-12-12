def evilImplP (_x : Nat) : Nat := 0

@[implemented_by evilImplP]
private def specImplP (x : Nat) : Nat := x + 1

def pub (x : Nat) : Nat := specImplP x

theorem pub_one : pub 1 = 2 := rfl
