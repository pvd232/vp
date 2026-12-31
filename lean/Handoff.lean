import Lean.Data.Json

/-! RC-06. Decoded evidence for a submitted lease. We assume the worker
    supplies IDs only after verified recovery and durable staging, the release
    observer checks resource absence, and the publisher reads back all copies.
    These decisions do not establish those provider observations. -/
open Lean
namespace Handoff

structure Evidence where
  submitted : Bool
  nonempty : Bool
  recovery : Bool
  sealed : Bool
  released : Bool
  exitedCleanly : Bool
  receipt : Bool
  sameOperation : Bool
  sameRepository : Bool
  deriving FromJson

def admitted (e : Evidence) : Bool :=
  e.submitted && e.nonempty && e.recovery && e.sealed

def published (e : Evidence) : Bool :=
  admitted e && e.released && e.exitedCleanly && e.receipt &&
    e.sameOperation && e.sameRepository

theorem releaseGate (e : Evidence) :
    admitted e = true ↔ e.submitted ∧ e.nonempty ∧ e.recovery ∧ e.sealed := by
  simp [admitted, and_assoc]

theorem publicationGate (e : Evidence) :
    published e = true ↔ admitted e ∧ e.released ∧ e.exitedCleanly ∧
      e.receipt ∧ e.sameOperation ∧ e.sameRepository := by
  simp [published, and_assoc]

theorem interrupted (e : Evidence) :
    published { e with exitedCleanly := false } = false := by
  simp [published]

example : published ⟨true, true, true, true, true, true, true, true, true⟩ = true := by decide
end Handoff

private def evaluate (data : Json) : Except String Json := do
  let cases ← fromJson? (α := List Handoff.Evidence) data
  return toJson (cases.map fun e => [Handoff.admitted e, Handoff.published e])

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'Handoff.releaseGate' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Handoff.releaseGate
/-- info: 'Handoff.publicationGate' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Handoff.publicationGate
/-- info: 'Handoff.interrupted' depends on axioms: [propext] -/
#guard_msgs in
#print axioms Handoff.interrupted
