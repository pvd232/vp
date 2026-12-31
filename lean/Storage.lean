import Lean.Data.Json

/-! RC-02. The provider adapter supplies the verified scope, privacy settings,
    binding inspection and complete access observations. Unknowns fail upstream. -/
open Lean
namespace CacheStorage

abbrev Grant := String × String × String

def required : List Grant := [
  ("worker", "committed", "get"),
  ("builder", "candidate", "create"),
  ("publisher", "candidate", "get"),
  ("publisher", "committed", "create"),
  ("publisher", "committed", "get")]

def authorize (scope privateBucket bindings : Bool) (seen : List Grant) : Bool :=
  scope && privateBucket && bindings &&
    required.all (seen.contains ·) && seen.all (required.contains ·)

/-- Neither a missing grant nor an additional permission is acceptable. -/
theorem exactAccess (s p b : Bool) (seen : List Grant) :
    authorize s p b seen = true ↔
      s ∧ p ∧ b ∧ ∀ g, g ∈ seen ↔ g ∈ required := by
  simp only [authorize, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem]
  constructor
  · rintro ⟨⟨⟨⟨hs, hp⟩, hb⟩, requiredSeen⟩, seenRequired⟩
    exact ⟨hs, hp, hb, fun g => ⟨seenRequired g, requiredSeen g⟩⟩
  · rintro ⟨hs, hp, hb, h⟩
    exact ⟨⟨⟨⟨hs, hp⟩, hb⟩, fun g => (h g).mpr⟩, fun g => (h g).mp⟩

theorem readOnly (s p b : Bool) (seen : List Grant) (area op : String)
    (accepted : authorize s p b seen = true)
    (worker : ("worker", area, op) ∈ seen) :
    area = "committed" ∧ op = "get" := by
  have h := ((exactAccess s p b seen).mp accepted).2.2.2
  simpa [required] using (h _).mp worker

example : authorize true true true required = true := by decide
end CacheStorage

open CacheStorage

private def evaluate (data : Json) : Except String Json := do
  let cases ← fromJson? (α := List (Bool × Bool × Bool × List Grant)) data
  return toJson (cases.map fun (s, p, b, seen) => authorize s p b seen)

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'CacheStorage.exactAccess' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms CacheStorage.exactAccess

/-- info: 'CacheStorage.readOnly' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms CacheStorage.readOnly
