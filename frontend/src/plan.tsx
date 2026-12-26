import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react'
import {
  request, roles, type Account, type AccountBudgetComponent, type Binding, type Envelope, type Goal,
  type Merchant, type MerchantRule, type PlanData, type ReallocationOptions, type Role,
} from './api'
import { haptic, Field, Problem, ProgressBar, Sheet, useAction, useSheetSelection, type SheetControls } from './controls'
import { Description } from './description'
import { displayName, longMonth, money, progress, shortDate, shortMonth, toMinor } from './format'
import './plan-detail.css'
import { MonthHealth, ScenarioButton, YearView } from './horizon'
import { simulate } from './planning'
import { dailyAvailable, incomeBeforeMonthEnd, pace, spendable, SpendingGuide, SavingsTarget, paymentDay, type EnvelopePeriod } from './outlook'
import type { TimelineData } from './api'
export { pace, spendable } from './outlook'

type Editor =
  | { kind: 'envelope'; item: Envelope }
  | { kind: 'reallocate'; item: Envelope }
  | { kind: 'goal'; item?: Goal }
  | { kind: 'fund' }
  | { kind: 'rule'; item: MerchantRule }
  | { kind: 'settle' }
  | { kind: 'bindings' }
  | { kind: 'reconcile'; account: Account; mode: ReconciliationMode }

type ReconciliationMode = 'allocate_envelope' | 'adjust_buffer'

const historyLabels = {
  expense: 'Расход', refund: 'Возврат', allocation: 'Пополнение',
  rollover_in: 'Перенос в фонд', rollover_out: 'Перенос из фонда',
}

function monthlyTotal(envelopes: Envelope[], recurring=false) {
  return envelopes.reduce((sum, item) => sum + (item.is_active ? (recurring ? item.monthly_plan_minor : item.period_override_minor ?? item.monthly_plan_minor) : 0), 0)
}

export type PlanTab = 'budget' | 'bills' | 'funds' | 'accounts' | 'reports'

const shortDailyNames: Record<string, string> = {
  groceries: 'Продукты', cafes: 'Кафе', lunch: 'Обеды',
  household: 'Для дома', leisure: 'Досуг', taxi_card_legacy: 'Такси · карта', taxi_carshare: 'Такси',
}
const weekday = new Intl.DateTimeFormat('ru-RU', { weekday: 'short', timeZone: 'UTC' })

const accountBudgetLabels: [AccountBudgetComponent, string][] = [
  ['mandatory', 'Обязательные счета'], ['daily', 'Повседневные конверты'],
  ['mandatory_unreserved', 'Оплачено без резерва'],
  ['goals', 'Цели'], ['funds', 'Фонды'], ['gap_reserve', 'Резерв до дохода'], ['released_goal', 'Остаток закрытых целей'], ['released_expense', 'Освобождено из разовых расходов'],
  ['reimbursement', 'Возмещение'], ['savings', 'Накопления'], ['credit_card', 'Кредитка'],
  ['passive_income', 'Проценты и кэшбэк'], ['adjustment', 'Корректировка сверки'],
]

type ReportData = Pick<PlanData,'year_month'|'shops'|'merchants'|'envelopes'|'store_stats'|'month_result'|'unverified_plan_count'>

function Reports({data, stale}: {data: PlanData; stale?: boolean}) {
  const [offset,setOffset] = useState(0)
  const [past,setPast] = useState<ReportData>()
  const [error,setError] = useState(false)
  const [attempt,retry] = useState(0)
  const [byCount,setByCount] = useState(false)
  const picker = useSheetSelection<boolean>()
  const months = Array.from({length:12},(_,i)=> {
    const date = new Date(`${data.year_month}-01T00:00:00Z`)
    date.setUTCMonth(date.getUTCMonth()-i)
    return date.toISOString().slice(0,7)
  })
  const month = months[offset]
  function choose(index: number) {
    if (offset!==index) {
      setOffset(index)
      setPast(undefined)
      setError(false)
      haptic('select')
    }
    if (picker.selection) picker.sheet.close()
  }
  useEffect(() => {
    if (!offset) return
    const controller = new AbortController()
    request<ReportData>(`/snapshot?year_month=${month}`, 'GET', undefined, {signal:controller.signal}).then(value => {
      if (!controller.signal.aborted) {
        if (value.year_month === month) setPast(value)
        else setError(true)
      }
    }).catch(() => { if (!controller.signal.aborted) setError(true) })
    return () => controller.abort()
  },[month,offset,attempt,data.budget_version])
  const view = !offset ? data : past?.year_month === month ? past : undefined
  return <>
    <div className="month-switch surface">
      <button type="button" aria-label="Предыдущий месяц" disabled={offset===11} onClick={()=>choose(offset+1)}><Chevron direction="left"/></button>
      <button className="month-current" type="button" aria-haspopup="dialog" aria-expanded={!!picker.selection} onClick={()=>picker.open(true)}>
        <span key={month}>{longMonth(month)}</span><Chevron/>
      </button>
      <button type="button" aria-label="Следующий месяц" disabled={!offset} onClick={()=>choose(offset-1)}><Chevron direction="right"/></button>
    </div>
    {picker.selection && <Sheet title="Месяц отчёта" {...picker.sheet}>
      {Array.from(new Set(months.map(m=>m.slice(0,4)))).map(year=><section className="month-year" key={year}>
        <h3>{year}</h3><div>{months.map((m,i)=>({m,i})).filter(({m})=>m.startsWith(year)).reverse().map(({m,i})=>
          <button type="button" key={m} aria-label={longMonth(m)} aria-pressed={i===offset} onClick={()=>choose(i)}>{longMonth(m).split(' ')[0]}</button>)}</div>
      </section>)}
    </Sheet>}
    <div key={month} className="report-body" aria-busy={!view && !error}>
      {!view ? <div className="surface empty" role="status">{error ? <>Не удалось загрузить отчёт. <button className="quiet" onClick={()=>{setError(false);retry(n=>n+1)}}>Повторить</button></> : 'Загружаю отчёт…'}</div>
        : offset>0 && !view.month_result && !view.shops?.length ? <p className="surface empty">За этот месяц ещё нет данных бюджета.</p> : <>
          {view.month_result && <section className="surface report-overview">
            <dl>
              <div><dt>Распределено</dt><dd>{money(view.month_result.income_minor)}</dd></div>
              <div><dt>В копилку</dt><dd className="positive">{money(view.month_result.saved_minor + view.month_result.closing_minor)}</dd></div>
            </dl>
            {view.month_result.spent_minor != null && <div className="plan-row"><span>Расходы с учётом возвратов</span><strong>{money(view.month_result.spent_minor)}</strong></div>}
            {view.month_result.income_minor>0 && <div className="share-chart">
              <ProgressBar value={progress(view.month_result.saved_minor+view.month_result.closing_minor,view.month_result.income_minor)} label="Доля дохода в копилку" />
              <small>В копилку · {Math.round(100*(view.month_result.saved_minor+view.month_result.closing_minor)/view.month_result.income_minor)}% распределённого дохода</small>
            </div>}
          </section>}
          <MonthHealth view={view} stale={!offset && stale} />
          <MonthlyReport data={view} />
          <ShopReport view={view} byCount={byCount} sort={value=>{setByCount(value);haptic('select')}}/>
        </>}
    </div>
  </>
}

function Chevron({direction='down'}:{direction?:'down'|'left'|'right'}) {
  return <svg className={`chevron ${direction}`} width="18" height="18" viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="m5 8 5 5 5-5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"/></svg>
}

function shopOrder(a: Merchant, b: Merchant, byCount: boolean) {
  return (byCount ? b.count-a.count : b.net-a.net) || (byCount ? b.net-a.net : b.count-a.count) || a.name.localeCompare(b.name,'ru')
}

function MerchantRow({row,byCount,max}: {row: Merchant; byCount:boolean; max:number}) {
  const metric = byCount ? row.count : row.net
  return <div className="plan-row shop-line">
    <span>{displayName(row.name) || 'Без названия'}
      <small>{byCount ? money(row.net) : `Покупок: ${row.count}`}{row.count>0 && row.gross!=null && ` · в среднем ${money(Math.round(row.gross/row.count))}`}</small>
      <span className="chart-track"><i style={{width:`${progress(metric,max)}%`}}/></span>
    </span>
    <strong>{byCount ? `${row.count} пок.` : money(row.net)}</strong>
  </div>
}

function ShopReport({view,byCount,sort}: {view:ReportData;byCount:boolean;sort:(value:boolean)=>void}) {
  const [all,setAll] = useState(false)
  const [query,setQuery] = useState('')
  const list = useRef<HTMLDivElement>(null)
  const positions = useRef(new Map<Element,number>())
  function switchOrder(value:boolean) {
    if (value===byCount) return
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
      for (const el of list.current?.querySelectorAll('.store-group,.shop-line') ?? []) {
        if (el.getClientRects().length) positions.current.set(el,el.getBoundingClientRect().top)
      }
    }
    sort(value)
  }
  useLayoutEffect(()=>{
    const moves = [...positions.current].map(([el,top])=>({el,dy:top-el.getBoundingClientRect().top}))
    positions.current.clear()
    for (const {el,dy} of moves) {
      const parent = el.parentElement
      const shift = dy - (moves.find(m=>m.el===parent)?.dy ?? 0)
      if (shift && el.animate) el.animate([{translate:`0 ${shift}px`},{translate:'0 0'}],{duration:225,easing:'ease-out'})
    }
  },[byCount])
  const month=view.year_month
  const groups = view.envelopes.map(item => {
    const shops = (view.shops ?? []).filter(row => row.id === item.id).sort((a,b)=>shopOrder(a,b,byCount))
    return {item, shops, name:item.name, net:shops.reduce((n,r)=>n+r.net,0), count:shops.reduce((n,r)=>n+r.count,0)}
  }).filter(group=>group.shops.length).sort((a,b)=>shopOrder(a,b,byCount))
  const pattern = query.trim().toLocaleLowerCase('ru').replaceAll('ё','е')
  const merchants = (view.merchants ?? []).filter(r=>displayName(r.name).toLocaleLowerCase('ru').replaceAll('ё','е').includes(pattern)).sort((a,b)=>shopOrder(a,b,byCount))
  const flat = all && !!view.merchants
  const max = (rows:Merchant[]) => rows.length ? byCount ? rows[0].count : rows[0].net : 0
  const stats=view?.store_stats
  const changes=(view?.envelopes ?? []).map(item=>({name:item.name,amount:stats?.changes[item.id] ?? 0})).filter(row=>row.amount).sort((a,b)=>b.amount-a.amount)
  const delta=changes.reduce((sum,row)=>sum+row.amount,0)
  return <section className="surface plan-section store-report">
    <h3>Расходы по магазинам</h3>
    {!!view.merchants?.length && <div role="group" aria-label="Вид отчёта" className="sort-switch" data-count={all}>
      <button type="button" onClick={()=>setAll(false)} aria-pressed={!all}>По категориям</button>
      <button type="button" onClick={()=>setAll(true)} aria-pressed={all}>Все магазины</button>
    </div>}
    <div role="group" aria-label="Сортировка магазинов" className="sort-switch" data-count={byCount}>
      <button type="button" onClick={()=>switchOrder(false)} aria-pressed={!byCount}>По сумме</button>
      <button type="button" onClick={()=>switchOrder(true)} aria-pressed={byCount}>По частоте</button>
    </div>
    {flat && <input className="shop-search" type="search" inputMode="search" aria-label="Найти магазин" placeholder="Найти магазин" value={query} onChange={event=>setQuery(event.target.value)} />}
    <p className="funds-note">За вычетом возвратов, без целей. {flat?'Разделённый чек считается один раз.':'Разделённый чек виден в каждой своей категории.'}</p>
    {!groups.length ? <p>Нет учтённых покупок</p> : <>
      <div className="plan-row"><span>{flat ? pattern ? 'По запросу' : 'Все магазины' : 'По категориям'}{flat && <small>Покупок: {merchants.reduce((sum,r)=>sum+r.count,0)}</small>}</span><strong>{money((flat ? merchants : groups).reduce((sum,g)=>sum+g.net,0))}</strong></div>
      {!flat && <>
      {stats?.frequent && <div className="plan-row"><span>Чаще всего<small>{displayName(stats.frequent.name)}</small></span><strong>{stats.frequent.count} пок.</strong></div>}
      {stats?.largest && <div className="plan-row"><span>Максимальный чек<small>{displayName(stats.largest.name)}</small></span><strong>{money(stats.largest.amount)}</strong></div>}
      {stats && (stats.day ? <details className="history">
        <summary>К прошлому месяцу: {money(delta,true)}</summary>
        <p className="funds-note">С 1-го по {stats.day}-е число обоих месяцев</p>
        {changes.map((row,i)=><div className="plan-row" key={i}><span>{displayName(row.name)}</span><strong className={row.amount>0?'caution':'positive'}>{money(row.amount,true)}</strong></div>)}
      </details>:<p className="funds-note">Пока нет сопоставимых данных за прошлый месяц.</p>)}
      </>}
      <div ref={list} className="shop-ranking">
        {flat ? merchants.length ? merchants.map(row=><MerchantRow key={row.name} row={row} byCount={byCount} max={max(merchants)} />) : <p role="status" className="empty">Магазинов с таким названием нет.</p> :
          groups.map(({item,shops,net,count})=><details key={`${month}:${item.id}`} className="history store-group">
            <summary>{displayName(item.name)} · {byCount ? `${count} пок.` : money(net)}
              <small>{byCount ? money(net) : `Покупок: ${count}`}</small>
              <span className="chart-track"><i style={{width:`${progress(byCount?count:net,max(groups))}%`}}/></span>
            </summary>
            {shops.map(row=><MerchantRow key={row.name} row={row} byCount={byCount} max={max(shops)} />)}
          </details>)}
      </div>
    </>}
  </section>
}

