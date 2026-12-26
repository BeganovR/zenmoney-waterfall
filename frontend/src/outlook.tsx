import { useState } from 'react'
import { savingsTarget } from './planning'
import type { Envelope, PlanData, TimelineData } from './api'
import { Field, ProgressBar, Sheet, useSheetSelection } from './controls'
import { displayName, money, progress, shortDate, toMinor } from './format'

export type EnvelopePeriod = Pick<PlanData, 'next_income_date' | 'month_end_date' | 'week_end_date' | 'year_month' | 'month_result'>

export function dailyAvailable(item: Envelope) {
  return item.daily_balance_minor ?? (item.allocated_minor - item.spent_minor)
}

export function spendable(item: Envelope) {
  return item.weekly_remaining_minor == null ? item.available_minor : Math.min(item.weekly_remaining_minor,dailyAvailable(item))
}

export function incomeBeforeMonthEnd(period: EnvelopePeriod) {
  return period.next_income_date && period.next_income_date <= period.month_end_date
    ? period.next_income_date : null
}

export function pace(item: Envelope, period: EnvelopePeriod) {
  const today = period.month_result?.through
  if (!today || !item.is_active) return null
  const week = item.weekly_remaining_minor != null
  const next = item.allocated_minor < (item.plan_snapshot_minor ?? item.monthly_plan_minor) ? incomeBeforeMonthEnd(period) : null
  const end = week ? item.week_end_date ?? period.week_end_date : period.month_end_date
  const day = Date.parse(today), step = 86400000
  const until = Math.min(Date.parse(end), next && next > today ? Date.parse(next)-step : Infinity)
  const days = (until-day)/step+1
  const elapsed = Math.min(week ? (new Date(day).getUTCDay()+6)%7+1 : 31, (day-Date.parse(period.month_result!.start))/step+1)
  if (!(days>0 && elapsed>0)) return null
  const left = spendable(item)
  const spent = week ? item.weekly_spent_minor : item.spent_minor
  const average = spent == null ? null : Math.round(Math.max(0,spent)/elapsed)
  const daily = Math.floor(Math.max(0,left)/days)
  const tone = left<=0 ? 'empty' : average == null ? 'normal' : average > daily*1.1 ? 'low' : average < daily*.9 ? 'ahead' : 'normal'
  return { daily, average, tone, end:new Date(until).toISOString().slice(0,10) }
}

export function paymentDay(item: Envelope, month: string, timeline?: TimelineData) {
  if (!item.due_day) return null
  const key = `bill:${item.id}:${month}`
  const bills = (timeline?.windows ?? []).flatMap(window => window.events)
    .filter(event => event.kind === 'bill' && (event.id === key || event.id.startsWith(`${key}:`)))
  const next = bills.find(bill => !bill.paid) ?? bills.at(-1)
  if (next) return next.due_on ?? next.date
  if (item.period_override_minor != null) return null
  const [year,number] = month.split('-').map(Number)
  const day = Math.min(item.due_day,new Date(Date.UTC(year,number,0)).getUTCDate())
  return `${month}-${String(day).padStart(2,'0')}`
}

const DAY = 86_400_000

export function outlook(data: PlanData) {
  const daily = data.envelopes.filter(item => item.layer === 'daily' && item.is_active)
  const rows = daily.map(item => ({item, rate:pace(item,data)}))
  const balance = daily.reduce((sum,item) => sum + dailyAvailable(item),0)
  const total = rows.reduce((sum,row) => sum + (row.rate?.daily ?? 0),0)
  const limit = Math.min(total, Math.max(0,balance))
  const result = data.month_result
  const elapsed = result && 1 + (Date.parse(result.through) - Date.parse(result.start)) / DAY
  const remaining = result && (Date.parse(data.month_end_date) - Date.parse(result.through)) / DAY
  const spent = daily.reduce((sum,item) => sum + item.spent_minor,0)
  const projection = elapsed && elapsed >= 7 && remaining != null && remaining >= 0
    ? balance - Math.round(Math.max(0,spent) * remaining / elapsed) : null
  return {rows, limit, balance, projection}
}

export function purchaseCheck(item: Envelope, amount: number) {
  const daily = item.layer === 'daily'
  const balance = daily ? dailyAvailable(item) : item.available_minor
  const available = daily ? spendable(item) : balance
  return {
    left: balance - amount,
    missing: Math.max(0, amount - Math.max(0,balance)),
    weeklyOver: daily && item.weekly_remaining_minor != null ? Math.max(0,amount - Math.max(0,item.weekly_remaining_minor)) : 0,
    available: Math.max(0, available),
  }
}

