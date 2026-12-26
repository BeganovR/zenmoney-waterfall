import type { Goal, PlanData } from './api'
import { displayName, toMinor } from './format'

export const savingsTarget = (data: Pick<PlanData, 'savings_target_minor'>) => data.savings_target_minor ?? 2_000_000

export function shiftMonth(month: string, delta: number) {
  const date = new Date(`${month}-01T00:00:00Z`)
  date.setUTCMonth(date.getUTCMonth() + delta)
  return date.toISOString().slice(0, 7)
}

export interface Commitment {
  name: string
  month: string
  date?: string
  goal?: Goal
  due: number
  missing: number
}

export function commitments(data: PlanData): Commitment[] {
  const entries: Commitment[] = []
  for (const goal of data.goals) {
    if (goal.status !== 'active' && goal.status !== 'funded') continue
    const due = Math.max(0, goal.target_amount_minor - goal.spent_minor)
    if (!due) continue
    entries.push({
      name: displayName(goal.name) || 'Цель', goal, month: goal.target_month,
      date: goal.preferred_day ? `${goal.target_month}-${String(goal.preferred_day).padStart(2, '0')}` : undefined,
      due, missing: Math.min(due, Math.max(0, goal.target_amount_minor - goal.funded_minor)),
    })
  }
  for (const item of data.planned_expenses ?? []) {
    entries.push({
      name: displayName(item.name) || 'Разовый расход', month: item.date.slice(0, 7), date: item.date,
      due: item.amount_minor, missing: Math.max(0, item.amount_minor - item.reserved_minor),
    })
  }
  return entries.sort((a,b) => (a.date ?? `${a.month}-32`).localeCompare(b.date ?? `${b.month}-32`))
}

function regularSurplus(data: PlanData, optional: boolean) {
  const income = data.expected_reliable_income_minor + (optional ? data.expected_optional_income_minor : 0)
  return data.envelopes.reduce((sum,e) => sum - (e.is_active ? e.monthly_plan_minor : 0), income)
}

export function calendarYear(data: PlanData, first: string) {
  const costs = commitments(data)
  return Array.from({length: 12}, (_,index) => {
    const month = shiftMonth(first, index)
    const items = costs.filter(c => c.month === month || (month === data.year_month && c.month < month))
    const due = items.reduce((sum,c) => sum + c.due, 0)
    const missing = items.reduce((sum,c) => sum + c.missing, 0)
    const monthsBefore = (Number(month.slice(0,4)) - Number(data.year_month.slice(0,4))) * 12
      + Number(month.slice(5)) - Number(data.year_month.slice(5)) - 1
    const room = regularSurplus(data,false) + (data.forecast_adjustments?.[month] ?? 0)
    const shortfall = month > data.year_month && missing ? Math.max(0, missing - room) : 0
    return {month, items, due, missing, shortfall, rate: monthsBefore > 0 ? Math.ceil(missing / monthsBefore) : null}
  })
}

export function scenarioOptions(data: PlanData) {
  const income = data.planning_income ?? []
  const inputs = income.filter(row => row.is_reliable).map(row => ({
    key: `income:${row.id}`, group: 'Доходы', name: displayName(row.name), amount: row.expected_amount_minor, income: true,
  }))
  if (!inputs.length) inputs.push({key: 'regular', group: 'Доходы', name: 'Основной доход', amount: data.expected_reliable_income_minor, income: true})
  const groups = {mandatory: 'Обязательные платежи', daily: 'Повседневные расходы', sinking_fund: 'Взносы в фонды'}
  return [...inputs, ...data.envelopes.filter(e => e.is_active).map(e => ({
    key: `limit:${e.id}`, group: groups[e.layer], name: displayName(e.name), amount: e.monthly_plan_minor,
    income: false, fixedSchedule: e.slug === 'health_fixed',
  }))]
}

export interface Simulation {
  months: number
  optional: boolean
  goals: boolean
  values?: Record<string, string>
  purchase?: {offset: number; value: string}
}

export function inputAmount(text: string) {
  const amount = toMinor(text, true)
  if (amount > 100_000_000_000) throw new Error('Сумма одного изменения не должна превышать 1 млрд ₽.')
  return amount
}

export function simulate(data: PlanData, draft: Simulation) {
  const {months, optional, goals, values, purchase} = draft
  let monthly = regularSurplus(data, optional)
  let fixedChange = 0
  if (values) {
    for (const option of scenarioOptions(data)) {
      const value = values[option.key]
      if (!value?.trim()) continue
      const change = (inputAmount(value) - option.amount) * (option.income ? 1 : -1)
      monthly += change
      if ('fixedSchedule' in option && option.fixedSchedule) fixedChange = change
    }
  }
  const extra = purchase?.value.trim() ? inputAmount(purchase.value) : 0
  const costs = commitments(data)
  let balance = data.savings_balance_minor ?? 0
  let adjustment = 0, missing = 0, scheduled = 0
  const schedule = Array.from({length: months}, (_,i) => {
    const month = shiftMonth(data.year_month, i + 1)
    const exception = data.forecast_adjustments?.[month]
    const correction = exception == null ? 0 : exception - fixedChange
    adjustment += correction
    let need = 0
    for (const cost of costs) {
      if (cost.month !== month && !(i === 0 && cost.month < month)) continue
      if (cost.goal && !goals) continue
      if (cost.goal) missing += cost.missing
      else scheduled += cost.missing
      need += cost.missing
    }
    const once = i + 1 === purchase?.offset ? extra : 0
    const change = monthly + correction - need - once
    balance += change
    if (!Number.isSafeInteger(balance)) throw new Error('Сумма выходит за допустимый диапазон.')
    return {month, change, balance, correction, need, once}
  })
  return {monthly, missing, scheduled, adjustment, balance, schedule}
}

export type ReportPeriod = Pick<PlanData, 'envelopes'|'month_result'|'store_stats'|'savings_target_minor'>

export function monthHealth(view: ReportPeriod) {
  const result = view.month_result
  if (!result) return null
  const rows = view.envelopes.filter(e => e.layer !== 'sinking_fund' && (e.is_active || e.spent_minor || e.allocated_minor))
  const compared = rows.filter(e => e.has_month_plan !== false).map(e => {
    const plan = e.plan_snapshot_minor ?? e.monthly_plan_minor
    const gap = e.layer === 'daily' ? Math.min(0, e.daily_balance_minor ?? (e.allocated_minor - e.spent_minor)) : 0
    return {name: displayName(e.name), id: e.id, daily: e.layer === 'daily', delta: e.spent_minor - plan, plan, gap}
  })
  const over = compared.filter(row => row.delta > 0).sort((a,b) => b.delta - a.delta)
  const under = compared.filter(row => row.daily && row.delta < 0).sort((a,b) => a.delta - b.delta)
  const uncovered = compared.filter(row => row.gap < 0).sort((a,b) => a.gap - b.gap)
  const changes = view.store_stats?.day ? rows.map(e => ({
    name: displayName(e.name), delta: view.store_stats?.changes[String(e.id)] ?? 0,
  })).filter(c => c.delta !== 0).sort((a,b) => Math.abs(b.delta) - Math.abs(a.delta)) : []
  return {
    over, under, uncovered, changes, compared: compared.length,
    above: over.reduce((sum,r) => sum + r.delta, 0),
    partial: !result.start.endsWith('-01'), saved: result.saved_minor + result.closing_minor,
    pending: Boolean(result.pending_count || result.proposed_count),
  }
}