function MonthlyReport({ data }: { data: ReportData }) {
  const result = data.month_result
  if (!result) return null
  const saved = result.saved_minor + result.closing_minor
  const share = result.income_minor > 0 ? new Intl.NumberFormat('ru-RU', { style: 'percent', maximumFractionDigits: 1 }).format(saved / result.income_minor) : null
  return <details className="surface plan-section">
    <summary className="report-summary">Итоги месяца<small>{shortDate(result.start)} — {shortDate(result.through)}</small></summary>
    <dl className="envelope-month-detail report-totals">
      <div><dt>Распределено доходов</dt><dd>{money(result.income_minor)}</dd></div>
      <div><dt>В копилку по планам</dt><dd>{money(result.saved_minor)}</dd></div>
      <div><dt>При закрытии месяца</dt><dd>{money(result.closing_minor)}</dd></div>
      <div><dt>Проценты на копилку</dt><dd>{money(result.interest_minor)}</dd></div>
      <div><dt>Покупки из целей</dt><dd>{money(result.goal_spent_minor)}</dd></div>
      {share && <div><dt>Отложено к доходу</dt><dd>{share}</dd></div>}
    </dl>
    <p className="funds-note">По применённым планам, без стартовых остатков. Возвраты уменьшают траты. Неиспользованный лимит ещё не экономия.</p>
    {(data.unverified_plan_count ?? 0) > 0 && <p className="caution">Есть неподтверждённые банковские переводы.</p>}
    {(['mandatory','daily','sinking_fund'] as const).map(layer => {
      const funds = layer === 'sinking_fund'
      return <table className="report-table" key={layer}>
        <thead><tr><th>{funds ? 'Фонды' : layer === 'daily' ? 'Карта' : 'Счета'}</th><th>План</th><th>{funds ? 'Внесено' : 'Траты'}</th></tr></thead>
        <tbody>{data.envelopes.filter(e => e.layer === layer && (e.is_active || e.spent_minor || e.allocated_minor)).map(item => {
          const limit = item.plan_snapshot_minor ?? item.monthly_plan_minor
          const actual = funds ? item.allocated_minor : item.spent_minor
          return <tr key={item.id}><td>{displayName(item.name)}{funds && !!item.spent_minor && <small>Траты: {money(item.spent_minor)}</small>}</td>
            <td>{money(limit)}</td><td className={!funds && actual > limit ? 'deficit' : undefined}>{money(actual)}
              {!funds && actual > limit && <small>Сверх: {money(actual - limit)}</small>}</td></tr>
        })}</tbody>
      </table>
    })}
  </details>
}

export function savingsScenario(data: PlanData, months: number, optional: boolean, goals: boolean) {
  const {monthly,missing,adjustment,balance} = simulate(data,{months,optional,goals})
  return {monthly,missing,adjustment,balance}
}

function SavingsForecast({ data }: { data: PlanData }) {
  const [optional, setOptional] = useState(false)
  const [goals, setGoals] = useState(true)
  const [term, setTerm] = useState(3)
  const periods = [3, 6, 12]
  const base = savingsScenario(data, term, false, true)
  const result = simulate(data, {months:term, optional, goals})
  const bonus = data.expected_optional_income_minor
  return <details className="savings-forecast">
    <summary>Прогноз накоплений</summary>
    <div className="forecast-panel">
      <div className="term-switch" role="group" aria-label="Срок прогноза">
        <i aria-hidden="true" style={{transform:`translateX(${periods.indexOf(term)*100}%)`}} />
        {periods.map(n=><button type="button" key={n} aria-pressed={term===n} onClick={()=>{setTerm(n);haptic('select')}}>{n} мес.</button>)}
      </div>
      <div className="forecast-answer" aria-live="polite" aria-atomic="true">
        <span>{result.balance<0?'Не хватает по плану':'В копилке через'} {result.balance<0?'':`${term} мес.`}</span>
        <strong className={result.balance<0?'deficit':'positive'} key={result.balance}>{money(Math.abs(result.balance))}</strong>
        <small key={`${term}:${optional}:${goals}`}>{money(result.monthly)} в месяц × {term}{!!result.adjustment && ` ${money(result.adjustment,true)} по графику`}{result.missing>0 ? ` − ${money(result.missing)} на цели` : ''}{result.scheduled>0 ? ` − ${money(result.scheduled)} на разовые расходы` : ''}</small>
      </div>
      {bonus>0 && <label className="scenario-toggle"><span>Доп. доход<small>{money(bonus,true)}/мес · {money(bonus*term,true)} за срок</small></span>
        <input type="checkbox" role="switch" checked={optional} onChange={event=>{setOptional(event.target.checked);haptic('select')}} />
      </label>}
      <label className="scenario-toggle"><span>Вычесть остаток по целям<small>{base.missing ? `Ещё нужно ${money(base.missing)} за этот срок` : 'Все цели на этот срок обеспечены'}</small></span>
        <input type="checkbox" role="switch" disabled={!base.missing} checked={goals} onChange={event=>{setGoals(event.target.checked);haptic('select')}} />
      </label>
      <details className="history forecast-math">
        <summary>Из чего сложилась сумма</summary>
        <dl className="envelope-month-detail">
          <div><dt>Сейчас на счёте</dt><dd>{money(data.savings_balance_minor ?? 0)}</dd></div>
          <div><dt>По плану за {term} мес.</dt><dd>{money(base.monthly*term,true)}</dd></div>
          {!!result.adjustment && <div><dt>Изменения графика</dt><dd>{money(result.adjustment,true)}</dd></div>}
          {optional && <div><dt>Доп. доход</dt><dd>{money(bonus*term,true)}</dd></div>}
          {result.missing>0 && <div><dt>На цели</dt><dd>{money(-result.missing,true)}</dd></div>}
          {result.scheduled>0 && <div><dt>Разовые расходы</dt><dd>{money(-result.scheduled,true)}</dd></div>}
        </dl>
        <p className="funds-note">Расчёт на следующие полные месяцы без процентов и новых расходов. Не меняет бюджет и не переводит деньги.</p>
      </details>
    </div>
  </details>
}

function MonthlyStructure({ bills, daily, funds, reliable, optional }: {
  bills: number; daily: number; funds: number; reliable: number; optional: number
}) {
  const total = bills + daily + funds
  const savings = reliable - total
  const segments = [
    { label: 'Счета', amount: bills, kind: 'bills' },
    { label: 'Карта', amount: daily, kind: 'daily' },
    { label: 'Фонды', amount: funds, kind: 'funds' },
  ]
  return (
    <section className="surface month-structure">
      <header className="section-head">
        <h3>План месяца</h3>
        <small className="month-income"><span>Доход {money(reliable)}</span>
          {optional > 0 && <span>+ {money(optional)} доп.</span>}</small>
      </header>
      <div className="month-metrics">
        <div><p>Бюджет</p><strong>{money(total)}</strong></div>
        <div><p>Остаток по плану</p><strong className={savings < 0 ? 'deficit' : 'positive'}>{money(savings)}</strong></div>
      </div>
      <div className="budget-segments" aria-hidden="true">
        {[...segments, { amount: savings, kind: 'savings' }].filter(({ amount }) => amount > 0)
          .map(({ kind, amount }) => <span key={kind} data-kind={kind} style={{ flexGrow: amount }} />)}
      </div>
      <dl className="budget-legend">
        {segments.map(({ kind, label, amount }) => (
          <div key={kind}><dt><span data-kind={kind} />{label}</dt><dd>{money(amount)}</dd></div>
        ))}
      </dl>
    </section>
  )
}

const symbols: Record<string,string> = {
  groceries: 'M2 4h3l3 12h11l3-9H6M10 20h.1m7 0h.1',
  cafes: 'M3 9h14v6a5 5 0 0 1-5 5H8a5 5 0 0 1-5-5ZM17 10h2a3 3 0 0 1 0 6h-2M7 3v3m5-3v3',
  lunch: 'M4 3v6a3 3 0 0 0 6 0V3M7 3v18M19 3q-6 2-5 12h5m0-12v18',
  household:'M2 11 12 3l10 8M5 10v11h5v-6h4v6h5V10', leisure:'M3 6h18v4a2 2 0 0 0 0 4v4H3v-4a2 2 0 0 0 0-4ZM15 7v2m0 3v1m0 3v1',
  taxi_carshare:'M3 18v-6l3-7h12l3 7v6H3Zm0-7h18M6 15h2m8 0h2M5 18v2m14-2v2',
  travel:'M3 12 21 3l-7 18-3-7-8-2Zm8 2L21 3', tech_big:'M4 5h16v12H4zM2 20h20',
  pharmacy:'M9 3h6v6h6v6h-6v6H9v-6H3V9h6Z', clothes_care:'M8 3q4 6 8 0l6 4-3 5-2-1v10H7V11l-2 1-3-5Z',
  barbershop:'M9 7a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm0 10a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM8 9l13 11M8 15 21 4',
  gifts_flowers:'M4 10h16v11H4zM3 6h18v4H3zM12 6v15M12 6C1 6 7-3 12 6c5-9 11 0 0 0Z',
}
function CategoryIcon({slug}:{slug:string}) {
  return <svg className="category-icon" aria-hidden="true" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.8" fill="none" strokeLinecap="round" strokeLinejoin="round">
    <path d={symbols[slug==='taxi_card_legacy'?'taxi_carshare':slug] ?? 'M3 6h18v13H3zM3 7l9 7 9-7'} />
  </svg>
}

function SavingsLine({ data }: { data: PlanData }) {
  const values = data.savings_curve
  if (!values || values.length < 2 || !data.month_result) return null
  const min = Math.min(...values), span = Math.max(...values)-min
  const points = values.map((n,i)=>`${i*300/(values.length-1)},${span ? 48-42*(n-min)/span : 26}`).join(' ')
  return <figure className="savings-line">
    <figcaption>Изменение с {shortDate(data.month_result.start)} <strong>{money(values[values.length-1]-values[0],true)}</strong></figcaption>
    <svg viewBox="0 0 300 54" preserveAspectRatio="none" aria-hidden="true">
      <polygon points={`0,54 ${points} 300,54`} fill="currentColor" opacity=".1"/>
      <polyline points={points} fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinejoin="round"/>
    </svg><small>Остаток по дням · расчёт по операциям счёта</small>
  </figure>
}

