import { describe, expect, it } from 'vitest'

import type { Role } from '@/api/types'

import { OWNER_ONLY, READ_ONLY, ownerOnlyLock, repoScopeLock } from './policyPermissions'

const ROLES: Role[] = ['owner', 'admin', 'team_lead', 'member', 'billing']

describe('repoScopeLock', () => {
  it('lets an admin turn collection off', () => {
    // The urgent direction. Waiting for the owner to come back from leave is
    // not an acceptable answer to "we are recording people's side projects".
    expect(repoScopeLock('admin', true)).toBe('')
  })

  it('does not let an admin turn it back on', () => {
    expect(repoScopeLock('admin', false)).toBe(OWNER_ONLY)
  })

  it('lets an owner move it in either direction', () => {
    expect(repoScopeLock('owner', true)).toBe('')
    expect(repoScopeLock('owner', false)).toBe('')
  })

  it.each(['team_lead', 'member', 'billing'] as const)('locks %s in both directions', (role) => {
    expect(repoScopeLock(role, true)).toBe(READ_ONLY)
    expect(repoScopeLock(role, false)).toBe(READ_ONLY)
  })

  it('locks a signed-in caller with no role at all', () => {
    // `me.role` is null while a membership is being resolved, and an
    // optimistic default there would render a control the backend refuses.
    expect(repoScopeLock(null, true)).toBe(READ_ONLY)
  })

  it('always gives a reason when it locks', () => {
    for (const role of ROLES) {
      for (const current of [true, false]) {
        const lock = repoScopeLock(role, current)
        // A disabled switch that says nothing reads as a broken product.
        expect(lock === '' || lock.length > 20).toBe(true)
      }
    }
  })
})

describe('ownerOnlyLock', () => {
  it('reserves the allow list for the owner, admin included', () => {
    expect(ownerOnlyLock('owner')).toBe('')
    expect(ownerOnlyLock('admin')).not.toBe('')
    expect(ownerOnlyLock('member')).not.toBe('')
  })
})
