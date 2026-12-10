partial def spin (n : Nat) : Nat :=
  spin (n + 1)

def useSpin (n : Nat) : Nat := spin n