function DailyTile({ item, period, open }: { item: Envelope; period: EnvelopePeriod; open: () => void }) {
  const name = shortDailyNames[item.slug] ?? (displayName(item.name) || 'Конверт')
  const weekEnd = item.week_end_date ?? period.week_end_date
  const untilIncome = item.allocated_minor < (item.plan_snapshot_minor ?? item.monthly_plan_minor) ? incomeBeforeMonthEnd(period) : null
  const weekly = item.weekly_remaining_minor
  const weeklyTile = weekly != null
  const remaining = spendable(item)
  const unfunded = weeklyTile && !item.allocated_minor && weekly > 0 && remaining === 0
  const limit = weeklyTile ? item.weekly_budget_minor ?? 0
    : item.allocated_minor > 0 ? item.allocated_minor : item.monthly_plan_minor
  const percent = progress(remaining, limit)
  const tone = !item.is_active ? 'off' : pace(item,period)?.tone ?? (remaining <= 0 ? 'empty' : percent <= 25 ? 'low' : 'normal')
  const date = weeklyTile
    ? `${weekday.format(new Date(`${weekEnd}T00:00:00Z`))} ${shortDate(weekEnd)}`
    : shortDate(untilIncome ?? period.month_end_date)
  const footer = weeklyTile
    ? untilIncome ? `До ${shortDate(untilIncome)}` : 'На весь месяц'
    : 'Мес. план'

  return (
    <button className="envelope-tile daily-tile" data-pace={tone} type="button" onClick={open}>
      <span className="plan-name"><CategoryIcon slug={item.slug}/>{name}</span>
      <strong className={remaining < 0 ? 'tile-amount deficit' : 'tile-amount'}>
        {money(remaining, false, remaining <= -50 || remaining >= 0)}
      </strong>
      {item.is_active ? <>
        <small className="tile-period">{unfunded ? 'Не выделено' : `до ${date}`}
          {!weeklyTile && untilIncome && <> из {money(item.allocated_minor, false, true)}</>}
        </small>
        <div className="daily-progress" data-tone={tone}>
          <ProgressBar value={percent} label={`Остаток · ${name}`} />
        </div>
        <span className="ratio">{Math.round(percent)}%</span>
        <small className="tile-plan">
          {footer}:{' '}
          <span className="money">{money(weeklyTile ? dailyAvailable(item) : (item.plan_snapshot_minor ?? item.monthly_plan_minor), false, true)}</span>
        </small>
      </> : <small>Выключено</small>}
    </button>
  )
}

function SectionTitle({ title, account }: { title: string; account: string }) {
  return <div className="panel-title"><h3>{title}</h3><span className="account-badge">{account}</span></div>
}



export function fundRemaining(item: Envelope) {
  if (!item.is_active) return 0
  const left = (item.plan_snapshot_minor ?? item.monthly_plan_minor) - item.allocated_minor
  return Math.max(0, Math.min(left, item.fund_limit_minor == null ? left : item.fund_limit_minor - item.available_minor))
}

function FundStatus({ item }: { item: Envelope }) {
  if (!item.is_active) return <small>Выключено</small>
  const left = fundRemaining(item)
  if (item.fund_limit_minor != null && item.available_minor >= item.fund_limit_minor) return <small>Предел достигнут</small>
  if (left > 0) return <small>Ещё в этом месяце: <span className="money">{money(left)}</span></small>
  return <small>{item.monthly_plan_minor ? 'Взнос за месяц внесён' : 'Взносы на паузе'}</small>
}

function GiftEstimate({ amount, cap, balance }: { amount: number; cap: number | null; balance: number }) {
  const [holiday, setHoliday] = useState('20000')
  const [other, setOther] = useState('16000')
  let target: number | null = null
  let annual: number | null = null
  try {
    target = toMinor(holiday, true)
    const total = target + toMinor(other, true)
    if (Number.isSafeInteger(total)) annual = total
  } catch { annual = null }
  const year = amount * 12
  const forecast = balance + Math.max(0, Math.min(year, cap == null ? year : cap - balance))
  return <details className="gift-estimate">
    <summary>Сколько нужно на подарки за год?</summary>
    <p>Пример на следующие 12 полных месяцев. Замените суммы своими, они не сохраняются.</p>
    <Field label="Новый год, ₽"><input inputMode="decimal" value={holiday} onChange={e => setHoliday(e.target.value)} /></Field>
    <Field label="Дни рождения и другие праздники за год, ₽"><input inputMode="decimal" value={other} onChange={e => setOther(e.target.value)} /></Field>
    {annual == null ? <p role="alert">Введите обе суммы, можно 0.</p> : <div aria-live="polite">
      <dl className="envelope-month-detail">
        <div><dt>Расходы за год</dt><dd>{money(annual)}</dd></div>
        <div><dt>Нужно в среднем в месяц</dt><dd>{money(Math.ceil(annual / 12))}</dd></div>
        <div><dt>Взносы за год до ограничения</dt><dd>{money(year)}</dd></div>
        <div><dt>Остаток через год без трат</dt><dd>{money(forecast)}</dd></div>
      </dl>
      {year < annual && <p className="caution">По взносам не хватает {money(annual - year)} в год.</p>}
      {cap != null && target != null && target > cap && <p className="caution">Предел ниже суммы на Новый год на {money(target - cap)}.</p>}
      <p>Взносы зависят от дохода. При достижении предела они приостанавливаются до новых трат.</p>
    </div>}
  </details>
}

function EnvelopeTiles({ items, open, period }: {
  items: Envelope[]; open: (item: Envelope) => void; period: EnvelopePeriod
}) {
  return <div className="tile-grid">{items.map((item) => {
    if (item.layer === 'daily') return <DailyTile key={item.id} item={item} period={period} open={() => open(item)} />
    const name = displayName(item.name) || 'Конверт'
    return (
      <button className="envelope-tile fund-tile" type="button" key={item.id} onClick={() => open(item)}>
        <span className="plan-name"><CategoryIcon slug={item.slug}/>{name}</span>
        <strong className="tile-amount">{money(item.available_minor)}</strong>
        {item.fund_limit_minor != null && <ProgressBar value={progress(item.available_minor, item.fund_limit_minor)} label={`Предел накоплений · ${name}`} />}
        <small className="money">{money(item.monthly_plan_minor)}/мес</small>
        {item.fund_limit_minor != null &&
          <small>Предел: <span className="money">{money(item.fund_limit_minor)}</span> · {Math.round(progress(item.available_minor,item.fund_limit_minor))}%</small>}
        {item.is_active && item.available_minor < 0 && <small>Дефицит · нажать, чтобы покрыть</small>}
        {item.layer === 'sinking_fund' ? <FundStatus item={item} /> : !item.is_active && <small>Выключено</small>}
      </button>
    )
  })}</div>
}

function BillReserve({ envelope, nextIncome }: { envelope: Envelope; nextIncome: string | null }) {
  const { available_minor: available, spent_minor: spent } = envelope
  const plan = envelope.plan_snapshot_minor ?? envelope.monthly_plan_minor
  if (!envelope.is_active) return <small>Выключен</small>
  if (plan > 0 && spent >= plan) {
    return available < 0
      ? <small className="bill-reserve"><span className="positive">Оплачено</span>{' · '}
        <span className="money">{nextIncome ? `резерв восполнится ${shortDate(nextIncome)}` : 'восполнится с дохода'}</span>
      </small>
      : <small className="bill-reserve positive">Оплачено</small>
  }
  if (spent > 0) return <small className={available >= plan - spent ? 'bill-reserve positive' : 'bill-reserve'}>
    <span className="money">Оплачено {money(spent, false, true).replace(/ ₽$/, '')}</span>{' · '}
    <span className="money">в резерве {money(Math.max(0, available), false, true)}</span>
  </small>
  if (available > 0 && available >= plan - spent) return <small className="bill-reserve positive">Отложено</small>
  if (available > 0) return <small className="bill-reserve">
    <span className="money">В резерве {money(available, false, true)}</span>{' · '}
    <span className="money">остаток с дохода</span>
  </small>
  return <small className="bill-reserve">Ждёт дохода</small>
}

function billContext(envelope: Envelope, nextIncome: string | null) {
  if (!envelope.is_active) return 'Выключен'
  if (envelope.service_reserve_minor != null) return 'Один конверт для подписок и годовых сервисов. Остаток переносится на следующий месяц.'
  const { available_minor: available, spent_minor: spent } = envelope
  const plan = envelope.plan_snapshot_minor ?? envelope.monthly_plan_minor
  if (plan > 0 && spent >= plan) {
    return available < 0
      ? `Оплачено ${money(spent)} без резерва — сумма автоматически восполнится с дохода${nextIncome ? ` ${shortDate(nextIncome)}` : ''}. Делать ничего не нужно.`
      : `Оплачено ${money(spent)}.`
  }
  if (spent > 0) {
    const reserve = available > 0 ? ` · ещё ${money(available)} в резерве` : ''
    const missing = available < plan - spent ? ' · остаток с дохода' : ''
    return `Оплачено ${money(spent)}${reserve}${missing}.`
  }
  if (available > 0 && available >= plan) return `Отложено ${money(available)} из ${money(plan)} — готово к оплате.`
  if (available > 0) return `Отложено ${money(available)} из ${money(plan)} · остаток с дохода.`
  return 'Ждёт дохода'
}

function AccountRow({ account, netReimbursement = 0, ignored = false, reconcile, settle, busy = false, canAllocate = false }: {
  account: Account; netReimbursement?: number; ignored?: boolean; busy?: boolean; canAllocate?: boolean
  reconcile?: (mode: ReconciliationMode) => void
  settle?: () => void
}) {
  const check = account.balance_audit
  const balancedZero = check?.status === 'balanced' && check.bank_minor === 0 && check.budget_minor === 0
  const components = check?.components_minor
  const card = account.bindings.some(({ role }) => role === 'daily_card')
  const reimbursement = components?.reimbursement ?? (card ? -netReimbursement : netReimbursement)
  const reconciliation = check?.status === 'reimbursement_pending' && reimbursement !== 0
  const reimbursementSource = reconciliation && reimbursement > 0
  const destination = card ? 'на счёт расходов' : 'на карту'
  const title = displayName(account.title) || 'Счёт'
  const titleParts = title.toLowerCase().split(/\s*[+·]\s*/)
  const roleLabels = ignored ? [] : account.bindings.map(({ role }) => roles[role])
    .filter((role) => !titleParts.includes(role.toLowerCase()))
  const subtitle = [displayName(account.institution), ...roleLabels]
    .filter((part) => part && !titleParts.includes(part.toLowerCase())).join(' · ')
  const breakdown = account.breakdown ?? accountBudgetLabels.flatMap(([key, label]) => {
    const amount = components?.[key]
    return amount == null ? [] : [{ label, amount_minor: amount, detail: null }]
  })
  const hideZeros = balancedZero || breakdown.some(({ amount_minor }) => amount_minor !== 0)
  const visibleBreakdown = breakdown.filter(({ amount_minor }) => !hideZeros || amount_minor !== 0)
  const excess = check?.status === 'discrepancy' && check.difference_minor > 0
  const shortfall = check?.status === 'discrepancy' && check.difference_minor < 0
  const paired = check?.mirror_discrepancy
  const mirrorCardExcess = excess && card && paired
  return (
    <div className="plan-row account-row" data-compact={balancedZero} data-audit={check?.status}>
      <div className="account-heading">
        <span>{title}{subtitle && <small>{subtitle}</small>}</span>
        <strong className={balancedZero ? 'account-check-inline' : undefined}>
          {balancedZero ? '✓ Сходится · 0 ₽' : money(account.current_balance_minor)}
        </strong>
      </div>
      {reconciliation && <div className="account-check transfer-state" data-status="reimbursement_pending" data-reimbursement-action={reimbursementSource}>
        <span className="account-reimbursement-title">
          <svg aria-hidden="true" width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
            <path d={reimbursementSource ? 'M4 16 16 4M6 4h10v10' : 'M16 4 4 16M14 16H4V6'} />
          </svg>
          {reimbursementSource ? `Вернуть ${destination}` : 'Ожидается возврат'}
          <strong className="money">{money(Math.abs(reimbursement))}</strong>
        </span>
        <small className="account-hint">{reimbursementSource
          ? 'Если перевод уже сделан, дождитесь синхронизации.'
          : card ? 'Со счёта расходов. Это не новый доход.' : 'С повседневной карты. Это не новый доход.'}</small>
        {reimbursementSource && settle && <button className="quiet" type="button" disabled={busy} onClick={settle}>Отметить возврат</button>}
      </div>}
      {check && !balancedZero && !reconciliation && <div className="account-check" data-status={check.status}
        data-difference={excess ? 'excess' : shortfall ? 'shortfall' : undefined}>
        <span>
          {check.status === 'balanced' ? '✓ Сходится с бюджетом' :
            check.status === 'pending_review' ? 'Разберите операции для сверки' :
              mirrorCardExcess ? <>Проверьте перевод на карту · <span className="money">{money(check.difference_minor)}</span></> :
              excess && card ? <>На карте лишние <span className="money">{money(check.difference_minor)}</span> сверх конвертов</> :
              excess || shortfall
                ? <>В банке на <span className="money">{money(Math.abs(check.difference_minor))}</span> {excess ? 'больше' : 'меньше'}, чем в бюджете</>
                : 'Сверка счетов'}
        </span>
        {check.bank_minor !== check.budget_minor &&
          (Math.abs(check.difference_minor) > 100 || !['balanced', 'reimbursement_pending'].includes(check.status)) &&
          <small>В банке <span className="money">{money(check.bank_minor)}</span> · по бюджету <span className="money">{money(check.budget_minor)}</span></small>}
        {check.hint && <small className="account-hint">{check.hint}</small>}
        {Boolean(check.related_operations?.length) && <small className="account-hint">Совпадают по сумме: {check.related_operations?.join(', ')}. Проверьте в боте.</small>}
        {paired && settle && <div className="reconcile-actions"><button className="quiet" type="button" disabled={busy} onClick={settle}>Отметить возврат</button></div>}
        {reconcile && !paired && (excess || shortfall) && <div className="reconcile-actions">
          {excess && card ? <>
            {canAllocate && !mirrorCardExcess && <button className="quiet" type="button" disabled={busy} onClick={() => reconcile('allocate_envelope')}>Добавить в конверт</button>}
            <button className="quiet" type="button" disabled={busy} onClick={() => reconcile('adjust_buffer')}>Оставить буфером</button>
          </> : <button className="quiet" type="button" disabled={busy} onClick={() => reconcile('adjust_buffer')}>Выровнять сверку</button>}
        </div>}
      </div>}
      {visibleBreakdown.length > 0 && <details open={check?.status!=='balanced'} className="history account-parts"><summary>Из чего состоит баланс</summary><ul className="account-budget" aria-label="Состав бюджетного остатка">
        {visibleBreakdown.map(({ label, amount_minor, detail }) => <li key={label}>
          <span>{displayName(label)}</span><strong>{money(amount_minor)}</strong>
          {detail && <small>{displayName(detail)}</small>}
        </li>)}
      </ul></details>}
    </div>
  )
}

