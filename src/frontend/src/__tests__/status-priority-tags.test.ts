import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import StatusTag from '@/components/StatusTag.vue'
import PriorityTag from '@/components/PriorityTag.vue'

const tagStub = { props: ['color'], template: '<span :data-color="color"><slot /></span>' }

describe('business status and priority tags', () => {
  it.each([
    ['ticket', 'PENDING_DISPATCH', '待派工', 'orange'],
    ['dispatch', 'PENDING_ACCEPT', '待接单', 'orange'],
    ['rework', 'PENDING_DISPATCH', '待派工', 'orange'],
    ['ticket', 'UNKNOWN_STATUS', 'UNKNOWN_STATUS', 'gray'],
    ['dispatch', 'UNKNOWN_STATUS', 'UNKNOWN_STATUS', 'gray'],
    ['rework', 'UNKNOWN_STATUS', 'UNKNOWN_STATUS', 'gray'],
  ] as const)('renders %s status %s with a stable identifier', (kind, status, label, color) => {
    const wrapper = mount(StatusTag, { props: { kind, status, testid: 'status' }, global: { stubs: { ATag: tagStub } } })
    const tag = wrapper.get('[data-testid="status"]')
    expect(tag.attributes('data-status')).toBe(status)
    expect(tag.attributes('data-color')).toBe(color)
    expect(tag.text()).toBe(label)
  })

  it('keeps priority and unknown-state information in its markup', async () => {
    const wrapper = mount(PriorityTag, { props: { priority: 'P1', testid: 'priority' }, global: { stubs: { ATag: tagStub } } })
    expect(wrapper.get('[data-testid="priority"]').attributes('data-priority')).toBe('P1')
    expect(wrapper.get('[data-testid="priority"]').attributes('data-color')).toBe('red')
    expect(wrapper.text()).toContain('特急')
    await wrapper.setProps({ priority: null })
    expect(wrapper.get('[data-testid="priority"]').attributes('data-priority')).toBe('')
    expect(wrapper.get('[data-testid="priority"]').attributes('data-color')).toBe('gray')
    expect(wrapper.text()).toBe('未分级')
  })
})
