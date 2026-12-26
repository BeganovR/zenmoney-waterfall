import { displayName } from './format'

export interface TimelineEvent {
  id: string
  date: string
  due_on?: string | null
  overdue?: boolean
  name: string
  description?: string | null
  description_items?: string[]
  amount_minor: number
  kind: 'income' | 'bill' | 'expense'
  status: 'covered' | 'covered_after_income' | 'shortfall' | 'expected' | 'paid' | 'reserved'
  balance_minor: number
  reliable: boolean
  covered_on: string | null
  paid: boolean
  editable: boolean
}

export interface TimelineData {
  budget_version?: string
  as_of: string
  through: string
  gateway_balance_minor: number
  gateway_account_title?: string
  gateway_account_institution?: string | null
  available_gateway_minor: number
  gateway_reserved_minor?: number
  gateway_reserved_items?: { name: string; amount_minor: number }[]
  minimum_balance_minor: number
  minimum_balance_date?: string | null
  minimum_balance_event_name?: string | null
  daily_monthly_budget_minor?: number
  pending_review_count: number
  net_reimbursement_minor?: number
  first_gap: { date: string; amount_minor: number } | null
  windows: {
    start_date: string
    end_date: string
    next_income_name?: string | null
    next_income_date?: string | null
    events: TimelineEvent[]
    daily_reserve_minor: number
    ending_balance_minor: number
  }[]
}

export interface Envelope {
  daily_balance_minor?: number
  id: number
  slug: string
  name: string
  description?: string | null
  description_items?: string[]
  layer: 'mandatory' | 'daily' | 'sinking_fund'
  monthly_plan_minor: number
  period_override_minor?: number
  plan_snapshot_minor?: number
  has_month_plan?: boolean
  available_minor: number
  allocated_minor: number
  spent_minor: number
  due_day: number | null
  is_active: boolean
  control_mode: string
  weekly_remaining_minor: number | null
  weekly_budget_minor?: number | null
  weekly_spent_minor?: number | null
  week_end_date?: string | null
  service_reserve_minor?: number
  future_reserve_minor?: number
  fund_limit_minor?: number | null
  annual_target_minor: number | null
}

export const roles = {
  gateway: 'Шлюз',
  daily_card: 'Повседневная карта',
  sinking_funds: 'Фонды',
  savings: 'Накопления',
  credit_card_pool: 'Кредитная карта',
  ignored: 'Игнорировать',
} as const

export type Role = keyof typeof roles
export interface Binding {
  account_id: number
  role: Role
  is_primary: boolean
}

export type AccountBudgetComponent =
  | 'mandatory' | 'daily' | 'goals' | 'funds' | 'gap_reserve'
  | 'reimbursement' | 'savings' | 'credit_card' | 'adjustment' | 'mandatory_unreserved' | 'released_goal' | 'released_expense' | 'passive_income'

export interface Account {
  id: number
  title: string
  institution: string | null
  current_balance_minor: number
  is_archived: boolean
  is_active?: boolean
  bindings: Omit<Binding, 'account_id'>[]
  breakdown?: { label: string; amount_minor: number; detail?: string | null }[]
  balance_audit?: {
    bank_minor: number
    budget_minor: number
    difference_minor: number
    status: 'balanced' | 'pending_review' | 'reimbursement_pending' | 'discrepancy'
    mirror_discrepancy?: boolean
    related_operations?: string[]
    hint?: string | null
    components_minor?: Partial<Record<AccountBudgetComponent, number>>
  } | null
}

export interface Goal {
  id: number
  name: string
  preferred_day?: number | null
  target_month: string
  target_amount_minor: number
  funded_minor: number
  spent_minor: number
  gross_spent_minor: number
  refunded_minor: number
  status: 'active' | 'funded' | 'completed' | 'cancelled'
  funding_mode: 'asap' | 'split_by_income'
  stage_day?: number | null
  stage_percent?: number | null
}

export interface ReallocationOptions {
  deficit_minor: number
  sources: { kind: 'goal' | 'fund' | 'daily'; id: number; name: string; available_minor: number }[]
}

export interface MerchantRule {
  id: number
  pattern: string
  match_type: string
  target_envelope_id: number | null
  auto_approve: boolean
  never_auto_approve: boolean
  is_active: boolean
}

export interface Merchant { name: string; net: number; count: number; gross?: number }