export function Plan({ data, refresh, tab, setTab, timeline, stale }: {
  timeline?: TimelineData; stale?: boolean
  data: PlanData; refresh: (synced?: boolean) => Promise<void>; tab: PlanTab; setTab: (tab: PlanTab) => void
}) {
  const { selection: editor, open: setEditor, sheet } = useSheetSelection<Editor>(data.budget_version)
  const preliminary = stale || Boolean(data.unverified_plan_count) || data.accounts.some(a=>a.balance_audit?.status==='discrepancy')
  const sync = useAction()
  const reconcile = useAction()
  const lastReconciliation = useRef<{ signature: string; key: string } | undefined>(undefined)
  const [syncResult, setSyncResult] = useState<string>()
  const [reconciliationResult, setReconciliationResult] = useState<string>()
  useEffect(() => {
    if (!reconciliationResult) return
    const timer = window.setTimeout(() => setReconciliationResult(undefined), 4500)
    return () => window.clearTimeout(timer)
  }, [reconciliationResult])
  const syncBalances = () => void sync.run(async () => {
    setSyncResult(undefined)
    const result = await request<{ synced: boolean }>('/plan/sync', 'POST').catch(() => null)
    await refresh(result?.synced ?? false)
    if (result?.synced) setSyncResult('Остатки обновлены и сверены.')
  })
  const refreshAndClose = async () => {
    await refresh()
    sheet.close()
  }
  const funds = data.envelopes.filter(({ layer }) => layer === 'sinking_fund')
  const fundsBalance = funds.reduce((sum, item) => sum + item.available_minor, 0)
  const daily = data.envelopes.filter(({ layer }) => layer === 'daily')
  const dailyBalance = daily.reduce((sum, item) => sum + dailyAvailable(item), 0)
  const activeDaily = daily.filter(({ is_active }) => is_active)
  const nextIncome = incomeBeforeMonthEnd(data)
  const partialDaily = nextIncome && activeDaily.some(item=>item.allocated_minor < (item.plan_snapshot_minor ?? item.monthly_plan_minor))
  const due = (item:Envelope) => paymentDay(item, data.year_month, timeline)
  const bills = data.envelopes.filter(({ layer }) => layer === 'mandatory')
    .sort((left, right) => (due(left) ?? '9999').localeCompare(due(right) ?? '9999') || left.id - right.id)
  const total = monthlyTotal(data.envelopes)
  const reliableIncome = data.expected_reliable_income_minor
  const activeGoals = data.goals.filter(({ status }) => status === 'active' || status === 'funded')
  const names = new Map(data.envelopes.map(({ id, name }) => [id, displayName(name) || 'Конверт']))
  const working = data.accounts.filter((account) => account.is_active !== false && !account.is_archived &&
    account.bindings.some(({ role }) => role !== 'ignored'))
  const primary = working.filter((account) => account.balance_audit?.status === 'discrepancy' || account.current_balance_minor !== 0 ||
    account.bindings.some(({ role, is_primary }) => role !== 'ignored' && is_primary))
  primary.sort((a,b)=> Number(b.balance_audit?.status==='discrepancy')-Number(a.balance_audit?.status==='discrepancy'))
  const accountTitle = (role: Role) => displayName(working.find((account) =>
    account.bindings.some((binding) => binding.is_primary && binding.role === role))?.title) || 'Счёт расходов'
  const extra = working.filter((account) => !primary.includes(account))
  const ignored = data.accounts.filter((account) => !working.includes(account) && !account.is_archived && account.current_balance_minor !== 0)
  const rules = data.merchant_rules.filter(({ is_active }) => is_active)
  const openEnvelope = (item: Envelope) => setEditor({ kind: 'envelope', item })
  const reconcileBalance = (account: Account, mode: ReconciliationMode, envelope?: Envelope) => {
    void reconcile.run(async () => {
      setReconciliationResult(undefined)
      const signature = JSON.stringify([account.id, mode, envelope?.id, account.balance_audit?.difference_minor])
      if (lastReconciliation.current?.signature !== signature) {
        lastReconciliation.current = { signature, key: crypto.randomUUID() }
      }
      const result = await request<PlanData & { reconciliation_amount_minor?: number }>(
        `/plan/accounts/${account.id}/reconcile`, 'POST',
        { mode, ...(envelope ? { envelope_id: envelope.id } : {}) },
        { idempotencyKey: lastReconciliation.current.key, budgetVersion: editor ? sheet.budgetVersion : data.budget_version },
      )
      const amount = result.reconciliation_amount_minor
      const name = envelope && (shortDailyNames[envelope.slug] ?? (displayName(envelope.name) || 'Конверт'))
      await refreshAndClose()
      lastReconciliation.current = undefined
      setReconciliationResult(name && amount ? `${money(amount, true)} добавлено в «${name}»` : 'Сверка выровнена')
    })
  }
  const openReconciliation = (account: Account, mode: ReconciliationMode) => {
    if (mode === 'allocate_envelope' || (account.balance_audit?.difference_minor ?? 0) < 0) {
      setEditor({ kind: 'reconcile', account, mode })
    } else {
      reconcileBalance(account, mode)
    }
  }
  const renderWorkingAccount = (account: Account) => <AccountRow key={account.id}
    account={account} netReimbursement={data.net_reimbursement_minor} busy={reconcile.busy || sync.busy} canAllocate={activeDaily.length > 0}
    settle={data.reimbursement_transfers.length > 0 ? () => setEditor({ kind: 'settle' }) : undefined}
    reconcile={data.balance_review_count === 0 ? (mode) => openReconciliation(account, mode) : undefined} />
  return (
    <>
      {(tab === 'budget' || tab === 'bills') && <nav aria-label="Разделы бюджета" className="plan-tabs">
        <button type="button" aria-pressed={tab === 'budget'} onClick={() => setTab('budget')}>Конверты</button>
        <button type="button" aria-pressed={tab === 'bills'} onClick={() => setTab('bills')}>Платежи по датам</button>
      </nav>}
      <div key={tab} className="tab-content">
        {tab === 'budget' && <>
          <section className="surface plan-section everyday">
            <header className="section-head panel-head">
              <SectionTitle title="Повседневные конверты" account="Повседневная карта" />
              <p className="section-total">{money(dailyBalance, false, true)}<br /><small>из {money(monthlyTotal(daily), false, true)}/мес</small></p>
            </header>
            <EnvelopeTiles items={daily} open={openEnvelope} period={data} />
            {partialDaily && <p className="funds-note">Не все конверты пополнены полностью. Ближайший доход — <span className="money">{shortDate(nextIncome)}</span>.</p>}
          </section>

          <SpendingGuide data={data} timeline={timeline} stale={stale} compact />
          <MonthlyStructure bills={monthlyTotal(bills)} daily={monthlyTotal(daily)} funds={monthlyTotal(funds)}
            reliable={reliableIncome} optional={data.expected_optional_income_minor} />
          <details className="surface plan-section all-limits">
            <summary>Все лимиты на месяц<strong>{money(total)}</strong></summary>
            <p className="funds-note">Нажмите на категорию, чтобы изменить сумму в месяц.</p>
            {([['Обязательные платежи', bills, 'bills'], ['Повседневные расходы', daily, 'daily'], ['Накопительные фонды', funds, 'funds']] as const).map(([label, items, kind]) => {
              const enabled = items.filter(item => item.is_active)
              if (!enabled.length) return null
              return <section className="limit-group" key={kind} data-kind={kind} aria-labelledby={`group-${kind}`}>
                <header><h4 id={`group-${kind}`}>{label}</h4><strong>{money(monthlyTotal(enabled))}</strong></header>
                {enabled.map(item => <button type="button" className="plan-row" key={item.id} onClick={() => openEnvelope(item)}>
                  <span>{displayName(item.name)}</span><strong>{money(item.period_override_minor ?? item.monthly_plan_minor)}</strong><Chevron direction="right"/>
                </button>)}
              </section>
            })}
          </details>
        </>}
        {tab === 'reports' && <Reports key={data.year_month} data={data} stale={preliminary} />}
        {tab === 'funds' && <>
          {data.savings_balance_minor != null && <section className="surface plan-section savings-card">
            <header className="section-head panel-head">
              <SectionTitle title="Общая копилка" account={accountTitle('savings')} />
              <strong className="money">{money(data.savings_balance_minor)}</strong>
            </header>
            <p className="funds-note">На счёте сбережений, без фондов и целей.</p>
            <SavingsLine data={data} />
            <SavingsTarget data={data} />
            <SavingsForecast data={data} />
            <ScenarioButton data={data} stale={preliminary || Boolean(data.month_result?.pending_count || data.month_result?.proposed_count)} />
          </section>}
          <section className="surface plan-section">
            <header className="section-head panel-head">
              <SectionTitle title="Разовые цели" account={accountTitle('sinking_funds')} />
              <button className="quiet" type="button" onClick={() => setEditor({ kind: 'goal' })}>Добавить</button>
            </header>
            {activeGoals.length === 0 && <p className="empty">Разовых целей пока нет.</p>}
            {activeGoals.map((goal) => (
              <div className="plan-row fund-row" key={goal.id}>
                <button type="button" className="wide-action goal-action" onClick={() => setEditor({ kind: 'goal', item: goal })}>
                  <span className="goal-head">
                    <span>
                      <span className="plan-name">{displayName(goal.name) || 'Цель'}</span>
                      {goal.funded_minor < goal.target_amount_minor &&
                        <small>К {goalDate(goal)} · осталось <span className="money">{money(goal.target_amount_minor - goal.funded_minor)}</span></small>}
                    </span>
                    <span className="goal-amount"><strong>{money(goal.funded_minor)}</strong> / <strong>{money(goal.target_amount_minor)}</strong></span>
                  </span>
                  {goal.refunded_minor > 0
                    ? <small className="goal-net"><span>Осталось <span className="money">{money(goal.funded_minor - goal.spent_minor)}</span></span>
                      <span>Ваши траты <span className="money">{money(goal.spent_minor)}</span></span></small>
                    : goal.spent_minor === 0 && goal.funded_minor >= goal.target_amount_minor
                    ? <small className="goal-breakdown">Собрано к {goalDate(goal)} · в резерве</small>
                    : goal.spent_minor > 0 && <small className="goal-breakdown">Потрачено <span className="money">{money(goal.spent_minor)}</span> · резерв <span className="money">{money(Math.max(0, goal.funded_minor - goal.spent_minor))}</span></small>}
                </button>
                <ProgressBar value={progress(goal.funded_minor, goal.target_amount_minor)} label={`Цель · ${displayName(goal.name) || 'Накопление'}`} />
              </div>
            ))}
          </section>

          <section className="surface plan-section">
            <header className="section-head panel-head">
              <SectionTitle title="Накопительные фонды" account={accountTitle('sinking_funds')} />
              <p className="section-total">Накоплено {money(fundsBalance)}<br />{money(monthlyTotal(funds))}/мес</p>
            </header>
            {funds.some(({ is_active }) => is_active) && fundsBalance === 0 && <p className="funds-note">
              Сейчас 0 ₽ — пополнятся {data.next_income_date
                ? <>с дохода <span className="money">{shortDate(data.next_income_date)}</span></>
                : 'с ближайшего дохода'} после счетов и целей.
            </p>}
            <p className="funds-note">До плана этого месяца: {money(funds.reduce((sum, item) => sum + fundRemaining(item), 0))} с учётом пределов.</p>
            <EnvelopeTiles items={funds} open={openEnvelope} period={data} />
            <button type="button" className="quiet standalone" onClick={() => setEditor({kind: 'fund'})}>Создать фонд</button>
            {data.fund_history.length > 0 && (
              <details className="history">
                <summary>История фондов</summary>
                <ul>
                  {data.fund_history.map((entry) => (
                    <li className="plan-row" key={entry.id}>
                      <span>{names.get(entry.envelope_id) ?? 'Фонд'}
                        <small>{[entry.date && shortDate(entry.date),
                          entry.goal_transfer ? (entry.amount_minor < 0 ? 'Перенос в цель' : 'Возврат из цели') : ['adjustment', 'reversal'].includes(entry.entry_type) ? 'Корректировка' : historyLabels[entry.effect],
                        ].filter(Boolean).join(' · ')}</small>
                      </span>
                      <strong>{money(entry.amount_minor, true)}</strong>
                    </li>
                  ))}
                </ul>
              </details>
            )}
          </section>
        </>}

        {tab === 'bills' && <section className="surface plan-section">
            <header className="section-head panel-head">
              <SectionTitle title="Обязательные платежи" account={accountTitle('gateway')} />
              <p className="section-total">{money(monthlyTotal(bills))}/мес</p>
            </header>
            {bills.map((envelope) => (
              <div className="plan-row" key={envelope.id}>
                <button type="button" className="wide-action bill-row" onClick={() => openEnvelope(envelope)} data-inactive={!envelope.is_active}>
                  <span className="bill-day">{due(envelope) ? (due(envelope)!.startsWith(data.year_month) ? `${Number(due(envelope)!.slice(-2))}-го` : shortDate(due(envelope)!)) : '—'}</span>
                  <span className="plan-name">{names.get(envelope.id)}</span>
                  <strong>{money(envelope.plan_snapshot_minor ?? envelope.monthly_plan_minor)}</strong>
                  <BillReserve envelope={envelope} nextIncome={data.next_income_date} />
                </button>
              </div>
            ))}
        </section>}

        {tab === 'accounts' && <>
          <section className="surface plan-section">
            <header className="section-head panel-head">
              <h3>Счета</h3>
              <div className="account-actions">
                <button className="quiet" type="button" disabled={sync.busy || reconcile.busy} onClick={syncBalances}>
                  {sync.busy ? 'Обновляю…' : 'Обновить'}
                </button>
              </div>
            </header>
            {(syncResult || sync.error || reconciliationResult || reconcile.error || (data.unverified_plan_count ?? 0) > 0) && <div className="account-sync">
              {syncResult && <small role="status">{syncResult}</small>}
              <Problem error={sync.error} />
              {reconciliationResult && <small className="reconcile-toast" role="status">{reconciliationResult}</small>}
              {editor?.kind !== 'reconcile' && <Problem error={reconcile.error} />}
              {(data.unverified_plan_count ?? 0) > 0 &&
                <small>Планов с неподтверждёнными переводами · {data.unverified_plan_count}</small>}
            </div>}
            {data.reimbursement_transfers.length > 0 && !primary.some(account => {
              const audit = account.balance_audit
              const card = account.bindings.some(binding => binding.role === 'daily_card')
              const amount = audit?.components_minor?.reimbursement ?? (card ? -data.net_reimbursement_minor : data.net_reimbursement_minor)
              return audit?.mirror_discrepancy || (audit?.status === 'reimbursement_pending' && amount > 0)
            }) && <button type="button" className="quiet standalone transfer-match" disabled={sync.busy || reconcile.busy} onClick={()=>setEditor({kind:'settle'})}>Отметить возврат</button>}
            {primary.map(renderWorkingAccount)}
            {extra.length > 0 && <details className="history">
              <summary>Дополнительные счета ({extra.length})</summary>
              {extra.map(renderWorkingAccount)}
            </details>}
            {ignored.length > 0 && <details className="history">
              <summary>Игнорируемые счета ({ignored.length})</summary>
              {ignored.map((account) => <AccountRow account={account} ignored key={account.id} />)}
            </details>}
          </section>

          <details className="surface plan-section history rule-list">
            <summary>Настройки счетов</summary>
            <button className="quiet standalone" type="button" onClick={() => setEditor({ kind: 'bindings' })}>Роли счетов</button>
          </details>
          <details className="surface plan-section history rule-list">
            <summary>Правила классификации ({rules.length})</summary>
            {rules.length === 0 && <p className="empty">Сохранённых правил пока нет.</p>}
            {rules.map((rule) => (
              <div className="plan-row" key={rule.id}>
                <button className="wide-action" type="button" onClick={() => setEditor({ kind: 'rule', item: rule })}>
                  <span>{displayName(rule.pattern) || 'Правило'}<small>{names.get(rule.target_envelope_id ?? -1)}</small></span>
                  <small className={rule.auto_approve ? 'positive' : undefined}>{rule.auto_approve ? 'Авто' : 'Спрашивать'}</small>
                </button>
              </div>
            ))}
          </details>
        </>}
      </div>

      {editor?.kind === 'envelope' && <EnvelopeForm item={editor.item} month={data.year_month} data={data}
        total={editor.item.period_override_minor != null ? monthlyTotal(data.envelopes,true) : total} reliableIncome={reliableIncome} nextIncome={data.next_income_date} sheet={sheet} refresh={refreshAndClose}
        cover={['daily', 'sinking_fund'].includes(editor.item.layer) && editor.item.is_active && editor.item.available_minor < 0
          ? () => setEditor({ kind: 'reallocate', item: editor.item }) : undefined} />}
      {editor?.kind === 'reallocate' && <ReallocateForm data={data} item={editor.item} sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'fund' && <FundForm sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'goal' && <GoalForm funds={funds} item={editor.item} month={data.year_month} sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'rule' && <RuleForm item={editor.item} sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'settle' && <SettleForm data={data} sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'bindings' && <BindingsForm accounts={data.accounts} sheet={sheet} refresh={refreshAndClose} />}
      {editor?.kind === 'reconcile' && <ReconciliationSheet
        amount={Math.abs(editor.account.balance_audit?.difference_minor ?? 0)}
        envelopes={activeDaily} mode={editor.mode} sheet={sheet} busy={reconcile.busy} error={reconcile.error}
        submit={(envelope) => reconcileBalance(editor.account, editor.mode, envelope)} />}
    </>
  )
}

