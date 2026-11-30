/* OpenCost's reserved allocation keys, mirrored from
 * `backend/attribution/buckets.py`.
 *
 * These arrive as rows, not nulls, so that "sum of parts == invoice" stays
 * checkable. Rendering `__unassigned__` verbatim would look like a bug, and
 * hiding the row would break the invariant it exists to protect -- so it gets a
 * label and a explanation instead. */

export const UNALLOCATED = '__unallocated__'
export const SHARED = '__shared__'
export const IDLE = '__idle__'
export const FILTERED = '__filtered__'
export const UNASSIGNED = '__unassigned__'
export const UNSCOPED = '__unscoped__'
export const WITHHELD = '__withheld__'

const LABEL: Record<string, { label: string; detail: string }> = {
  [UNALLOCATED]: {
    label: 'Unallocated',
    detail: 'Measured spend with no attributing link.',
  },
  [SHARED]: {
    label: 'Shared',
    detail: 'Deliberately spread across subjects by a share coefficient.',
  },
  [IDLE]: {
    label: 'Idle',
    detail: 'Paid for and not consumed — seats, subscriptions, committed spend.',
  },
  [FILTERED]: {
    label: 'Filtered out',
    detail: 'The share of a pool belonging to subjects this filter excluded.',
  },
  [UNASSIGNED]: {
    label: 'No team',
    detail: 'Developers who exist but are enrolled in no team.',
  },
  [WITHHELD]: {
    label: 'Withheld',
    detail:
      'A developer who asked not to be reported on individually. Their spend is ' +
      'still counted in every total on this page; only the name is withheld.',
  },
  [UNSCOPED]: {
    label: 'Outside this organisation',
    detail:
      'Spend from sessions in repositories this organisation does not collect. ' +
      'Measured so the totals still add up; nothing about the repository is recorded.',
  },
}

export function isReserved(key: string): boolean {
  return key in LABEL
}

export function bucketLabel(key: string): string {
  return LABEL[key]?.label ?? key
}

export function bucketDetail(key: string): string {
  return LABEL[key]?.detail ?? ''
}
