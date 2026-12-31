import Lean.Data.Json
import Worker

/-! Evaluate the worker policies on simulated inputs from tools/check_worker.py. -/
open Lean Worker

private def changeName : Change → String
  | .createReader => "create"
  | .bindWorker => "bind"

private def role : String → Except String Role
  | "missing" => pure .missing
  | "reader" => pure .reader
  | "conflict" => pure .conflict
  | _ => throw "unknown role"

private def page : String × List String → Except String Page
  | ("more", rows) => pure (.more rows)
  | ("last", rows) => pure (.last rows)
  | ("failed", []) => pure .failed
  | _ => throw "unknown page"

private def evaluate (input : Json) : Except String Json := do
  let setups ← input.getObjValAs? (List (String × Bool)) "setup"
  let queries ← input.getObjValAs? (List (List (String × List String))) "inventory"
  let tunnels ← input.getObjValAs? (List (Option Holder × List Holder)) "reservations"
  let plans ← setups.mapM fun (r, bound) => do
    return (plan (← role r) bound).map (·.map changeName)
  let reports ← queries.mapM fun pages => do
    return inventory (← pages.mapM page)
  return Json.mkObj [
    ("setup", toJson plans), ("inventory", toJson reports),
    ("reservations", toJson (tunnels.map (fun (vm, seen) => accepts vm seen)))]

def main : IO Unit := do
  let input ← (← IO.getStdin).readToEnd
  match Json.parse input >>= evaluate with
  | .ok output => IO.println output.compress
  | .error message => throw (IO.userError message)
