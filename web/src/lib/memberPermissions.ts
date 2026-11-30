/* Who may change or remove a membership, and to which roles.
 *
 * A mirror of `tenants.views.owner_gated` / `CanChangeRole`, and only ever a
 * rendering hint: the backend checks again on every request, and a stale page
 * that offers a control it should not gets a 403 or 400 rather than a quiet
 * success. It exists so a disabled row says why, rather than reading as the
 * product being broken.
 *
 * Self-targeting is deliberately excluded here rather than merely disabled --
 * the backend refuses it unconditionally (a deliberate second-owner action,
 * never a side effect of editing your own row), so there is no role at which
 * offering the control would ever succeed. */

import type { Role } from '@/api/types'

const OWNER_GATED_ROLES: readonly Role[] = ['owner', 'admin']

/** Whether touching a membership at this role requires being an owner. */
export function ownerGated(role: Role): boolean {
  return OWNER_GATED_ROLES.includes(role)
}

/** Whether `viewerRole` may change or remove a membership currently at
 *  `targetRole`. Mirrors `CanChangeRole`'s check against the *current* role. */
export function canTouchMember(
  viewerRole: Role | null,
  targetRole: Role,
  isSelf: boolean,
): boolean {
  if (isSelf) return false
  if (viewerRole !== 'owner' && viewerRole !== 'admin') return false
  if (ownerGated(targetRole)) return viewerRole === 'owner'
  return true
}

/** Whether `viewerRole` may set a membership's role to `candidateRole`.
 *  Mirrors `CanChangeRole`'s check against the *requested* role. Call
 *  alongside `canTouchMember` -- promoting into a gated role and touching a
 *  row already at one are two different questions the backend asks. */
export function canSetRole(viewerRole: Role | null, candidateRole: Role): boolean {
  if (viewerRole !== 'owner' && viewerRole !== 'admin') return false
  if (ownerGated(candidateRole)) return viewerRole === 'owner'
  return true
}
