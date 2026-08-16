// Voice ID gating (spec.md section 3's own recommendation): pure, zero-
// dependency policy logic, split out from index.ts specifically so it's
// unit-testable without needing the "cloudflare:workers" runtime or a real
// forged Alexa request signature -- the same "pure policy, no I/O" pattern
// pc-agent/voice_pc_agent/policy.py already uses on the Python side.
export function isOwnerAuthorized(personId: string | undefined, ownerPersonId: string | undefined): boolean {
  if (!ownerPersonId) return true; // gating off -- unset OWNER_PERSON_ID preserves old behavior
  return personId === ownerPersonId;
}