interface EditorProps {
  sheet: SheetControls
  refresh: () => Promise<void>
}

function ReconciliationSheet({ amount, envelopes, mode, sheet, busy, error, submit }: {
  amount: number; envelopes: Envelope[]; mode: ReconciliationMode; sheet: SheetControls;
  busy: boolean; error?: string; submit: (envelope?: Envelope) => void
}) {
  const allocate = mode === 'allocate_envelope'
  return <Sheet title={allocate ? 'Добавить в конверт' : 'Выровнять сверку'}
    {...sheet} close={() => { if (!busy) sheet.close() }}>
    {allocate ? <>
      <p className="funds-note">К распределению <span className="money">{money(amount)}</span></p>
      {envelopes.map((item) => <button className="quiet reconcile-option" type="button" key={item.id}
        disabled={busy} onClick={() => submit(item)}>
        {shortDailyNames[item.slug] ?? (displayName(item.name) || 'Конверт')}
      </button>)}
    </> : <>
      <p>В банке на <span className="money">{money(amount)}</span> меньше. Учесть разницу в остатке счёта?</p>
      <button className="primary" type="button" disabled={busy} onClick={() => submit()}>Подтвердить</button>
    </>}
    <Problem error={error} />
  </Sheet>
}

function limitText(minor: number) {
  return money(minor).replace(/ ₽$/, '')
}

