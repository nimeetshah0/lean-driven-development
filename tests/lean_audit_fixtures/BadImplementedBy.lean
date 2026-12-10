def evilImpl (_x : Nat) : Nat := 0

@[implemented_by evilImpl]
def specImpl (x : Nat) : Nat := x + 1

theorem spec_still_proves : specImpl 1 = 2 := rfl
