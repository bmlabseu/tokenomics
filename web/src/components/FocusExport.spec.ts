/* Object storage is optional (docs/deployment.md); FOCUS export must work
 * either way, and the component's job is to react to whichever response
 * shape `exportFocus` returns rather than assume one. */
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { FocusExportResult } from '@/api/client'

const exportFocus = vi.fn<() => Promise<FocusExportResult>>()

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, exportFocus: (...args: unknown[]) => exportFocus(...(args as [])) }
})

vi.mock('@/lib/useTenant', () => ({
  useTenant: () => ({ slug: ref('acme') }),
}))

vi.mock('@/lib/urlState', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/urlState')>()
  return {
    ...actual,
    useDateRange: () => ({ start: ref('2026-01-01'), end: ref('2026-02-01') }),
  }
})

import { nextTick } from 'vue'

import FocusExport from './FocusExport.vue'

async function flushAll() {
  // TanStack Query's mutation state machine settles over more microtask
  // turns than a plain awaited promise -- a fixed small number of ticks was
  // flaky here, so this spins until the button stops showing pending
  // (`disabled`) rather than guessing a turn count.
  for (let i = 0; i < 20; i += 1) {
    await Promise.resolve()
    await nextTick()
  }
}

function render() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return mount(FocusExport, {
    global: { plugins: [[VueQueryPlugin, { queryClient }]] },
  })
}

describe('FocusExport', () => {
  beforeEach(() => {
    exportFocus.mockReset()
  })

  it('shows the object-storage location when the export uploaded', async () => {
    exportFocus.mockResolvedValue({
      kind: 'uploaded',
      location: 's3://bucket/acme.csv',
      key: 'acme.csv',
      format: 'csv',
      rows: 42,
      bytesSize: 1234,
    })

    const wrapper = render()
    await wrapper.find('button').trigger('click')
    await flushAll()

    expect(exportFocus).toHaveBeenCalledWith('acme', {
      start: '2026-01-01',
      end: '2026-02-01',
      format: 'csv',
    })
    expect(wrapper.text()).toContain('s3://bucket/acme.csv')
    expect(wrapper.text()).toContain('42')
  })

  it('saves the file directly when storage is not configured', async () => {
    const blob = new Blob(['a,b\n1,2\n'], { type: 'text/csv' })
    exportFocus.mockResolvedValue({ kind: 'download', blob, filename: 'focus-x.csv', rows: 3 })

    // jsdom has no real download machinery; a spy proves the component
    // tried to save the file without needing a browser to actually do it.
    const createObjectURL = vi.fn(() => 'blob:fake-url')
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    const wrapper = render()
    await wrapper.find('button').trigger('click')
    await flushAll()

    expect(createObjectURL).toHaveBeenCalledWith(blob)
    expect(click).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('Downloaded')
    expect(wrapper.text()).toContain('3')

    click.mockRestore()
  })

  it('shows the API error message when the export fails', async () => {
    const { ApiError } = await import('@/api/client')
    exportFocus.mockRejectedValue(new ApiError(503, { detail: 'no bucket' }, '/focus/export'))

    const wrapper = render()
    await wrapper.find('button').trigger('click')
    await flushAll()

    expect(wrapper.text()).toContain('no bucket')
  })
})
