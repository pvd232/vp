/- GP-01 declaration bindings. These are model targets for review.
   Inputs represent independently collected traces. Exclude self-attestation
   by the implementation. Production correspondence is still open. -/
namespace Gateway

inductive Result where
  | reply (correlation : Nat) (payload : String)
  | unavailable | rejected
  deriving DecidableEq

structure Request where
  key : Nat
  valid : Bool
  connected : Bool

/-- Route to the trusted gateway function only after framing and availability checks. -/
def route (serve : Nat → String) (r : Request) : Result :=
  if !r.valid then .rejected
  else if !r.connected then .unavailable
  else .reply r.key (serve r.key)

/-- A caller's workstation state cannot select a fallback. -/
def independence : Prop :=
  ∀ (serve : Nat → String) (r : Request),
    (route serve r = .unavailable ↔ r.valid = true ∧ r.connected = false) ∧
    (route serve r = .rejected ↔ r.valid = false) ∧
    (route serve r = .reply r.key (serve r.key) ↔ r.valid = true ∧ r.connected = true)

structure Operation where
  project : String
  identity : String
  action : String
  deriving DecidableEq

/-- Check a trace, including retries, against the trusted capability list. -/
def authority : Prop :=
  ∀ (allowed trace : List Operation),
    trace.all (fun op => allowed.contains op) = true ↔ ∀ op ∈ trace, op ∈ allowed

inductive Layer where
  | price | inventory | subnet | advice
  deriving DecidableEq

def lifetime : Layer → Nat
  | .price => 86400
  | .inventory => 3600
  | .subnet => 604800
  | .advice => 0

/-- Compare observation times in seconds. Advice is never eligible for replay. -/
def freshness : Prop :=
  ∀ (layer : Layer) (now observed : Nat) (expected actual : String),
    (expected = actual ∧ observed ≤ now ∧ now < observed + lifetime layer) ↔
    (layer ≠ .advice ∧ expected = actual ∧ observed ≤ now ∧
      now - observed < lifetime layer)

/-- Exact multiplicity after independent eligibility and row validation. -/
def zoneCoverage : Prop :=
  ∀ (expected observed : List String) (valid : String → Prop),
    expected.Nodup → expected ≠ [] →
    ((observed.Perm expected ∧ ∀ z ∈ observed, valid z) ↔
    (observed.Nodup ∧ (∀ z, z ∈ observed ↔ z ∈ expected) ∧
      ∀ z ∈ expected, valid z))

/-- Ordered zone and cost pairs compare at the same input and origin. -/
def rankParity : Prop :=
  ∀ (shared gateway : String → String → List (String × Nat)),
    (∀ input origin, gateway input origin = shared input origin) ↔
    ∀ input origin, (gateway input origin).map Prod.fst = (shared input origin).map Prod.fst ∧
      (gateway input origin).map Prod.snd = (shared input origin).map Prod.snd

structure Trial where
  key : String
  elapsedNs : Nat
  complete : Bool
  fresh : Bool

/-- Each key identifies one scheduled attempt. Reject a missing or slow trial. -/
def measurements : Prop :=
  ∀ (scheduled : List String) (observed : List Trial),
    scheduled.Nodup → scheduled ≠ [] →
    (((observed.map Trial.key).Perm scheduled ∧
      observed.all (fun t => t.complete && t.fresh && t.elapsedNs < 5000000000) = true) ↔
    ((observed.map Trial.key).Nodup ∧
      (∀ k, k ∈ observed.map Trial.key ↔ k ∈ scheduled) ∧
      ∀ t ∈ observed, t.complete = true ∧ t.fresh = true ∧ t.elapsedNs < 5000000000))

private theorem exactKeys (xs ys : List String) (h : ys.Nodup) :
    xs.Perm ys ↔ xs.Nodup ∧ ∀ k, k ∈ xs ↔ k ∈ ys := by
  constructor
  · intro p
    exact ⟨p.nodup_iff.mpr h, fun _ => p.mem_iff⟩
  · rintro ⟨hx, same⟩
    apply List.perm_iff_count.mpr
    intro k
    have a := List.nodup_iff_count.mp hx k
    have b := List.nodup_iff_count.mp h k
    have eq : 0 < xs.count k ↔ 0 < ys.count k := by
      simpa only [List.count_pos_iff] using same k
    omega

theorem independent : independence := by
  intro serve r
  cases r with
  | mk key valid connected =>
    cases valid <;> cases connected <;> simp [route]

theorem readOnly : authority := by
  intro allowed trace
  simp

theorem fresh : freshness := by
  intro layer now observed expected actual
  cases layer <;> simp [lifetime] <;> omega

theorem coverage : zoneCoverage := by
  intro expected observed valid unique _nonempty
  rw [exactKeys observed expected unique]
  constructor
  · rintro ⟨⟨nd, eq⟩, ok⟩
    exact ⟨nd, eq, fun z h => ok z ((eq z).mpr h)⟩
  · rintro ⟨nd, eq, ok⟩
    exact ⟨⟨nd, eq⟩, fun z h => ok z ((eq z).mp h)⟩

private theorem rejoin (xs : List (String × Nat)) :
    (xs.map Prod.fst).zip (xs.map Prod.snd) = xs := by
  induction xs <;> simp_all

theorem ranking : rankParity := by
  intro shared gateway
  constructor
  · intro h i o
    simp [h]
  · intro h i o
    obtain ⟨zones, costs⟩ := h i o
    exact (rejoin _).symm.trans (by rw [zones, costs, rejoin])

theorem acceptance : measurements := by
  intro scheduled observed unique _nonempty
  rw [exactKeys _ _ unique]
  simp [and_assoc]

def lookup : String → Option (List String × String × Prop)
  | "GP-R01" => some (["GP-VR-01"], "Gateway.independent", independence)
  | "GP-R02" => some (["GP-VR-02"], "Gateway.readOnly", authority)
  | "GP-R03" => some (["GP-VR-03"], "Gateway.fresh", freshness)
  | "GP-R04" => some (["GP-VR-04"], "Gateway.coverage", zoneCoverage)
  | "GP-R05" => some (["GP-VR-05"], "Gateway.ranking", rankParity)
  | "GP-R06" => some (["GP-VR-06"], "Gateway.acceptance", measurements)
  | _ => none

example : lookup "GP-01-A" = none := rfl
example : lookup "GP-R07" = none := rfl
example : lookup "gp-r01" = none := rfl

end Gateway
