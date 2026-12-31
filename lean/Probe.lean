import Lean.Data.Json
import Release

/-! One release observation per process. Each positional JSON document carries
the same nonce as the first line, so missing or mixed frames fail closed. -/
namespace Probe
open Lean Release

/-- Require compact arrays. Reject unpaired surrogate escapes before the JSON
parser can silently replace them with the Unicode replacement character. -/
private def tokens (quoted : Bool) : List Char → Bool
  | [] => !quoted
  | '"' :: rest => tokens (!quoted) rest
  | '\\' :: 'u' :: a :: b :: _ :: _ :: rest =>
    if a.toLower == 'd' && "89ab".contains b.toLower then
      match rest with
      | '\\' :: 'u' :: c :: d :: _ :: _ :: tail =>
        quoted && c.toLower == 'd' && "cdef".contains d.toLower && tokens quoted tail
      | _ => false
    else
      quoted && !(a.toLower == 'd' && "cdef".contains b.toLower) && tokens quoted rest
  | '\\' :: _ :: rest => quoted && tokens quoted rest
  | c :: rest => (quoted || "[],nulltruefalse".contains c) && tokens quoted rest

private def items (j : Json) : Except String (List Json) := do
  return (← j.getArr?).toList

/-- Every observed DELETE path and metadata element must be a string. -/
def strings (j : Json) : Except String (List String) := do
  (← items j).mapM Json.getStr?

private def nullable {α : Type} (read : Json → Except String α) (j : Json) :
    Except String (Option α) := do
  if j.isNull then return none
  return some (← read j)

private def optString := nullable Json.getStr?

/-- A nonce and exactly one payload. -/
def envelope (line : String) : Except String (String × Json) := do
  unless tokens false line.toList do throw "invalid token"
  let [nonce, payload] ← items (← Json.parse line) | throw "envelope"
  return (← nonce.getStr?, payload)

/-- Read the caller's independently resolved project, owner and instance. -/
def request (j : Json) : Except String Request := do
  let [project, owner, name] ← items j | throw "request"
  return ⟨← project.getStr?, ← owner.getStr?, ← name.getStr?⟩

private def lease (j : Json) : Except String Lease := do
  let [project, owner, name, zone, token, vmId, diskId, repo] ← items j
    | throw "lease"
  return ⟨← project.getStr?, ← owner.getStr?, ← name.getStr?, ← zone.getStr?,
    ← token.getStr?, ← optString vmId, ← optString diskId, ← optString repo⟩

private def attachment (j : Json) : Except String Attachment := do
  let [boot, autoDelete, link, device] ← items j | throw "attachment"
  return ⟨← boot.getBool?, ← autoDelete.getBool?, ← link.getStr?, ← optString device⟩

private def vm (j : Json) : Except String Vm := do
  let [name, vmId, owner, token, workload, owners, repos, disks] ← items j | throw "vm"
  return ⟨← name.getStr?, ← optString vmId, ← optString owner, ← optString token,
    ← optString workload, ← strings owners, ← strings repos, ← (← items disks).mapM attachment⟩

private def disk (j : Json) : Except String Disk := do
  let [name, diskId, link] ← items j | throw "disk"
  return ⟨← name.getStr?, ← optString diskId, ← link.getStr?⟩

/-- Preserve wrong or missing identifiers for the authorization check. -/
def source (j : Json) : Except String Source := do
  let [record, machine, boot] ← items j | throw "source"
  return ⟨← lease record, ← vm machine, ← nullable disk boot⟩

/-- Consume exactly one four-line frame, including the final newline. -/
def accept (msg : String) : Except String String := do
  let [nonce, src, req, obs, ""] := msg.splitOn "\n" | throw "framing"
  let (a, x) ← envelope src
  let (b, y) ← envelope req
  let (c, z) ← envelope obs
  let s ← source x
  let r ← request y
  let paths ← strings z
  if hex32 nonce = true ∧ a = nonce ∧ b = nonce ∧ c = nonce ∧
      validRequest r = true ∧ check s r paths = true then
    return nonce
  else throw "rejected"

private theorem bind_ok {α β : Type} {x : Except String α} {f : α → Except String β} {b : β} :
    (x >>= f) = .ok b ↔ ∃ a, x = .ok a ∧ f a = .ok b := by
  cases x <;> simp [bind, Except.bind]

/-- Every positive reply binds all three original envelopes to the returned
nonce. Their actual decoded DELETE sequence satisfies the release relation. -/
theorem bound {msg nonce : String} (h : accept msg = .ok nonce) :
    ∃ src req obs x y z s r paths,
      msg.splitOn "\n" = [nonce, src, req, obs, ""] ∧ hex32 nonce = true ∧
      envelope src = .ok (nonce, x) ∧ envelope req = .ok (nonce, y) ∧
      envelope obs = .ok (nonce, z) ∧ source x = .ok s ∧ request y = .ok r ∧
      strings z = .ok paths ∧ validRequest r = true ∧ Agrees s r paths := by
  unfold accept at h
  split at h
  · rename_i n src req obs frame
    obtain ⟨⟨a, x⟩, hx, h⟩ := bind_ok.mp h
    obtain ⟨⟨b, y⟩, hy, h⟩ := bind_ok.mp h
    obtain ⟨⟨c, z⟩, hz, h⟩ := bind_ok.mp h
    obtain ⟨s, hs, h⟩ := bind_ok.mp h
    obtain ⟨r, hr, h⟩ := bind_ok.mp h
    obtain ⟨paths, hp, verdict⟩ := bind_ok.mp h
    split at verdict
    · rename_i accepted
      obtain ⟨valid, ha, hb, hc, allowed, ok⟩ := accepted
      subst a b c
      have hn : n = nonce := Except.ok.inj verdict
      subst nonce
      exact ⟨src, req, obs, x, y, z, s, r, paths, frame, valid,
        hx, hy, hz, hs, hr, hp, allowed, (correct s r paths).mp ok⟩
    · contradiction
  · contradiction

end Probe

/-- UTF-8 input, one exact success reply and no alternate execution modes. -/
def main (args : List String) : IO UInt32 := do
  unless args.isEmpty do return 1
  let some msg := String.fromUTF8? (← (← IO.getStdin).readBinToEnd) | return 1
  match Probe.accept msg with
  | .error _ => return 1
  | .ok nonce =>
    IO.println s!"ACCEPT {nonce}"
    return 0

#print axioms Probe.bound