function EnvelopeForm({ item, data, month, total, reliableIncome, nextIncome, sheet, refresh, cover }: EditorProps & {
  item: Envelope; data: PlanData; month: string; total: number; reliableIncome: number; nextIncome: string | null; cover?: () => void
}) {
  const actions = useAction()
  const cursor = useRef<{ input:HTMLInputElement; digits:number } | null>(null)
  useLayoutEffect(()=>{
    const request = cursor.current
    cursor.current = null
    if (!request || document.activeElement!==request.input) return
    const {input, digits}=request
    let pos=0, n=0
    while (pos<input.value.length && n<digits) if (input.value[pos++]!==' ') n++
    input.setSelectionRange(pos,pos)
  })
  const [amount, setAmount] = useState(() => limitText(item.monthly_plan_minor))
  const [active, setActive] = useState(item.is_active)
  const rate = item.layer==='daily' ? pace(item,data) : null
  const history=data.fund_history.filter(entry=>entry.envelope_id===item.id)
  const initialDay = item.due_day ?? 1
  const [day, setDay] = useState(String(initialDay))
  const dueDay = Number(day)
  const mandatory = item.layer === 'mandatory'
  const dayValid = !mandatory || (Number.isInteger(dueDay) && dueDay >= 1 && dueDay <= 31)
  const step = 100
  const ceiling = Math.max(30_000, Math.ceil(item.monthly_plan_minor * 2 / (100 * step)) * step)
  let proposed: number | null
  try { proposed = toMinor(amount, true) } catch { proposed = null }
  const minor = proposed ?? item.monthly_plan_minor
  const arrowStep = minor <= 300_000 ? 100 : 500
  const sliderValue = Math.min(ceiling, Math.round(minor / (100 * step)) * step)
  const oldLimit = item.is_active ? item.monthly_plan_minor : 0
  const delta = proposed == null ? null : (active ? proposed : 0) - oldLimit
  const savings = reliableIncome - total
  const fund = item.layer === 'sinking_fund'
  const [editing, edit] = useState(!fund)
  const [capText, setCapText] = useState(item.fund_limit_minor == null ? '' : limitText(item.fund_limit_minor))
  let cap: number | null = null
  let validCap = true
  try { if (capText.trim()) cap = toMinor(capText) } catch { validCap = false }
  const changed = (fund && cap !== (item.fund_limit_minor ?? null)) || proposed !== item.monthly_plan_minor || active !== item.is_active
    || (mandatory && dueDay !== initialDay)
  const canSave = validCap && changed && proposed !== null && dayValid && !actions.busy
  const monthInContext = new Intl.DateTimeFormat('ru-RU', {
    month: 'long', day: 'numeric', timeZone: 'UTC',
  }).format(new Date(`${month}-01T00:00:00Z`)).replace(/^\d+\s+/, '')
  function adjust(rubles: number) {
    const next = Math.max(0, minor + rubles * 100)
    if (Number.isSafeInteger(next)) setAmount(limitText(next))
  }
  const available = item.available_minor
  return (
    <Sheet title={displayName(item.name) || 'Конверт'} {...sheet} fitViewport dirty={changed || !validCap}>
      {!editing ? <section className="fund-overview">
        <div className="fund-summary">
          <span>В фонде сейчас</span>
          <strong className={available < 0 ? 'deficit' : ''}>{money(available)}</strong>
          {item.fund_limit_minor != null && <ProgressBar value={progress(available,item.fund_limit_minor)} label="До предела"/>}
          <dl>
            <div><dt>Взнос в месяц</dt><dd>{item.is_active ? money(item.monthly_plan_minor) : 'Отключён'}</dd></div>
            <div><dt>Предел</dt><dd>{item.fund_limit_minor == null ? 'Без предела' : money(item.fund_limit_minor)}</dd></div>
          </dl>
        </div>
        <div className="fund-message"><FundStatus item={item}/></div>
        {cover && <button className="primary" type="button" onClick={cover}>Покрыть дефицит</button>}
        <button className={cover ? 'quiet standalone' : 'primary'} type="button" onClick={()=>{edit(true);haptic('select')}}>Изменить взнос и предел</button>
        {(item.description || item.description_items?.length) ? <details className="history"><summary>Что входит в фонд</summary>
          <Description description={item.description} items={item.description_items}/>
        </details>:null}
        {history.length>0 && <details className="history"><summary>История этого фонда</summary>
          {history.map(row=><div className="plan-row" key={row.id}><span>{row.date && shortDate(row.date)} · {row.goal_transfer?'Перенос':historyLabels[row.effect]}</span><strong>{money(row.amount_minor,true)}</strong></div>)}
        </details>}
      </section> :
      <form data-pending={actions.busy} className={`limit-form${fund?' editing-fund':''}`} onSubmit={(event) => {
        event.preventDefault()
        if (!canSave || proposed === null) return
        void actions.run(async () => {
          await request(`/envelopes/${item.id}`, 'PATCH', {
            monthly_plan_minor: proposed,
            is_active: active,
            ...(fund && cap !== (item.fund_limit_minor ?? null) ? { fund_limit_minor: cap } : {}),
            ...(mandatory ? { due_day: dueDay } : {}),
          }, { budgetVersion: sheet.budgetVersion })
          await refresh()
        })
      }}>
        {mandatory && <p className="limit-note bill-context">{billContext(item, nextIncome)}</p>}
        {!fund && <>
        <div className="limit-impact" aria-live="polite">
          <LimitImpact title="Бюджет месяца" before={total} delta={delta} savings={false} />
          <LimitImpact title="В копилку в месяц" before={savings} delta={delta === null ? null : -delta} savings />
        </div>
        </>}
        <div className="limit-content">
          {fund && <p className="edit-origin">Было: {money(item.monthly_plan_minor)}/мес · {item.fund_limit_minor == null?'без предела':`до ${money(item.fund_limit_minor)}`}</p>}
          {!fund && cover && (
            <div className="plan-row reimbursement">
              <span>{item.layer === 'daily' ? 'Дефицит категории' : 'Дефицит фонда'}<strong>{money(-item.available_minor)}</strong></span>
              <button className="quiet" type="button" onClick={cover}>Покрыть дефицит</button>
            </div>
          )}
          <div className="limit-amount">
            <label htmlFor="envelope-limit">{fund?'Взнос в месяц, ₽':item.period_override_minor!=null?'Обычный лимит со следующего месяца, ₽':'Лимит в месяц, ₽'}</label>
            <div className="amount-stepper">
              <button type="button" aria-label="Уменьшить лимит" disabled={minor === 0} onClick={() => adjust(-arrowStep)}>−</button>
              <div className="amount-value">
                <input id="envelope-limit" inputMode="decimal" required value={amount}
                  aria-invalid={proposed === null} style={{ width: `${Math.max(2, amount.length)}ch` }}
                  onChange={(event) => {
                    const input=event.currentTarget
                    const digits=input.value.slice(0,input.selectionStart ?? 0).replace(/\s/g,'').length
                    const text=input.value.replace(/\s/g,'').replace(/^(\d+)/,whole=>whole.replace(/\B(?=(\d{3})+(?!\d))/g,' '))
                    cursor.current={input,digits}
                    setAmount(text)
                  }}
                  onBlur={() => { if (proposed !== null) setAmount(limitText(proposed)) }} />
                <span aria-hidden="true">₽</span>
              </div>
              <button type="button" aria-label="Увеличить лимит" onClick={() => adjust(arrowStep)}>+</button>
            </div>
            {proposed===null && <p className="error" role="alert">Введите сумму от нуля, не более двух знаков после запятой.</p>}
            <input aria-label="Ползунок лимита в месяц" className="limit-slider" type="range" min={0} step={step}
              max={ceiling} value={sliderValue} style={{ '--pct': `${sliderValue * 100 / ceiling}%` } as CSSProperties}
              onChange={(event) => setAmount(limitText(Number(event.target.value) * 100))} />
            <div className="limit-steps">
              {[-1000, -500, 500, 1000].map((rubles) => (
                <button key={rubles} type="button" disabled={rubles < 0 && minor === 0} onClick={() => adjust(rubles)}>
                  {money(rubles * 100, true)}
                </button>
              ))}
            </div>
          </div>
          {mandatory && (
            <label className="limit-day">
              <span><span id="limit-day-label">День списания</span>
                <small id="limit-day-note">Число месяца, к которому нужно отложить деньги</small></span>
              <input type="number" min={1} max={31} value={day} aria-labelledby="limit-day-label"
                aria-describedby="limit-day-note" onChange={(event) => setDay(event.target.value)} required />
            </label>
          )}
          {mandatory && item.plan_snapshot_minor != null && item.plan_snapshot_minor !== item.monthly_plan_minor &&
            <p className="limit-note">В текущем месяце: <span className="money">{money(item.plan_snapshot_minor)}</span> · со следующего: <span className="money">{money(item.monthly_plan_minor)}</span></p>}
          {fund && <>
            <Field label="Предел накоплений, ₽"><input inputMode="decimal" placeholder="Без предела" value={capText} onChange={e => setCapText(e.target.value)} /></Field>
            <p className="limit-note">{!validCap ? 'Укажите положительную сумму или оставьте поле пустым.'
              : cap == null ? 'Пустое поле — без предела.' : cap <= item.available_minor ? 'Взносы на паузе. Накопленные деньги останутся в фонде.'
              : `До предела: ${money(cap - item.available_minor)}`}</p>
          </>}
          {item.service_reserve_minor != null && <dl className="envelope-month-detail">
            <div><dt>В конверте подписок</dt><dd>{money(item.available_minor)}</dd></div>
            <div><dt>Из них на годовые сервисы</dt><dd>{money(item.service_reserve_minor)}</dd></div>
            {!!item.future_reserve_minor && <div><dt>Отдельно на будущие месяцы</dt><dd>{money(item.future_reserve_minor)}</dd></div>}
          </dl>}
          {item.layer === 'daily' && <dl className="envelope-month-detail">
            <div><dt>Потрачено за месяц</dt><dd>{money(item.spent_minor)}</dd></div>
            <div><dt>Выделено на карту</dt><dd>{money(item.allocated_minor)}</dd></div>
            {item.weekly_budget_minor != null && <div><dt>Недельный лимит</dt><dd>{money(item.weekly_budget_minor)}</dd></div>}
            <div><dt>План месяца</dt><dd>{money(item.plan_snapshot_minor ?? item.monthly_plan_minor)}</dd></div>
          </dl>}
          {item.layer==='daily' && item.weekly_remaining_minor != null && item.weekly_remaining_minor>spendable(item) && <p className="limit-note">Лимит недели не добавляет денег. Сейчас в конверте {money(dailyAvailable(item))}.</p>}
          {rate && <div className="daily-rate" data-pace={rate.tone}>
            <strong>До {shortDate(rate.end)} включительно · {money(rate.daily)}/день</strong>
            {rate.average!=null && <p>В среднем {money(rate.average)}/день · {rate.tone==='empty'?'нет остатка':rate.tone==='low'?'темп выше бюджета':rate.tone==='ahead'?'есть запас':'в пределах плана'}</p>}
          </div>}
          {fund && <details className="history impact-details">
            <summary>Как изменится бюджет</summary>
        <div className="limit-impact" aria-live="polite">
          <LimitImpact title="Бюджет месяца" before={total} delta={delta} savings={false} />
          <LimitImpact title="В копилку в месяц" before={savings} delta={delta === null ? null : -delta} savings />
        </div>
            {validCap && proposed!=null && active && <p className="limit-note">Останется внести в этом месяце: {money(fundRemaining({...item,is_active:active,plan_snapshot_minor:proposed,fund_limit_minor:cap}))}</p>}
            {active && cap && cap>available && proposed && proposed>0 ? <p className="limit-note">До предела без трат: ≈ {Math.ceil((cap-available)/proposed)} мес.</p>:null}
          </details>}
          {fund && item.slug === 'gifts_flowers' && <>
            {(item.monthly_plan_minor!==300000 || item.fund_limit_minor!==2000000) && <button type="button" className="quiet standalone" onClick={() => { setAmount('3000'); setCapText('20000') }}>
              Примерить 3 000 ₽/мес · предел 20 000 ₽
            </button>}
            {validCap && proposed != null && proposed <= 10 ** 14 && <GiftEstimate amount={active ? proposed : 0} cap={cap} balance={item.available_minor} />}
          </>}
          <details className="history advanced"><summary>Дополнительные настройки</summary>
          <label className="limit-active">
            <span><span id="limit-active-label">Активна в бюджете</span>
              <small id="limit-active-note">История трат сохранится</small></span>
            <input type="checkbox" role="switch" aria-labelledby="limit-active-label" aria-describedby="limit-active-note"
              checked={active} onChange={(event) => setActive(event.target.checked)} />
          </label></details>
          <p className="limit-note">С {monthInContext} {month.slice(0, 4)} · учтётся в ближайшем Водопаде</p>
          {!fund && <Description description={item.description} items={item.description_items} />}
        </div>
        <footer className="limit-footer">
          <Problem error={actions.error} />
          {delta!==null && !!delta && <p className="impact-message" key={delta}>В копилку на {money(Math.abs(delta))} {delta>0?'меньше':'больше'} в месяц</p>}
          <button className="primary" disabled={!canSave}>{actions.busy ? 'Сохраняю…' : !changed ? 'Нет изменений'
            : delta ? `Сохранить · ${money(delta, true)}/мес` : 'Сохранить'}</button>
        </footer>
      </form>}
    </Sheet>
  )
}

const sourceKey = ({ kind, id }: ReallocationOptions['sources'][number]) => `${kind}:${id}`

export function recommendSources(options: ReallocationOptions, data: PlanData) {
  const date = data.month_result?.through
  const elapsed = date ? Number(date.slice(-2)) : 0
  const until = date && data.next_income_date && data.next_income_date > date && data.next_income_date <= data.month_end_date
    ? Number(data.next_income_date.slice(-2)) - 1 : Number(data.month_end_date.slice(-2))
  return options.sources.map(source => {
    const item = data.envelopes.find(e => e.id === source.id && source.kind === 'daily' && e.layer === 'daily')
    const legacy = item?.slug === 'taxi_card_legacy'
    const essential = item && ['groceries','lunch','household'].includes(item.slug)
    const reserve = !legacy && item && elapsed ? Math.ceil(Math.max(0,item.spent_minor) * Math.max(0,until - elapsed) / elapsed) : 0
    const spare = Math.max(0, source.available_minor - reserve)
    const rank = !item ? 5 : legacy ? 0 : essential ? 4 : spare >= options.deficit_minor ? 1 : spare > 0 ? 2 : 3
    return {source, spare, rank, reserve}
  }).sort((a,b) => a.rank - b.rank || (a.rank === 5 ? 0 : b.spare - a.spare))
}