function Purchase({data, warning}: {data: PlanData; warning: string}) {
  const choices = data.envelopes.filter(item => item.is_active && (item.layer === 'daily' || item.layer === 'sinking_fund'))
  const [id,select] = useState('')
  const [value,setValue] = useState('')
  const item = choices.find(row => String(row.id) === id)
  let amount = 0
  try { amount = toMinor(value) } catch { amount = 0 }
  const result = item && purchaseCheck(item,amount)
  return <div className="purchase-check">
    <Field label="Откуда потратить">
      <select value={id} onChange={event=>select(event.target.value)}>
        <option value="">Выберите категорию</option>
        {(['daily','sinking_fund'] as const).map(layer=>{
          const group = choices.filter(e=>e.layer === layer)
          return group.length ? <optgroup key={layer} label={layer==='daily'?'Повседневные расходы':'Фонды'}>
            {group.map(e=><option key={e.id} value={e.id}>{displayName(e.name)}</option>)}
          </optgroup> : null
        })}
      </select>
    </Field>
    <Field label="Стоимость, ₽"><input inputMode="decimal" enterKeyHint="done" value={value} onChange={e=>setValue(e.target.value)} placeholder="0" /></Field>
    {value.trim() && !amount && <p role="alert" className="error">Введите сумму больше нуля с точностью до копейки.</p>}
    {result && item && <div className="purchase-result" aria-live="polite">
      <span>Доступно по лимиту · {money(result.available)}</span>
      {amount > 0 && <>
        <strong className={result.missing ? 'deficit' : result.weeklyOver || warning ? 'caution' : 'positive'}>
          {result.missing ? `На покупку не хватает ${money(result.missing)}` : result.weeklyOver ? `Сверх недельного остатка ${money(result.weeklyOver)}` : `Останется ${money(result.left)}`}
        </strong>
        {(result.missing>0 || result.weeklyOver>0) && <span>После покупки в категории: {money(result.left)}</span>}
        {item.layer==='sinking_fund' && <small>Это резерв фонда, а не остаток карты.</small>}
      </>}
    </div>}
    <p className="funds-note">Только расчёт по выбранной категории. Покупка, перевод и изменение лимита не создаются.</p>
  </div>
}

export function SpendingGuide({data, timeline, stale, compact=false}: {
  data: PlanData; timeline?: TimelineData; stale?: boolean; compact?: boolean
}) {
  const {selection,open,sheet} = useSheetSelection<'today'|'purchase'>()
  const {rows,limit,balance,projection} = outlook(data)
  const result = data.month_result
  if (!result || !rows.length || result.through !== timeline?.as_of && !compact) return null
  const warning = stale ? 'Сначала обновите данные: суммы могут измениться.'
    : timeline?.pending_review_count || data.balance_review_count ? 'Есть неразобранные операции. Суммы предварительные.'
    : data.accounts.some(a=>a.balance_audit?.status==='discrepancy') ? 'Есть расхождение счетов. Проверьте сверку.'
    : timeline?.first_gap ? 'В календаре ожидается нехватка на платежи.' : ''
  return <>
    {compact ? <button className="surface guide-link" onClick={()=>open('purchase')} type="button" aria-haspopup="dialog">Проверить покупку</button> :
      <button type="button" className="surface guide-hero" aria-haspopup="dialog" onClick={()=>open('today')}>
        <span>{warning ? 'Расчёт на сегодня' : 'Ориентир на сегодня'}<small>{warning ? 'Нужно уточнить суммы' : 'По повседневным конвертам'}</small></span>
        <strong>{warning ? 'Подробнее' : money(limit)}</strong>
      </button>}
    {selection && <Sheet title={selection==='today' ? 'Ориентир на сегодня':'Проверить покупку'} {...sheet} fitViewport dirty={false}>
      <div className="guide-body">
        {warning && <p role="status" className="guide-warning">{warning}</p>}
        {selection==='today' ? <>
          <div className="guide-total"><span>По конвертам на {shortDate(result.through)}</span><strong>{money(limit)}</strong></div>
          <p className="funds-note">Остаток каждой категории разделён на дни до пополнения или конца периода. Лимиты не взаимозаменяемы.</p>
          {rows.map(({item,rate})=><div className="plan-row" key={item.id}>
            <span>{displayName(item.name)}<small>{rate ? `До ${shortDate(rate.end)} включительно`:'Нет расчёта'}</small></span>
            <strong>{rate ? money(rate.daily) : '—'}</strong>
          </div>)}
          {balance < rows.reduce((sum,row)=>sum+(row.rate?.daily??0),0) && <p className="funds-note">Итог ограничен общим остатком с учётом дефицитов.</p>}
          {projection != null && !warning && <details className="history guide-projection">
            <summary>{projection<0?'Может не хватить':'Может остаться'} к концу месяца · {money(Math.abs(projection))}</summary>
            <p className="funds-note">В конвертах сейчас {money(balance)}. Если сохранить средний расход с {shortDate(result.start)} и не пополнять их, к концу месяца получится {money(projection)}. Это оценка, а не свободные деньги.</p>
          </details>}
          <button type="button" className="primary" onClick={()=>open('purchase')}>Проверить покупку</button>
        </> : <Purchase data={data} warning={warning} />}
      </div>
    </Sheet>}
  </>
}

export function SavingsTarget({data}: {data:PlanData}) {
  const result = data.month_result
  if (!result) return null
  const saved = result.saved_minor + result.closing_minor
  const monthlyTarget = savingsTarget(data)
  const left = monthlyTarget - saved
  return <details className="history savings-target">
    <summary>До {money(monthlyTarget)} за месяц
      <span className={left<=0?'positive':''}>{left>0 ? `Осталось ${money(left)}` : 'Ориентир достигнут'}</span>
      <ProgressBar value={progress(saved,monthlyTarget)} label="Накопления за месяц"/>
    </summary>
    <p className="funds-note">Отложено {money(saved)} с {shortDate(result.start)} по {shortDate(result.through)}. Считаем взносы по применённым планам и при закрытии месяца. Без процентов и старого остатка.</p>
    {!!data.unverified_plan_count && <p className="caution">Часть переводов ещё не сверена с банком.</p>}
  </details>
}
