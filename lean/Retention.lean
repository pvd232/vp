import Lean.Data.Json

/-! RC-05. Evidence describes the final serialized recheck. The caller must
    identify every protected reference (including shared layers), record the
    last supersession in epoch seconds, and enforce conditional deletion.
    This model does not prove those observations or storage operations. -/
open Lean
namespace Retention

structure Evidence where
  complete : Bool
  owned : Bool
  sameGeneration : Bool
  referenced : Bool
  retiredAt : Option Nat
  now : Nat
  deriving FromJson

def collect (e : Evidence) : Bool :=
  e.complete && e.owned && e.sameGeneration && !e.referenced &&
    match e.retiredAt with
    | none => false
    | some t => decide (t + 30 * 24 * 60 * 60 ≤ e.now)

theorem eligible (e : Evidence) :
    collect e = true ↔ e.complete ∧ e.owned ∧ e.sameGeneration ∧
      e.referenced = false ∧ ∃ t, e.retiredAt = some t ∧ t + 2592000 ≤ e.now := by
  cases h : e.retiredAt <;> simp [collect, h, and_assoc]

/-- A newly observed pin or lease vetoes even a previously eligible candidate. -/
theorem veto (e : Evidence) :
    collect { e with referenced := true } = false := by
  simp [collect]

/-- Even an eligible observation cannot authorize a replacement generation. -/
theorem stale (e : Evidence) :
    collect { e with sameGeneration := false } = false := by
  simp [collect]

/-- The intent write compares the observed registry version with the live one.
    Versions are unique tokens. A successful pin or reader write changes the token. -/
def claim (e : Evidence) (observed live : Nat) : Bool :=
  collect e && observed == live

theorem interleavedProtection (e : Evidence) (observed live : Nat)
    (changed : observed ≠ live) : claim e observed live = false := by
  simp [claim, changed]

example : collect ⟨true, true, true, false, some 1, 2592000⟩ = false := by decide
example : collect ⟨true, true, true, false, some 1, 2592001⟩ = true := by decide
end Retention

private def evaluate (data : Json) : Except String Json := do
  let cases ← fromJson? (α := List Retention.Evidence) data
  return toJson (cases.map Retention.collect)

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'Retention.eligible' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms Retention.eligible
/-- info: 'Retention.veto' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Retention.veto
/-- info: 'Retention.stale' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Retention.stale
/-- info: 'Retention.interleavedProtection' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in
#print axioms Retention.interleavedProtection