function DailyCoverageForm({ item, sheet, refresh, options, initial, single }: EditorProps & {
  item: Envelope; options: ReallocationOptions; initial: Record<number,string>; single: () => void
}) {
  const actions = useAction()
  const [values, setValues] = useState(initial)
  const last = useRef<{ signature:string; key:string } | undefined>(undefined)
  const rows = options.sources.map(source => {
    const text = values[source.id] ?? ''
    let amount = 0
    try { if (text.trim()) amount = toMinor(text,true) } catch { amount = -1 }
    return { source, text, amount, invalid: amount < 0 || amount > source.available_minor }
  })
  const parts = rows.filter(r => r.amount > 0).map(r => ({source_id:r.source.id, amount_minor:r.amount}))
  const total = parts.reduce((sum,part) => sum + part.amount_minor,0)
  const left = options.deficit_minor - total
  const invalid = rows.some(r => r.invalid)
  const disabled = invalid || !total || left < 0 || actions.busy
  return <form className="daily-coverage" data-pending={actions.busy} onSubmit={event => actions.submit(event,async () => {
    if (disabled) return
    const body = {target_envelope_id:item.id,parts}
    const signature = JSON.stringify(body)
    if (last.current?.signature !== signature) last.current = {signature,key:crypto.randomUUID()}
    await request('/reallocate/daily','POST',body,{idempotencyKey:last.current.key,budgetVersion:sheet.budgetVersion})
    await refresh()
  })}>
    <div className="cover-preview" aria-live="polite">
      <span>Дефицит · {money(options.deficit_minor)}</span>
      <strong className={left === 0 && !invalid ? 'positive':'deficit'}>{invalid ? 'Проверьте суммы' : left < 0 ? `Лишние ${money(-left)}` : `Осталось покрыть: ${money(left)}`}</strong>
    </div>
    <p className="limit-note">Укажите суммы в рублях. Пустая строка ничего не меняет.</p>
    {rows.map(({source,text,amount,invalid}) => <label key={source.id} className="coverage-row">
      <span>{displayName(source.name)}<small className={invalid?'deficit':''}>{invalid ? `Доступно до ${money(source.available_minor)}` : `Останется ${money(source.available_minor - amount)}`}</small></span>
      <input aria-label={displayName(source.name)} aria-invalid={invalid} inputMode="decimal" value={text} placeholder="0" disabled={actions.busy}
        onChange={event => setValues({...values,[source.id]:event.target.value})}/>
    </label>)}
    <p className="limit-note">Только между категориями карты. Без банковского перевода.</p>
    <Problem error={actions.error}/>
    <button className="primary" disabled={disabled}>{actions.busy?'Сохраняю…': invalid || left < 0 || !total ? 'Проверить суммы' : `Покрыть ${money(total)}`}</button>
    <button type="button" className="quiet" disabled={actions.busy} onClick={single}>Из одной категории</button>
  </form>
}

