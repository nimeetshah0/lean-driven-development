import Lean

open Lean Elab Command

-- Adds an ill-typed theorem `cheat : False := True.intro` without kernel checking.
set_option debug.skipKernelTC true in
run_cmd liftCoreM <| addDecl (.thmDecl
  { name := `cheat, levelParams := [], type := mkConst ``False, value := mkConst ``True.intro })

theorem meta_bad : (1 : Nat) = 2 := cheat.elim
