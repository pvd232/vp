import Lean.Data.Json

/-! RC-01. Resolve the evidence for one layer. The adapter owns Git, image and
    permission observations. Identity here means equal canonical inputs. -/
open Lean
namespace RuntimePolicy

inductive Evidence where
  | exact | remote | missing | stale | unknown
  deriving FromJson

inductive Action where
  | reuse | copy | build | stale | unknown | unsupported | incomplete
  deriving ToJson

def resolve (supported complete access : Bool) (e : Evidence) : Action :=
  if !supported then .unsupported
  else if !complete then .incomplete
  else if !access then .unknown
  else match e with
    | .exact => .reuse
    | .remote => .copy
    | .missing => .build
    | .stale => .stale
    | .unknown => .unknown

theorem resolution (s c a : Bool) (e : Evidence) :
    let decision := resolve s c a e
    (decision = .unsupported ↔ ¬s) ∧
    (decision = .incomplete ↔ s ∧ ¬c) ∧
    (decision = .unknown ↔ s ∧ c ∧ (¬a ∨ e = .unknown)) ∧
    (decision = .stale ↔ s ∧ c ∧ a ∧ e = .stale) ∧
    (decision = .reuse ↔ s ∧ c ∧ a ∧ e = .exact) ∧
    (decision = .copy ↔ s ∧ c ∧ a ∧ e = .remote) ∧
    (decision = .build ↔ s ∧ c ∧ a ∧ e = .missing) := by
  cases s <;> cases c <;> cases a <;> cases e <;> simp [resolve]

/-- A layer sees only its own payload and the shared version and trust scope.
    No injectivity assumption about the hash function is needed. -/
structure Key where
  schema : Nat
  scope : String
  layer : String
  inputs : String
  deriving ToJson

def key (scope layer : String) (payload : String → String) : Key :=
  ⟨1, scope, layer, payload layer⟩

theorem isolation (s t i j : String) (before after : String → String) :
    key s i before = key t j after ↔
    s = t ∧ i = j ∧ before i = after j := by
  simp [key]

end RuntimePolicy

open Lean RuntimePolicy

private def evaluate (data : Json) : Except String Json := do
  let cases ← data.getObjValAs? (List (Bool × Bool × Bool × Evidence)) "cases"
  let layers ← data.getObjValAs? (List (String × String × String)) "layers"
  return Json.mkObj [
    ("actions", toJson (cases.map fun (s, c, a, e) => resolve s c a e)),
    ("keys", toJson (layers.map fun (s, n, p) => key s n (fun _ => p)))]

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)

/-- info: 'RuntimePolicy.resolution' depends on axioms: [propext] -/
#guard_msgs in
#print axioms RuntimePolicy.resolution

/-- info: 'RuntimePolicy.isolation' depends on axioms: [propext] -/
#guard_msgs in
#print axioms RuntimePolicy.isolation
