import { ref, watch } from 'vue'
import type { DispatchRecordOut, RoleCode, ScopeAuthorizationOut, TicketStatus } from '@/shared/types'

export type TicketAction =
  | 'confirm'
  | 'cancel'
  | 'regrade'
  | 'dispatch'
  | 'reassign'
  | 'accept'
  | 'reject'
  | 'complete'
  | 'acceptance'
  | 'review-resolve'

interface ActionRule {
  allow: ReadonlyArray<RoleCode>
  statuses: ReadonlyArray<TicketStatus>
  scope?: ScopeAuthorizationOut['scope_type']
}

const RULES: Record<TicketAction, ActionRule> = {
  confirm: { allow: ['INSPECTOR'], statuses: ['AI_CANDIDATE_PENDING'], scope: 'INSPECT' },
  cancel: {
    allow: ['INSPECTOR', 'ADMIN'],
    statuses: ['AI_CANDIDATE_PENDING', 'PENDING_DISPATCH'],
  },
  regrade: {
    allow: ['ADMIN'],
    statuses: ['PENDING_DISPATCH', 'DISPATCHED', 'IN_REPAIR', 'REWORK_PENDING_DISPATCH', 'PENDING_ACCEPTANCE', 'MANUAL_REVIEW'],
  },
  dispatch: { allow: ['ADMIN'], statuses: ['PENDING_DISPATCH', 'REWORK_PENDING_DISPATCH'], scope: 'MANAGE' },
  reassign: { allow: ['ADMIN'], statuses: ['DISPATCHED'], scope: 'MANAGE' },
  accept: { allow: ['TECHNICIAN'], statuses: ['DISPATCHED'] },
  reject: { allow: ['TECHNICIAN'], statuses: ['DISPATCHED'] },
  complete: { allow: ['TECHNICIAN'], statuses: ['IN_REPAIR'] },
  acceptance: { allow: ['INSPECTOR'], statuses: ['PENDING_ACCEPTANCE'], scope: 'INSPECT' },
  'review-resolve': { allow: ['ADMIN'], statuses: ['MANUAL_REVIEW'] },
}

export interface ActionUserContext {
  id: number
  role_code: RoleCode | null
  scope_authorizations?: ScopeAuthorizationOut[]
}

interface ActionTicketContext {
  status: TicketStatus
  reporter_account_id?: number
  region_id?: number
  dispatches?: ReadonlyArray<Pick<DispatchRecordOut, 'status'>>
}

export function can(
  action: TicketAction,
  ticket: ActionTicketContext | null | undefined,
  user: ActionUserContext | null | undefined,
  now = Date.now(),
): boolean {
  if (!ticket || !user || !user.role_code) return false
  const rule = RULES[action]
  if (!rule.allow.includes(user.role_code) || !rule.statuses.includes(ticket.status)) return false

  const inspectorCancel = action === 'cancel' && user.role_code === 'INSPECTOR'
  if (inspectorCancel && ticket.status === 'PENDING_DISPATCH' && ticket.reporter_account_id !== user.id) return false
  if (action === 'reassign' && !ticket.dispatches?.some(({ status }) => status === 'PENDING_ACCEPT' || status === 'ACCEPTED')) return false

  const requiredScope = inspectorCancel ? 'INSPECT' : rule.scope
  if (!requiredScope) return true
  return (user.scope_authorizations ?? []).some((scope) =>
    scope.account_id === user.id && scope.region_id === ticket.region_id &&
    scope.scope_type === requiredScope && scope.is_active &&
    Date.parse(scope.valid_from) <= now &&
    (scope.valid_to === null || Date.parse(scope.valid_to) > now),
  )
}

interface ActionSession {
  isAuthenticated: boolean
  meLoaded: boolean
  account: { id: number } | null
  roleCode: RoleCode | null
  scopeAuthorizations: ScopeAuthorizationOut[]
}

export function useTicketActions(session: ActionSession) {
  const clock = ref(Date.now())
  watch(() => session.scopeAuthorizations.flatMap(({ valid_from, valid_to }) => [
    Date.parse(valid_from), valid_to === null ? Infinity : Date.parse(valid_to),
  ]), (boundaries, _, onCleanup) => {
    let timer: ReturnType<typeof setTimeout> | undefined
    function schedule(): void {
      const now = Date.now()
      clock.value = now
      const next = Math.min(...boundaries.filter((time) => Number.isFinite(time) && time > now))
      if (Number.isFinite(next)) timer = setTimeout(schedule, Math.min(next - now, 2_147_483_647))
    }
    schedule()
    onCleanup(() => clearTimeout(timer))
  }, { immediate: true })

  return (action: TicketAction, ticket: ActionTicketContext | null | undefined, now = clock.value): boolean => {
    const account = session.account
    return session.isAuthenticated && session.meLoaded && account !== null && can(action, ticket, {
      id: account.id,
      role_code: session.roleCode,
      scope_authorizations: session.scopeAuthorizations,
    }, now)
  }
}
