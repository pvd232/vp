import Lean.Data.Json

/-! RC-07. The planner selects the required layer names and validates each
    descriptor. Admission compares that set with a prepared manifest and the
    actual lease. Provider observations and worker integrity checks are external. -/
open Lean
namespace Admission

structure Evidence where
  isolated : Bool
  sameRegion : Bool
  bootMatches : Bool
  required : List String
  available : List String
  deriving FromJson

def mandatory : List String := ["tools", "source", "python"]

def admit (e : Evidence) : Bool :=
  mandatory.all (e.required.contains ·) &&
    e.isolated && e.sameRegion && e.bootMatches &&
    e.required.all (e.available.contains ·) && e.available.all (e.required.contains ·)

/-- Membership, not list order or multiplicity, determines exact coverage. -/
theorem complete (e : Evidence) :
    admit e = true ↔ (∀ name ∈ mandatory, name ∈ e.required) ∧
      e.isolated ∧ e.sameRegion ∧ e.bootMatches ∧
      ∀ name, name ∈ e.required ↔ name ∈ e.available := by
  simp only [admit, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem]
  constructor
  · rintro ⟨⟨⟨⟨⟨hm, hp⟩, hr⟩, hb⟩, forward⟩, backward⟩
    exact ⟨hm, hp, hr, hb, fun name => ⟨forward name, backward name⟩⟩
  · rintro ⟨hm, hp, hr, hb, both⟩
    exact ⟨⟨⟨⟨⟨hm, hp⟩, hr⟩, hb⟩, fun name => (both name).mp⟩, fun name => (both name).mpr⟩

/-- Previously admitted evidence cannot authorize a different region. -/
theorem staleRegion (e : Evidence) (prepared actual : String) (moved : prepared ≠ actual) :
    admit { e with sameRegion := prepared == actual } = false := by
  simp [admit, moved]

/-- Even a self-consistent source-only manifest cannot authorize a launch. -/
theorem sourceOnly (e : Evidence) :
    admit { e with available := ["source"] } = false := by
  rw [← Bool.not_eq_true]
  intro h
  have ok := (complete _).mp h
  have python := (ok.2.2.2.2 "python").mp (ok.1 "python" (by decide))
  simp at python

example : admit ⟨true, true, true, mandatory, mandatory⟩ = true := by decide
example : admit ⟨true, true, true, ["source"], ["source"]⟩ = false := by decide
example : admit ⟨true, true, true, ["source", "python"], ["source"]⟩ = false := by decide
end Admission

private def evaluate (data : Json) : Except String Json := do
  let cases ← fromJson? (α := List Admission.Evidence) data
  return toJson (cases.map Admission.admit)

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'Admission.complete' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms Admission.complete
/-- info: 'Admission.staleRegion' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms Admission.staleRegion

/-- info: 'Admission.sourceOnly' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms Admission.sourceOnly