export interface PlanData {
  savings_target_minor?: number
  shops?: (Merchant & {id:number})[]
  merchants?: Merchant[]
  forecast_adjustments?: Record<string,number>
  planning_income?: {id: number; name: string; expected_amount_minor: number; is_reliable: boolean}[]
  planned_expenses?: {date: string; name: string; amount_minor: number; reserved_minor: number}[]
  savings_curve?: number[]
  store_stats?: { day: number | null; changes: Record<string,number>; largest: {name:string; amount:number} | null; frequent: {name:string; count:number} | null }
  month_result?: {
    closed?: boolean; pending_count?: number; proposed_count?: number
    start: string; through: string; income_minor: number; saved_minor: number
    spent_minor?: number; interest_minor: number; goal_spent_minor: number; closing_minor: number
  }
  budget_version?: string
  savings_balance_minor?: number | null
  last_sync_at?: string | null
  sync_failed?: boolean
  year_month: string
  week_end_date: string
  month_end_date: string
  next_income_date: string | null
  next_income_name: string | null
  expected_reliable_income_minor: number
  expected_optional_income_minor: number
  envelopes: Envelope[]
  accounts: Account[]
  balance_review_count?: number
  unverified_plan_count?: number
  goals: Goal[]
  merchant_rules: MerchantRule[]
  pending_reimbursement_minor: number
  net_reimbursement_minor: number
  reimbursement_transfers: { raw_tx_id: number; previous_minor?: number; purchases?: { id: number; date: string; name: string }[]; date: string; amount_minor: number; direction?: 'card_to_gateway' | 'gateway_to_card' }[]
  fund_history: {
    id: number; envelope_id: number; goal_transfer?: boolean; date: string | null; amount_minor: number; entry_type: string;
    effect: 'expense' | 'refund' | 'allocation' | 'rollover_in' | 'rollover_out';
  }[]
}

interface TelegramWebApp {
  HapticFeedback?: { selectionChanged(): void; notificationOccurred(kind:'success'|'error'): void }
  initData: string
  colorScheme?: 'light' | 'dark'
  onEvent?(event: 'themeChanged', callback: () => void): void
  offEvent?(event: 'themeChanged', callback: () => void): void
  ready?(): void
  expand?(): void
  setHeaderColor?(color: string): void
  setBackgroundColor?(color: string): void
  setBottomBarColor?(color: string): void
}

declare global {
  interface Window {
    Telegram?: { WebApp?: TelegramWebApp }
  }
}

export async function request<T>(
  path: string, method = 'GET', body?: unknown,
  { signal, idempotencyKey, budgetVersion, opening }: { opening?: boolean; signal?: AbortSignal; idempotencyKey?: string; budgetVersion?: string } = {},
) {
  if (method !== 'GET' && !idempotencyKey) idempotencyKey = crypto.randomUUID()
  const deadline = AbortSignal.timeout(25000)
  const hasBody = body !== undefined
  const initData = window.Telegram?.WebApp?.initData
  const response = await fetch(`/api${path}`, {
    method,
    credentials: 'same-origin',
    signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
    headers: {
      ...(initData ? { 'X-Telegram-Init-Data': initData } :
        import.meta.env.DEV && import.meta.env.VITE_DEV_AUTH_BYPASS === 'true'
          ? { 'X-Local-Dev-Auth': '1' } : {}),
      ...(hasBody ? { 'Content-Type': 'application/json' } : {}),
      ...(opening ? { 'X-Refresh-Mode': 'opening' } : {}),
      ...(budgetVersion ? { 'X-Budget-Version': budgetVersion } : {}),
      ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
    },
    body: hasBody ? JSON.stringify(body) : undefined,
  }).catch((issue: unknown) => {
    if (signal?.aborted) throw issue
    throw new Error(deadline.aborted ? 'Сервер не ответил вовремя. Повторите попытку.' : 'Нет связи с сервером. Проверьте подключение и повторите попытку.')
  })
  if (response.status === 401 || response.status === 403) {
    throw new Error('Откройте приложение из авторизованного чата с ботом.')
  }
  if ([400, 409, 422].includes(response.status)) {
    const payload = await response.json().catch(() => null)
    if (response.status === 409 && budgetVersion) window.dispatchEvent(new Event('budget-conflict'))
    const detail = typeof payload?.detail === 'string' ? displayName(payload.detail) : ''
    throw new Error(detail || (response.status === 409
      ? 'Данные изменились. Закройте форму, обновите экран и повторите.'
      : 'Проверьте поля и выбранное действие.'))
  }
  if (!response.ok) {
    throw new Error('Сервис временно недоступен. Попробуйте ещё раз.')
  }
  return (response.status === 204 ? undefined : await response.json()) as T
}
