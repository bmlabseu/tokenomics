/* Who may change what on the data policy.
 *
 * A mirror of `tenants.views.CanChangePolicy`, and only ever a rendering hint:
 * the backend checks again on every request, and a stale page that offers a
 * control it should not gets a 403 rather than a quiet success. It exists so a
 * control that cannot be moved says why, because a disabled switch with no
 * explanation reads as the product being broken rather than as a missing role.
 *
 * The repository-scope fields are the only ones on the policy whose rule has a
 * direction rather than a gate. Turning collection off is the urgent
 * direction -- an admin who finds the pipeline recording their colleagues'
 * side projects should be able to stop it now, not when whoever holds the
 * owner seat is back from leave. Turning it back on widens what the product
 * records about people, which is what the owner gate is for. */

import type { Role } from '@/api/types'

/* Both strings are the ones `CanChangePolicy` answers with, verbatim. A page
 * that predicts the refusal and a server that issues it must not phrase it two
 * ways -- the reader would take them for two different rules. */
export const OWNER_ONLY = 'Only an organisation owner can widen what this organisation collects.'
export const READ_ONLY = 'Only an owner or admin can change the data policy.'
/** Adding a pattern only ever includes more repositories. */
export const PATTERNS_OWNER_ONLY =
  'Adding a pattern only ever includes more repositories, so it is an owner action.'

/** Why a repository-scope switch cannot be moved. Empty means it can be.
 *
 * `current` is the switch's present position, because that is what decides
 * which direction moving it goes in. */
export function repoScopeLock(role: Role | null, current: boolean): string {
  if (role === 'owner') return ''
  if (role !== 'admin') return READ_ONLY
  return current ? '' : OWNER_ONLY
}

/** Every other policy field, including the allow list, is owner-only. */
export function ownerOnlyLock(role: Role | null): string {
  return role === 'owner' ? '' : PATTERNS_OWNER_ONLY
}
