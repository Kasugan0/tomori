import { afterEach, describe, expect, it } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import StatusTag from '@/components/StatusTag.vue'
import PriorityTag from '@/components/PriorityTag.vue'

enableAutoUnmount(afterEach)

const tagStub = { props: ['color'], template: '<span :data-color="color"><slot /></span>' }

describe('business status and priority tags', () => {
  it.each([
    ['ticket', 'AI_CANDIDATE_PENDING', '待确认候选', 'orange'],
    ['ticket', 'PENDING_DISPATCH', '待派工', 'orange'],
    ['ticket', 'DISPATCHED', '已派工待接单', 'arcoblue'],
    ['ticket', 'IN_REPAIR', '维修中', 'arcoblue'],
    ['ticket', 'PENDING_ACCEPTANCE', '待验收', 'orange'],
    ['ticket', 'REWORK_PENDING_DISPATCH', '返修待派工', 'red'],
    ['ticket', 'MANUAL_REVIEW', '人工复核中', 'red'],
    ['ticket', 'CLOSED', '已关闭', 'green'],
    ['ticket', 'CANCELLED', '已撤销', 'gray'],
    ['dispatch', 'PENDING_ACCEPT', '待接单', 'orange'],
    ['dispatch', 'ACCEPTED', '维修中', 'arcoblue'],
    ['dispatch', 'REJECTED', '已拒单', 'red'],
    ['dispatch', 'TIMEOUT_REASSIGNED', '超时已回收', 'red'],
    ['dispatch', 'COMPLETED', '已完工', 'green'],
    ['dispatch', 'ESCALATED', '已升级', 'red'],
    ['dispatch', 'CANCELLED', '已取消', 'gray'],
    ['rework', 'PENDING_DISPATCH', '待派工', 'orange'],
    ['rework', 'IN_MANUAL_REVIEW', '待人工复核', 'red'],
    ['rework', 'DISPATCHED', '已派工', 'arcoblue'],
    ['rework', 'IN_REPAIR', '返修中', 'arcoblue'],
    ['rework', 'PENDING_ACCEPTANCE', '待验收', 'orange'],
    ['rework', 'PASSED', '返修通过', 'green'],
    ['rework', 'CLOSED_BY_REVIEW', '复核结案', 'gray'],
    ['rework', 'CANCELLED', '已取消', 'gray'],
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

  it('updates status metadata when kind and status change', async () => {
    const wrapper = mount(StatusTag, { props: { kind: 'ticket', status: 'CANCELLED', testid: 'status' }, global: { stubs: { ATag: tagStub } } })
    await wrapper.setProps({ kind: 'dispatch', status: 'ACCEPTED' })
    const tag = wrapper.get('[data-testid="status"]')
    expect(tag.attributes('data-status')).toBe('ACCEPTED')
    expect(tag.attributes('data-color')).toBe('arcoblue')
    expect(tag.text()).toBe('维修中')
    await wrapper.setProps({ kind: 'rework', status: 'PASSED' })
    expect(tag.attributes('data-status')).toBe('PASSED')
    expect(tag.attributes('data-color')).toBe('green')
    expect(tag.text()).toBe('返修通过')
  })

  it.each([
    ['P1', '特急', 'red'],
    ['P2', '加急', 'orange'],
    ['P3', '普通', 'arcoblue'],
    ['P4', '观察', 'gray'],
  ] as const)('renders priority %s', (priority, label, color) => {
    const wrapper = mount(PriorityTag, { props: { priority, testid: 'priority' }, global: { stubs: { ATag: tagStub } } })
    const tag = wrapper.get('[data-testid="priority"]')
    expect(tag.attributes('data-priority')).toBe(priority)
    expect(tag.attributes('data-color')).toBe(color)
    expect(tag.text()).toBe(`${priority} ${label}`)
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