function ReallocateForm({ item, sheet, refresh, data }: EditorProps & { item: Envelope; data: PlanData }) {
  const actions = useAction()
  const [multiple,setMultiple] = useState(false)
  const [initial,setInitial] = useState<Record<number,string>>({})
  const [options, setOptions] = useState<ReallocationOptions>()
  const [loadError, setLoadError] = useState<string>()
  const [customAmount, setCustomAmount] = useState('')
  const [selectedKey, setSelectedKey] = useState('')
  const [retry, setRetry] = useState(0)
  const lastRequest = useRef<{ signature: string; key: string } | undefined>(undefined)
  useEffect(() => {
    const controller = new AbortController()
    void request<ReallocationOptions>(`/reallocate/options?target_envelope_id=${item.id}`,
      'GET', undefined, { signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) {
        const sorted = recommendSources(result, data)
        if (item.layer === 'daily' && sorted.length > 1) {
          let remaining = result.deficit_minor
          const proposal: Record<number,string> = {}
          for (const {source,rank,spare} of sorted) {
            if (rank > 2 || !remaining) continue
            const amount = Math.min(remaining,spare)
            if (amount > 0) proposal[source.id] = limitText(amount)
            remaining -= amount
          }
          setInitial(proposal)
          setMultiple(Object.keys(proposal).length > 1 || sorted[0].source.available_minor < result.deficit_minor)
        }
        setOptions({...result, sources: sorted.map(s => s.source)})
        setSelectedKey(sorted.length ? sourceKey(sorted[0].source) : '')
        if (sorted[0]?.rank === 2) setCustomAmount(limitText(sorted[0].spare))
      }
    }, (error: unknown) => {
      if (!controller.signal.aborted) setLoadError(error instanceof Error ? error.message : 'Не удалось загрузить источники.')
    })
    return () => controller.abort()
  }, [item.id, retry])
  const best = options && recommendSources(options, data)[0]
  const source = options?.sources.find((candidate) => sourceKey(candidate) === selectedKey)
  const maximum = source && options ? Math.min(options.deficit_minor, source.available_minor) : 0
  let amount = maximum
  if (customAmount !== '') {
    try { amount = toMinor(customAmount) } catch { amount = 0 }
  }
  const daily = item.layer === 'daily'
  return (
    <Sheet title={`Покрыть дефицит · ${displayName(item.name) || 'Фонд'}`} {...sheet} fitViewport={multiple}>
      {loadError
        ? <><Problem error={loadError} /><button className="quiet" type="button" onClick={() => {
          setLoadError(undefined)
          setRetry((value) => value + 1)
        }}>Повторить</button></>
        : !options ? <p role="status">Проверяем доступные резервы…</p>
        : options.deficit_minor <= 0 ? <p>Дефицит уже покрыт.</p>
        : !options.sources.length ? <p>{daily ? 'Нет свободных денег в других категориях карты.' : 'В других фондах и целях нет свободного резерва.'}</p>
        : multiple ? <DailyCoverageForm item={item} sheet={sheet} refresh={refresh} options={options} initial={initial} single={()=>setMultiple(false)} />
        : <form onSubmit={(event) => actions.submit(event, async () => {
          if (!source || amount <= 0 || amount > maximum) return
          const signature = `${sourceKey(source)}:${amount}`
          if (lastRequest.current?.signature !== signature) {
            lastRequest.current = { signature, key: crypto.randomUUID() }
          }
          await request('/reallocate', 'POST', {
            target_envelope_id: item.id, source_kind: source.kind, source_id: source.id, amount_minor: amount,
          }, { idempotencyKey: lastRequest.current.key, budgetVersion: sheet.budgetVersion })
          await refresh()
        })}>
          <p>{daily ? 'Дефицит категории' : 'Дефицит фонда'}: <strong className="money">{money(options.deficit_minor)}</strong></p>
          {daily && best && best.rank <= 2 && <p className="limit-note">Сначала «{displayName(best.source.name)}»: {best.rank === 0 ? 'остаток старого лимита без новых взносов.' : `по темпу трат можно взять до ${money(best.spare)}. На оставшиеся дни до дохода или конца месяца оставляем ${money(best.reserve)}.`}</p>}
          {daily && options.sources.length > 1 && <button className="quiet" type="button" disabled={actions.busy} onClick={()=>setMultiple(true)}>Из нескольких категорий</button>}
          <Field label={daily ? 'Из какой категории'  : 'Из какого резерва'}>
            <select value={selectedKey} onChange={(event) => { setCustomAmount(''); setSelectedKey(event.target.value) }} disabled={actions.busy}>
              {options.sources.map((candidate) => (
                <option key={sourceKey(candidate)} value={sourceKey(candidate)}>
                  {candidate.kind === 'goal' ? 'Цель' : candidate.kind === 'daily' ? 'Карта' : 'Фонд'} · {displayName(candidate.name)} · {money(candidate.available_minor)}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Сумма покрытия, ₽">
            <input inputMode="decimal" value={customAmount} placeholder={String(maximum / 100)} disabled={actions.busy}
              onChange={(event) => setCustomAmount(event.target.value)} />
          </Field>
          <div className="cover-shortcuts">
            {[100, 350, 500].filter(rubles => rubles * 100 < maximum).map(rubles => (
              <button key={rubles} type="button" className="quiet" disabled={actions.busy} onClick={() => setCustomAmount(String(rubles))}>{rubles} ₽</button>
            ))}
            <button type="button" className="quiet" disabled={actions.busy} onClick={() => setCustomAmount(limitText(maximum))}>Максимум</button>
          </div>
          {amount > maximum || amount <= 0 ? <p role="alert">Укажите сумму до {money(maximum)}.</p> : source &&
            <div className="cover-preview" aria-live="polite">
              <span>{money(options.deficit_minor)} − {money(amount)} = {money(options.deficit_minor - amount)}</span>
              <strong className={amount === options.deficit_minor ? 'positive' : 'deficit'}>Осталось покрыть: {money(options.deficit_minor - amount)}</strong>
              <span>Останется в «{displayName(source.name)}»: {money(source.available_minor - amount)}</span>
            </div>}
          <p>Перевод между банковскими счетами здесь не выполняется.</p>
          <Problem error={actions.error} />
          <button className="primary" disabled={amount <= 0 || amount > maximum || actions.busy}>
            {actions.busy ? 'Сохраняю…' : `Покрыть ${money(amount)}`}
          </button>
        </form>}
    </Sheet>
  )
}

function LimitImpact({ title, before, delta, savings }: {
  title: string; before: number; delta: number | null; savings: boolean
}) {
  const tone = delta ? (delta > 0) === savings ? 'favorable' : 'caution' : 'neutral'
  return (
    <div className="limit-metric">
      <span>{title}</span>
      <strong key={delta} className="money impact-value">{delta === null ? '—' : money(before + delta)}</strong>
      {delta !== null && <span key={`delta:${delta}`} className="limit-badge money" data-tone={tone}>{delta ? money(delta, true) : 'Без изменений'}</span>}
    </div>
  )
}

function FundForm({sheet, refresh}: EditorProps) {
  const actions = useAction()
  const [idempotencyKey] = useState(() => crypto.randomUUID())
  const [monthly,setMonthly] = useState('')
  const [limit,setLimit] = useState('')
  let months: number | undefined
  try { if (limit && monthly) months=Math.ceil(toMinor(limit)/toMinor(monthly)) } catch { months=undefined }
  return <Sheet title="Новый фонд" {...sheet} fitViewport>
    <form data-pending={actions.busy} className="limit-form new-fund" onSubmit={e => actions.submit(e, async form => {
      const cap = String(form.get('cap')).trim()
      await request('/funds', 'POST', {
        name: String(form.get('name')).trim(), monthly_plan_minor: toMinor(String(form.get('monthly'))),
        fund_limit_minor: cap ? toMinor(cap) : null,
      }, {idempotencyKey, budgetVersion: sheet.budgetVersion})
      await refresh()
    })}>
      <div className="limit-content">
        <Field label="Название"><input name="name" maxLength={150} placeholder="Например, велосипед" required /></Field>
        <Field label="Взнос в месяц, ₽"><input name="monthly" value={monthly} onChange={e=>setMonthly(e.target.value)} inputMode="decimal" required /></Field>
        <Field label="Предел накоплений, ₽"><input name="cap" value={limit} onChange={e=>setLimit(e.target.value)} inputMode="decimal" placeholder="Без предела" /></Field>
        <p className="daily-rate" key={months} aria-live="polite">{months ? `До предела ≈ ${months} мес. без расходов.` : 'Фонд начнёт с нуля. Остаток переходит на следующий месяц.'}</p>
      </div>
      <footer className="limit-footer"><Problem error={actions.error} />
        <button className="primary" disabled={actions.busy}>Создать</button>
      </footer>
    </form>
  </Sheet>
}

type CalendarEditor = {kind: 'year'} | {kind: 'goal'; month: string; item?: Goal}

export function AnnualCalendar({data,refresh}: {data: PlanData; refresh: () => Promise<void>}) {
  const {selection, open, sheet} = useSheetSelection<CalendarEditor>(data.budget_version)
  return <>
    <button className="year-open" type="button" aria-haspopup="dialog" onClick={()=>open({kind:'year'})}>
      Крупные расходы на год
    </button>
    {selection?.kind === 'year' && <YearView data={data} sheet={sheet} edit={(month,item)=>open({kind:'goal',month,item})}/>}
    {selection?.kind === 'goal' && <GoalForm month={selection.month} item={selection.item} sheet={sheet}
      funds={data.envelopes.filter(e=>e.layer==='sinking_fund')} refresh={async()=>{await refresh(); sheet.close()}}/>}
  </>
}

function goalDate(goal: Goal) {
  return goal.preferred_day ? shortDate(`${goal.target_month}-${String(goal.preferred_day).padStart(2, '0')}`) : shortMonth(goal.target_month)
}

function GoalForm({ item, month, sheet, refresh, funds }: EditorProps & { item?: Goal; month: string; funds: Envelope[] }) {
  const [target, setTarget] = useState(item ? limitText(item.target_amount_minor) : '')
  const [from, setFrom] = useState('')
  const [custom, setCustom] = useState('')
  const sources = funds.filter(fund => fund.is_active && fund.available_minor > 0)
  const donor = sources.find(fund => String(fund.id) === from)
  let missing = 0
  try { missing = Math.max(0, toMinor(target) - (item?.funded_minor ?? 0)) } catch { missing = 0 }
  const maximum = donor ? Math.min(missing, donor.available_minor) : 0
  let move = maximum
  try { if (custom !== '') move = toMinor(custom) } catch { move = 0 }
  const invalid = !!from && (!donor || move <= 0 || move > maximum)
  const actions = useAction()
  const [mode, setMode] = useState<Goal['funding_mode']>(item?.funding_mode ?? 'asap')
  const [idempotencyKey] = useState(() => crypto.randomUUID())
  const [deleting, setDeleting] = useState(false)
  const path = item ? `/goals/${item.id}` : '/goals'
  return (
    <Sheet title={item ? 'Редактировать цель' : 'Новая цель'} {...sheet}>
      {item && item.refunded_minor > 0 && <dl className="goal-ledger">
        <dt>Собрано</dt><dd>{money(item.funded_minor)}</dd>
        <dt>Покупки</dt><dd>{money(item.gross_spent_minor)}</dd>
        <dt>Вернули / скинулись</dt><dd>{money(item.refunded_minor, true)}</dd>
        <dt>Ваши траты</dt><dd>{money(item.spent_minor)}</dd>
        <dt>Остаток</dt><dd>{money(item.funded_minor - item.spent_minor)}</dd>
      </dl>}
      <form onSubmit={(e) => actions.submit(e, async (form) => {
        if (invalid) return
        await request(path, item ? 'PATCH' : 'POST', {
          ...(donor ? { from_fund: {fund_id: donor.id, amount_minor: move} } : {}),
          name: form.get('name'), target_month: form.get('month'),
          preferred_day: Number(form.get('preferred_day')) || null,
          target_amount_minor: toMinor(String(form.get('amount'))), funding_mode: mode,
          ...(mode === 'split_by_income' ? {
            stage_day: Number(form.get('stage_day')), stage_percent: Number(form.get('stage_percent')),
          } : {}),
        }, { budgetVersion: sheet.budgetVersion, idempotencyKey })
        await refresh()
      })}>
        <Field label="Название"><input name="name" maxLength={150} defaultValue={displayName(item?.name)} required /></Field>
        <Field label="Месяц"><input name="month" type="month" defaultValue={item?.target_month ?? month} required /></Field>
        <Field label="Желательно к числу"><input type="number" name="preferred_day" min={1} max={31} placeholder="Любой день месяца" defaultValue={item?.preferred_day ?? ''} /></Field>
        <p className="limit-note">Необязательно. Более ранние цели пополняются первыми после обязательных счетов и денег на жизнь.</p>
        <Field label="Сумма, ₽"><input name="amount" inputMode="decimal" value={target} onChange={e => setTarget(e.target.value)} required /></Field>
        {sources.length > 0 && <Field label="Взять из фонда"><select value={from} onChange={e => { setFrom(e.target.value); setCustom('') }}>
          <option value="">Не переносить</option>
          {sources.map(fund => <option key={fund.id} value={fund.id}>{displayName(fund.name)} · {money(fund.available_minor)}</option>)}
        </select></Field>}
        {donor && <>
          <Field label="Сумма из фонда, ₽"><input inputMode="decimal" value={custom} placeholder={limitText(maximum)} onChange={e => setCustom(e.target.value)} /></Field>
          {invalid ? <p role="alert">{maximum ? `Укажите сумму до ${money(maximum)}` : 'Проверьте сумму цели: переносить нечего.'}</p> :
          <dl className="envelope-month-detail" aria-live="polite">
            <div><dt>Перенести в цель</dt><dd>{money(move)}</dd></div>
            <div><dt>Останется в фонде</dt><dd>{money(donor.available_minor - move)}</dd></div>
            <div><dt>Ещё из дохода</dt><dd>{money(missing - move)}</dd></div>
          </dl>}
          <p className="limit-note">Перенос внутри счёта, без банковского перевода. При закрытии цели неиспользованная часть вернётся в фонд.</p>
        </>}
        <Field label="Режим пополнения"><select value={mode} onChange={(e) => setMode(e.target.value as Goal['funding_mode'])}>
          <option value="asap">Как можно раньше</option><option value="split_by_income">Двумя частями</option>
        </select></Field>
        {mode === 'split_by_income' && (
          <div className="paired-fields">
            <Field label="День второго взноса"><input name="stage_day" type="number" min={1} max={31} defaultValue={item?.stage_day ?? 18} required /></Field>
            <Field label="Первый взнос, %"><input name="stage_percent" type="number" min={0} max={100} defaultValue={item?.stage_percent ?? 50} required /></Field>
          </div>
        )}
        <Problem error={actions.error} />
        <div className="form-actions">
          <button className="primary" disabled={actions.busy || invalid}>{donor && !invalid ? `Сохранить и перенести ${money(move)}` : 'Сохранить'}</button>
          {item && (
            <>
              <button className="quiet standalone" type="button" disabled={actions.busy} onClick={() => {
                void actions.run(async () => {
                  await request(path, 'PATCH', { status: 'completed' }, { budgetVersion: sheet.budgetVersion })
                  await refresh()
                })
              }}>Завершить</button>
              <button className="quiet danger standalone" type="button" disabled={actions.busy} onClick={() => {
                if (!deleting) setDeleting(true)
                else void actions.run(async () => { await request(path, 'DELETE', undefined, { budgetVersion: sheet.budgetVersion }); await refresh() })
              }}>{deleting ? 'Подтвердить удаление' : 'Удалить'}</button>
            </>
          )}
        </div>
      </form>
    </Sheet>
  )
}

function RuleForm({ item, sheet, refresh }: EditorProps & { item: MerchantRule }) {
  const actions = useAction()
  const [deleting, setDeleting] = useState(false)
  const path = `/rules/${item.id}`
  return (
    <Sheet title={displayName(item.pattern) || 'Правило'} {...sheet}>
      <form onSubmit={(e) => actions.submit(e, async (form) => {
        await request(path, 'PATCH', { auto_approve: form.has('automatic') }, { budgetVersion: sheet.budgetVersion })
        await refresh()
      })}>
        <label className="check">
          <input name="automatic" type="checkbox" defaultChecked={item.auto_approve} disabled={item.never_auto_approve} />
          {item.never_auto_approve ? 'Спрашивать каждый раз' : 'Подтверждать автоматически'}
        </label>
        <Problem error={actions.error} />
        <div className="form-actions">
          <button className="primary" disabled={actions.busy || item.never_auto_approve}>Сохранить</button>
          <button className="quiet danger standalone" type="button" disabled={actions.busy} onClick={() => {
            if (!deleting) setDeleting(true)
            else void actions.run(async () => { await request(path, 'DELETE', undefined, { budgetVersion: sheet.budgetVersion }); await refresh() })
          }}>{deleting ? 'Подтвердить удаление' : 'Удалить правило'}</button>
        </div>
      </form>
    </Sheet>
  )
}

function SettleForm({ data, sheet, refresh }: EditorProps & { data: PlanData }) {
  const actions = useAction()
  const candidates = data.reimbursement_transfers
  const last = useRef<{signature:string; key:string} | undefined>(undefined)
  const [selected, select] = useState(candidates[0]?.raw_tx_id)
  const [purchase, choose] = useState('')
  const transfer = candidates.find(row => row.raw_tx_id === selected) ?? candidates[0]
  const purchases = transfer?.purchases ?? []
  const pending = data.pending_reimbursement_minor
  return (
    <Sheet title="Зачесть возврат" {...sheet}>
      <p className="sheet-meta">{pending > 0 ? `Осталось вернуть ${money(pending)}` : 'Выберите перевод для зачёта'}</p>
      {candidates.length === 0 ? <p>Здесь появится перевод после синхронизации.</p> : (
        <form data-pending={actions.busy} onSubmit={(e) => actions.submit(e, async (form) => {
          const amount = String(form.get('amount') ?? '').trim()
          const body = {
            raw_tx_id: Number(form.get('transfer')),
            ...(purchase ? { expense_raw_tx_id: Number(purchase) } : {}),
            ...(transfer.previous_minor ? { previous_minor: transfer.previous_minor } : {}),
            ...(amount ? { amount_minor: toMinor(amount) } : {}),
          }
          if (body.amount_minor && body.amount_minor > transfer.amount_minor) throw new Error(`В переводе доступно ${money(transfer.amount_minor)}.`)
          const signature = JSON.stringify(body)
          if (last.current?.signature !== signature) last.current = {signature,key:crypto.randomUUID()}
          const result = await request<{ settled_minor: number }>('/reimbursement/settle','POST',body,{
            budgetVersion:sheet.budgetVersion, idempotencyKey:last.current.key,
          })
          if (result.settled_minor <= 0) throw new Error('Этот перевод уже учтён или больше недоступен для зачёта.')
          await refresh()
        })}>
          <p className="limit-note">Зачтётся уже сделанный перевод. Нового движения денег в банке не будет.</p>
          <Field label="Перевод"><select name="transfer" disabled={actions.busy} required value={transfer.raw_tx_id} onChange={event => {
            select(Number(event.target.value)); choose('')
          }}>
            {candidates.map(({ raw_tx_id, date, amount_minor, direction }) => (
              <option key={raw_tx_id} value={raw_tx_id}>{shortDate(date)} · {money(amount_minor)} · {direction === 'card_to_gateway' ? 'на счёт расходов' : 'на карту'} · №{raw_tx_id}</option>
            ))}
          </select></Field>
          {!!transfer.previous_minor && <p>Уже зачтено {money(transfer.previous_minor)}. Доступно {money(transfer.amount_minor)}.</p>}
          {purchases.length > 0 && <Field label="Покупка"><select value={purchase} onChange={event => choose(event.target.value)} required={!pending}>
            <option value="">{pending ? 'В счёт общего долга' : 'Выберите покупку'}</option>
            {purchases.map(item => <option key={item.id} value={item.id}>{shortDate(item.date)} · {displayName(item.name)} · №{item.id}</option>)}
          </select></Field>}
          {!purchase && (pending > 0 || transfer.direction === 'card_to_gateway') && <Field key={transfer.raw_tx_id} label="Сумма частичного возврата, ₽"><input name="amount" disabled={actions.busy} placeholder="Весь доступный остаток" inputMode="decimal" /></Field>}
          <Problem error={actions.error} />
          <button className="primary" disabled={actions.busy}>Подтвердить</button>
        </form>
      )}
    </Sheet>
  )
}

function BindingsForm({ accounts, sheet, refresh }: EditorProps & { accounts: Account[] }) {
  const active = accounts.filter((account) => !account.is_archived)
  const [bindings, setBindings] = useState<Binding[]>(() => accounts.flatMap(
    (account) => account.bindings.map((binding) => ({ ...binding, account_id: account.id })),
  ))
  const actions = useAction()
  function add(account_id: number, role: Role) {
    setBindings((previous) => [...previous.filter((binding) =>
      binding.account_id !== account_id || (role !== 'ignored' && binding.role !== 'ignored')
    ), { account_id, role, is_primary: false }])
  }
  return (
    <Sheet title="Роли счетов" {...sheet}>
      <form onSubmit={(e) => actions.submit(e, async () => {
        await request('/accounts/bindings', 'PUT', { bindings }, { budgetVersion: sheet.budgetVersion })
        await refresh()
      })}>
        {active.map((account) => {
          const current = bindings.filter(({ account_id }) => account_id === account.id)
          return (
            <fieldset className="binding-account" key={account.id}>
              <legend>{[displayName(account.title) || 'Счёт', displayName(account.institution)].filter(Boolean).join(' · ')}</legend>
              {current.map(({ role, is_primary }) => (
                <div className="binding-row" key={role}>
                  <span>{roles[role]}</span>
                  {role !== 'ignored' && <label className="check">
                    <input type="checkbox" checked={is_primary} onChange={(e) => {
                      const enabled = e.target.checked
                      setBindings((previous) => previous.map((binding) => binding.role !== role ? binding :
                        { ...binding, is_primary: binding.account_id === account.id ? enabled : enabled ? false : binding.is_primary }))
                    }} /> Основной
                  </label>}
                  <button className="quiet" type="button" aria-label={`Удалить роль ${roles[role]}`} onClick={() =>
                    setBindings((previous) => previous.filter((binding) => binding.account_id !== account.id || binding.role !== role))
                  }>Убрать</button>
                </div>
              ))}
              <select aria-label={`Добавить роль · ${displayName(account.title) || 'Счёт'}`} value="" onChange={(e) => {
                if (e.target.value) add(account.id, e.target.value as Role)
              }}>
                <option value="">Добавить роль</option>
                {(Object.keys(roles) as Role[]).filter((role) => !current.some((binding) => binding.role === role)).map((role) => (
                  <option key={role} value={role}>{roles[role]}</option>
                ))}
              </select>
            </fieldset>
          )
        })}
        <Problem error={actions.error} />
        <button className="primary" disabled={actions.busy}>Сохранить привязку</button>
      </form>
    </Sheet>
  )
}
