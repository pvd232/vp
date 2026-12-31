import Release

/-! Worker permissions, inventory completeness and launch decisions. -/
namespace Worker

inductive Role where
  | missing
  | reader
  | conflict

inductive Change where
  | createReader
  | bindWorker

/-- Each reader is checked independently. The adapter classifies an active role as
    a reader only when its permissions match the inventory or planning set exactly. -/
def plan (role : Role) (bound : Bool) : Option (List Change) :=
  match role with
  | .conflict => none
  | .missing => some (.createReader :: if bound then [] else [.bindWorker])
  | .reader => some (if bound then [] else [.bindWorker])

def applyChange (state : Role × Bool) : Change → Role × Bool
  | .createReader => (.reader, state.2)
  | .bindWorker => (state.1, true)

/-- Applying every planned IAM change establishes the reader role and binding. -/
theorem prepared (role : Role) (bound : Bool) (changes : List Change)
    (planned : plan role bound = some changes) :
    changes.foldl applyChange (role, bound) = (.reader, true) := by
  cases role <;> cases bound <;> simp [plan] at planned <;> subst changes <;> rfl

theorem ready (role : Role) (bound : Bool) :
    plan role bound = some [] ↔ role = .reader ∧ bound = true := by
  cases role <;> cases bound <;> simp [plan]

/-- Each successful page contains the observed VM names in provider order. -/
inductive Page where
  | more (rows : List String)
  | last (rows : List String)
  | failed

def inventory : List Page → Option (List String)
  | [.last rows] => some rows
  | .more rows :: rest => (inventory rest).map (rows ++ ·)
  | _ => none

theorem pages (earlier : List (List String)) (rest : List Page) :
    inventory (earlier.map Page.more ++ rest) =
      (inventory rest).map (earlier.flatten ++ ·) := by
  induction earlier with
  | nil => simp
  | cons rows tail ih =>
    simp [inventory, ih, Function.comp_def]

/-- A denied or partial page invalidates every earlier observation. -/
theorem failed (earlier : List (List String)) (rest : List Page) :
    inventory (earlier.map Page.more ++ .failed :: rest) = none := by
  rw [pages]
  rfl

theorem complete (earlier : List (List String)) (rows : List String) :
    inventory (earlier.map Page.more ++ [.last rows]) = some (earlier.flatten ++ rows) := by
  rw [pages]
  rfl

theorem truncated (earlier : List (List String)) :
    inventory (earlier.map Page.more) = none := by
  simpa [inventory] using pages earlier []

/-- VM name and Compute Engine instance ID for the selected secret. -/
abbrev Holder := String × Option String

def accepts (lease : Option Holder) (seen : List Holder) : Bool :=
  match lease with
  | none => seen.isEmpty
  | some vm => !seen.isEmpty && seen.all fun h =>
      h.1 == vm.1 && decide (Release.SameId vm.2 h.2)

theorem admission (seen : List Holder) : accepts none seen = true ↔ seen = [] := by
  simp [accepts]

theorem activation (vm : Holder) (seen : List Holder) :
    accepts (some vm) seen = true ↔
      seen ≠ [] ∧ ∀ h ∈ seen, h.1 = vm.1 ∧ Release.SameId vm.2 h.2 := by
  simp [accepts, List.all_eq_true]

/-- A competing instance blocks activation anywhere in the paginated inventory. -/
theorem conflict (vm h : Holder) (before after : List Holder) (other : h.2 ≠ vm.2) :
    accepts (some vm) (before ++ h :: after) = false := by
  apply Bool.eq_false_iff.mpr
  intro ok
  exact other ((activation vm _ |>.mp ok).2 h (by simp)).2.1.symm

end Worker
