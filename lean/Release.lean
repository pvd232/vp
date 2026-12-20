import Std

/-! A release authorizes one specific Compute Engine request. All names and
    identities are observed before the request. Postconditions on the remote
    service and the authenticity of these observations are separate obligations. -/

namespace Release

structure Request where
  project : String
  owner : String
  name : String

structure Lease where
  project : String
  owner : String
  name : String
  zone : String
  lease : String
  vmId : Option String
  diskId : Option String
  repository : Option String
  buildSource : Option String
  targetId : Option String

structure Attachment where
  boot : Bool
  autoDelete : Bool
  source : String
  device : Option String

structure Vm where
  name : String
  id : Option String
  owner : Option String
  lease : Option String
  workload : Option String
  owners : List String
  repositories : List String
  attachments : List Attachment

structure Disk where
  name : String
  id : Option String
  link : String

structure Target where
  name : String
  id : Option String

structure Source where
  record : Lease
  vm : Vm
  disk : Option Disk
  target : Option Target

def hex32 (v : String) : Bool :=
  v.length == 32 && v.toList.all (fun c => c.isDigit || ('a' ≤ c && c ≤ 'f'))

def digits (v : String) : Bool := !v.isEmpty && v.toList.all Char.isDigit

def nonblank (v : String) : Bool :=
  v.toList.any fun c => !(9 ≤ c.toNat && c.toNat ≤ 13 || c.toNat == 32)

def workload (name : String) : Option String :=
  match name.splitOn "-" with
  | ["vp", kind, stamp, serial] =>
    if (kind == "cpu" || kind == "gpu") && digits stamp && digits serial
    then some ("vp-" ++ kind) else none
  | _ => none

def validRequest (r : Request) : Bool :=
  nonblank r.project && hex32 r.owner && (workload r.name).isSome

/-- A missing identifier cannot witness resource identity, including when both are missing. -/
def SameId (saved seen : Option String) : Prop :=
  saved = seen ∧ digits (saved.getD "") = true

instance (saved seen : Option String) : Decidable (SameId saved seen) := by
  unfold SameId
  infer_instance

/-- The requested account and the independent discovery and login identities agree. -/
def Owned (s : Source) (r : Request) : Prop :=
  s.record.project = r.project ∧ s.record.owner = r.owner ∧
  s.vm.owner = some r.owner ∧ s.vm.owners = [r.owner] ∧
  s.vm.repositories = s.record.repository.toList

instance (s : Source) (r : Request) : Decidable (Owned s r) := by
  unfold Owned
  infer_instance

/-- A builder has exactly one additional disk, identified independently by name and ID. -/
def Extra (s : Source) (d : Disk) (rest : List Attachment) : Prop :=
  if s.record.buildSource.getD "" = "" then rest = []
  else match rest, s.target with
    | [a], some t =>
      a.boot = false ∧ a.autoDelete = true ∧ a.device = some "image-target" ∧
      a.source = d.link ++ "-target" ∧ t.name = s.record.name ++ "-target" ∧
      SameId s.record.targetId t.id
    | _, _ => False

instance (s : Source) (d : Disk) (rest : List Attachment) : Decidable (Extra s d rest) := by
  unfold Extra
  split
  · infer_instance
  · split <;> infer_instance

def Attached (s : Source) : Prop :=
  match s.disk, s.vm.attachments with
  | some d, a :: rest =>
    d.name = s.record.name ∧ SameId s.record.diskId d.id ∧ nonblank d.link = true ∧
    a.boot = true ∧ a.autoDelete = true ∧ a.source = d.link ∧ Extra s d rest
  | _, _ => False

instance (s : Source) : Decidable (Attached s) := by
  unfold Attached
  split <;> infer_instance

/-- The release policy is independent of the Python decision and its trace. -/
def Authorized (s : Source) (r : Request) : Prop :=
  Owned s r ∧ Attached s ∧ SameId s.record.vmId s.vm.id ∧
  validRequest r = true ∧ s.record.name = r.name ∧ s.vm.name = r.name ∧
  s.vm.workload = workload r.name ∧ hex32 s.record.lease = true ∧
  s.vm.lease = some s.record.lease

instance (s : Source) (r : Request) : Decidable (Authorized s r) := by
  unfold Authorized
  infer_instance

def endpoint (s : Source) (r : Request) : String :=
  "/zones/" ++ s.record.zone ++ "/instances/" ++ r.name

/-- Both refusing a valid release and sending an extra request violate the contract. -/
def Agrees (s : Source) (r : Request) (obs : List String) : Prop :=
  (Authorized s r ∧ obs = [endpoint s r]) ∨ (¬ Authorized s r ∧ obs = [])

def check (s : Source) (r : Request) (obs : List String) : Bool :=
  if Authorized s r then obs == [endpoint s r] else obs.isEmpty

theorem correct (s : Source) (r : Request) (obs : List String) :
    check s r obs = true ↔ Agrees s r obs := by
  by_cases h : Authorized s r <;> simp [check, Agrees, h]

/-- No accepted trace can contain a second deletion, even of the same VM. -/
theorem exact_delete {s : Source} {r : Request} {obs : List String}
    (ok : Agrees s r obs) (sent : obs ≠ []) :
    Authorized s r ∧ obs = [endpoint s r] :=
  ok.resolve_right fun h => sent h.2

theorem reject_mismatch {s : Source} {r : Request} {obs : List String}
    (ok : Agrees s r obs)
    (bad : s.record.project ≠ r.project ∨ s.record.owner ≠ r.owner ∨
      s.vm.owners ≠ [r.owner] ∨ s.vm.owner ≠ some r.owner ∨
      s.record.vmId ≠ s.vm.id ∨ ¬ Attached s ∨ s.vm.lease ≠ some s.record.lease) :
    obs = [] := by
  apply Classical.byContradiction
  intro sent
  obtain ⟨⟨⟨hp, ho, hl, hm, _⟩, hd, hi, _, _, _, _, _, hv⟩, _⟩ := exact_delete ok sent
  simp [hp, ho, hm, hl, hi.1, hd, hv] at bad

/-- The same snapshot and request cannot justify two different traces. -/
theorem unique {s : Source} {r : Request} {xs ys : List String}
    (x : Agrees s r xs) (y : Agrees s r ys) : xs = ys := by
  rcases x with ⟨hx, rfl⟩ | ⟨hx, rfl⟩ <;>
    rcases y with ⟨hy, rfl⟩ | ⟨hy, rfl⟩ <;> first | rfl | contradiction

/-- Any accepted deletion identifies the boot disk and its live attachment. -/
theorem boot_identity {s : Source} {r : Request} {obs : List String}
    (ok : Agrees s r obs) (sent : obs ≠ []) :
    ∃ d a rest, s.disk = some d ∧ s.vm.attachments = a :: rest ∧
      d.name = r.name ∧ d.id = s.record.diskId ∧ a.source = d.link ∧
      a.boot = true ∧ a.autoDelete = true ∧ Extra s d rest := by
  have h := (exact_delete ok sent).1
  have hd := h.2.1
  unfold Attached at hd
  split at hd
  · rename_i d a rest he ha
    obtain ⟨hn, hi, _, hb, ho, hs, hx⟩ := hd
    exact ⟨d, a, rest, he, ha, hn.trans h.2.2.2.2.1, hi.1.symm, hs, hb, ho, hx⟩
  · contradiction

end Release
