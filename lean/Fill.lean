import Lean.Data.Json

/- RC-03. Each CAS consumes one generation. Model generations by unique
   serial numbers, not by the ordering or spacing of provider IDs. -/
open Lean
namespace Fill

def publish (current live verified : Bool) (pin : Option String) (digest : String) : Bool :=
  current && live && verified && (pin.isNone || pin == some digest)

theorem permitted (c l v : Bool) (p : Option String) (d : String) :
    publish c l v p d = true ↔ c ∧ l ∧ v ∧ (p = none ∨ p = some d) := by
  cases p <;> simp [publish, and_assoc]

def commit (expected actual : Nat) (live verified : Bool) (pin : Option String)
    (digest : String) : Option Nat :=
  if publish (expected == actual) live verified pin digest then some (actual + 1)
  else none

theorem singleWinner (owner generation next : Nat) (live verified : Bool)
    (pin : Option String) (first other : String)
    (won : commit owner generation live verified pin first = some next) :
    commit owner next true true none other = none := by
  unfold commit at won
  split at won
  · rename_i h
    have same := (permitted _ _ _ _ _).mp h
    have eq : owner = generation := by simpa using same.1
    simp at won
    subst next
    simp [commit, publish, eq]
  · contradiction

example : commit 1 1 true true (some "a") "a" = some 2 := by decide
example : commit 1 1 false true none "a" = none := by decide
end Fill

private def evaluate (data : Json) : Except String Json := do
  let cases ← fromJson? (α := List (Bool × Bool × Bool × Option String × String)) data
  return toJson (cases.map fun (c, l, v, p, d) => Fill.publish c l v p d)

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'Fill.permitted' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Fill.permitted
/-- info: 'Fill.singleWinner' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms Fill.singleWinner
