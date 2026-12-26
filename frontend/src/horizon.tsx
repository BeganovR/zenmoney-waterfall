import { useState } from 'react'
import type { Goal, PlanData } from './api'
import { Field, haptic, Sheet, useSheetSelection, type SheetControls } from './controls'
import { longMonth, money, progress, shortDate, shortMonth } from './format'
import { calendarYear, inputAmount, monthHealth, savingsTarget, scenarioOptions, shiftMonth, simulate, type ReportPeriod } from './planning'
import './horizon.css'

function Amount({label, value, signed = false}: {label: string; value: number; signed?: boolean}) {
  return <div className="horizon-line"><span>{label}</span>
    <strong className={signed ? value < 0 ? 'deficit' : value > 0 ? 'positive' : '' : ''}>{money(value, signed)}</strong>
  </div>
}

export function YearView({data, sheet, edit}: {
  data: PlanData; sheet: SheetControls; edit: (month: string, goal?: Goal) => void
}) {
  const [next, setNext] = useState(false)
  const first = next ? `${Number(data.year_month.slice(0,4))+1}-01` : data.year_month
  const months = calendarYear(data, first)
  const [selected, select] = useState('')
  const current = months.find(m => m.month === selected) ?? months.find(m => m.due) ?? months[0]
  const peak = months.reduce((a,b) => a.due >= b.due ? a : b)
  const total = months.reduce((sum,m) => sum + m.due,0)
  const needed = months.reduce((sum,m) => sum + m.missing,0)
  const today = data.month_result?.through ?? `${data.year_month}-01`
  return <Sheet title="Крупные расходы" {...sheet} fitViewport dirty={false}>
    <div className="horizon-body year-view">
      <div className="horizon-switch" role="group" aria-label="Период календаря">
        {[false,true].map(value => <button key={String(value)} type="button" aria-pressed={next === value}
          onClick={() => {setNext(value); select(''); haptic('select')}}>{value ? `${Number(data.year_month.slice(0,4))+1} год` : '12 месяцев'}</button>)}
      </div>
      <div className="horizon-total">
        <span>К оплате · {shortMonth(first)} — {shortMonth(months[11].month)}</span>
        <strong>{money(total)}</strong>
        <span>{needed ? `Ещё собрать ${money(needed)}` : total ? 'Всё обеспечено' : 'Целей и разовых расходов пока нет'}</span>
      </div>
      {peak.due > 0 && <button className="peak-link" type="button" onClick={()=>select(peak.month)}>
        Больше всего · {shortMonth(peak.month)} · {money(peak.due)}
      </button>}
      <div className="year-grid" role="group" aria-label="Выберите месяц">
        {months.map(m => <button key={m.month} type="button" aria-pressed={current === m}
          aria-label={`${longMonth(m.month)} · ${money(m.due)}`} onClick={() => {select(m.month); haptic('select')}}>
          {shortMonth(m.month).split(' ')[0]}
          <span className="year-bar"><i style={{width: `${progress(m.due, peak.due)}%`}} /></span>
        </button>)}
      </div>
      <section key={current.month} className="year-detail" aria-live="polite">
        <h3>{longMonth(current.month)}</h3>
        {current.items.length === 0 && <p className="horizon-note">Расходы не запланированы.</p>}
        {current.items.map((row,i) => {
          const past = row.month < data.year_month || (row.date && row.date < today)
          const content = <>
            <Amount label={row.name} value={row.due}/>
            <small>{row.date ? shortDate(row.date) : shortMonth(row.month)} · {row.goal ? 'Цель' : 'Разовый расход'}{past && ' · Срок прошёл'}</small>
            {row.goal && row.goal.spent_minor > 0 && <small>Уже потрачено {money(row.goal.spent_minor)}</small>}
            <small>{row.missing ? `Есть ${money(row.due - row.missing)} · собрать ${money(row.missing)}` : 'Вся сумма в резерве'}</small>
            {row.goal && <span className="year-edit">Изменить цель</span>}
          </>
          return row.goal ? <button className="year-item" key={row.goal.id} type="button" onClick={() => edit(row.month,row.goal)}>{content}</button>
            : <div className="year-item" key={`expense:${i}`}>{content}</div>
        })}
        {current.missing > 0 && <div className="year-rate">
          <Amount label="Ещё собрать" value={current.missing}/>
          {current.shortfall > 0 && <p className="caution">Если отложить всё в этом месяце, к обычному доходу после лимитов не хватит {money(current.shortfall)}. Лучше подготовиться заранее.</p>}
          {current.rate != null && <small>По {money(current.rate)} в каждый полный месяц до {shortMonth(current.month)}. Только для этих расходов, без автоперевода.</small>}
        </div>}
        <button type="button" className="primary" onClick={()=>edit(current.month)}>Добавить цель на {shortMonth(current.month)}</button>
      </section>
      <p className="horizon-note">Здесь только цели и разовые расходы, без регулярных счетов и взносов в фонды. Уже оплаченная часть исключена. Прошедшие незакрытые расходы показаны в текущем месяце.</p>
    </div>
  </Sheet>
}

export function ScenarioButton({data, stale}: {data: PlanData; stale?: boolean}) {
  const {selection, open, sheet} = useSheetSelection<boolean>()
  return <>
    <button className="scenario-open" type="button" aria-haspopup="dialog" onClick={()=>open(true)}>Конструктор сценариев</button>
    {selection && <Sheet title="Что, если…" {...sheet} fitViewport dirty={false}><Scenario data={data} stale={stale}/></Sheet>}
  </>
}

function invalid(text: string) {
  if (!text.trim()) return false
  try { inputAmount(text); return false } catch { return true }
}

function Scenario({data, stale}: {data: PlanData; stale?: boolean}) {
  const monthlyTarget = savingsTarget(data)
  const [months,setMonths] = useState(3)
  const [optional,setOptional] = useState(false)
  const [values,setValues] = useState<Record<string,string>>({})
  const [once,setOnce] = useState('')
  const [offset,setOffset] = useState(1)
  const scheduled = offset <= months
  const options = scenarioOptions(data)
  const available = options.filter(o => !(o.key in values))
  const base = simulate(data,{months, optional:false, goals:true})
  let result: ReturnType<typeof simulate> | undefined, error = ''
  try {
    result = simulate(data,{months, optional, goals:true, values, purchase:{offset,value:scheduled ? once : ''}})
  } catch (issue) { error = issue instanceof Error ? issue.message : 'Проверьте суммы.' }
  const low = result?.schedule.find(m=>m.balance < 0)
  const draw = result?.schedule.find(m=>m.change < 0)
  const delta = result ? result.balance - base.balance : 0
  function update(key: string, text?: string) {
    const next = {...values}
    if (text == null) delete next[key]
    else next[key] = text
    setValues(next)
  }
  return <div className="horizon-body scenario-view">
    <div className="horizon-switch" role="group" aria-label="Срок сценария">
      {[1,3,6,12].map(n=><button type="button" key={n} aria-pressed={months===n}
        onClick={()=>{setMonths(n); haptic('select')}}>{n} мес.</button>)}
    </div>
    <div className="horizon-total scenario-answer" aria-live="polite" aria-atomic="true">
      {result ? <>
        <span>{result.balance < 0 ? 'Не хватит к концу' : 'В копилке на конец'} · {shortMonth(shiftMonth(data.year_month,months))}</span>
        <strong className={result.balance < 0 ? 'deficit' : ''}>{money(Math.abs(result.balance))}</strong>
        <span className={delta < 0 ? 'deficit' : delta > 0 ? 'positive' : ''}>{delta ? `${money(delta,true)} к базовому прогнозу` : 'Без изменений к базовому прогнозу'}</span>
      </> : <span className="deficit" role="alert">{error}</span>}
    </div>
    {stale && <p className="caution">Предварительный расчёт. Проверьте обновление данных и сверку счетов.</p>}
    <p className="horizon-note">Только расчёт. При закрытии изменения исчезнут.</p>
    {data.expected_optional_income_minor>0 && <label className="extra-choice">
      <input type="checkbox" checked={optional} onChange={e=>setOptional(e.target.checked)}/>
      <span>Доп. доход · {money(data.expected_optional_income_minor)}/мес</span>
    </label>}
    {Object.entries(values).map(([key,text])=>{
      const option = options.find(o=>o.key===key)
      return option && <div key={key} className="scenario-entry">
        <Field label={`${option.name}, ₽/мес`}><input inputMode="decimal" enterKeyHint="done" aria-invalid={invalid(text)} value={text}
          placeholder={String(option.amount/100).replace('.',',')} onChange={e=>update(key,e.target.value)}/></Field>
        <button type="button" className="quiet" aria-label={`Убрать: ${option.name}`} onClick={()=>update(key)}>Убрать</button>
        <small>{option.group} · сейчас {money(option.amount)}/мес</small>
      </div>
    })}
    {available.length > 0 && <Field label="Что изменить ежемесячно">
      <select value="" onChange={e=>{if(e.target.value)update(e.target.value,'')}}>
        <option value="">Выберите доход или расход</option>
        {Array.from(new Set(available.map(o=>o.group))).map(group=><optgroup label={group} key={group}>
          {available.filter(o=>o.group===group).map(o=><option key={o.key} value={o.key}>{o.name}</option>)}
        </optgroup>)}
      </select>
    </Field>}
    {Object.keys(values).length>0 && <p className="horizon-note">Введите новую сумму, не разницу. Пустое поле оставляет план без изменений, 0 убирает статью из сценария.</p>}
    <Field label="Разовая покупка сверх плана, ₽"><input inputMode="decimal" enterKeyHint="done" aria-invalid={invalid(once)} value={once} placeholder="0" onChange={e=>setOnce(e.target.value)}/></Field>
    {once.trim() && <Field label="Когда купить"><select value={offset} onChange={e=>setOffset(Number(e.target.value))}>
      {!scheduled && <option value={offset}>{longMonth(shiftMonth(data.year_month,offset))} · вне срока</option>}
      {base.schedule.map((m,i)=><option value={i+1} key={m.month}>{longMonth(m.month)}</option>)}
    </select></Field>}
    {!scheduled && once.trim() && <p role="status" className="caution">Покупка за пределами прогноза и не вычитается. Измените месяц или срок.</p>}
    {result && <section className="scenario-comparison">
      <Amount label="Базовый прогноз" value={base.balance}/>
      <Amount label="Обычно за месяц" value={result.monthly} signed/>
      {result.monthly !== base.monthly && <Amount label="Изменение за месяц" value={result.monthly-base.monthly} signed/>}
      {result.monthly < monthlyTarget ? <Amount label={`До ${money(monthlyTarget)} в месяц`} value={monthlyTarget-result.monthly}/> : <p className="positive">Обычный месяц даёт не менее {money(monthlyTarget)}</p>}
      {low ? <p className="deficit">{shortMonth(low.month)}: не хватит {money(-low.balance)} даже с учётом копилки.</p> : draw && <p className="caution">{shortMonth(draw.month)}: копилка уменьшится на {money(-draw.change)}.</p>}
      <details className="history">
        <summary>Прогноз по месяцам</summary>
        {result.schedule.map(m=><div key={m.month} className="scenario-month">
          <Amount label={longMonth(m.month)} value={m.change} signed/>
          {!!m.correction && <small>Особый график: {money(m.correction,true)}</small>}
          {!!m.need && <small>Ещё собрать: {money(m.need)}</small>}
          {!!m.once && <small>Покупка: {money(m.once)}</small>}
          <small>На конец: {money(m.balance)}</small>
        </div>)}
      </details>
    </section>}
    <p className="horizon-note">База — копилка сейчас и следующие полные месяцы без допдохода. Расчёт по регулярным планам, без процентов и остановки взносов у потолка фонда. Незакрытые суммы к сбору учитываются в месяце цели или покупки, текущие и просроченные — в первом месяце. Это не прогноз остатка карты по дням.</p>
    <button type="button" className="quiet standalone" onClick={()=>{setValues({}); setOptional(false); setOnce(''); setOffset(1); setMonths(3)}}>Сбросить сценарий</button>
  </div>
}

export function MonthHealth({view, stale}: {view: ReportPeriod; stale?: boolean}) {
  const monthlyTarget = savingsTarget(view)
  const health = monthHealth(view)
  const result = view.month_result
  if (!health || !result) return null
  const provisional = stale || health.pending
  const headline = provisional ? 'Итоги предварительные'
    : health.above ? `Сверх лимитов · ${money(health.above)}`
    : !result.closed && health.uncovered.length ? 'Есть непокрытые траты'
    : health.compared ? 'Без превышения лимитов' : 'Пока нет планов для сравнения'
  return <details className="surface plan-section month-health">
    <summary>Финансовое здоровье<small className={provisional || health.above ? 'caution' : ''}>{headline}</small></summary>
    <p className="horizon-note">{result.closed ? 'Месяц закрыт' : 'Месяц ещё не закрыт'} · {shortDate(result.start)} — {shortDate(result.through)}{health.partial && ' · неполный период'}</p>
    {!!result.pending_count && <p className="caution">Операций на разбор: {result.pending_count}</p>}
    {!!result.proposed_count && <p className="caution">Планов дохода на подтверждение: {result.proposed_count}</p>}
    {stale && <p className="caution">Сначала обновите данные и проверьте сверку.</p>}
    {health.over.length>0 && <section><h4>Выше плана · {money(health.above)}</h4>
      {health.over.map(r=><Amount key={r.id} label={r.name} value={r.delta}/>)}</section>}
    {health.under.length>0 && <section><h4>Ниже повседневных лимитов</h4>
      {health.under.map(r=><Amount key={r.id} label={r.name} value={-r.delta}/>)}
      <p className="horizon-note">Разница с планом, не свободные деньги.</p></section>}
    {health.uncovered.length>0 && <section><h4>{result.closed ? 'До закрытия не хватало' : 'Не покрыто в конвертах'}</h4>
      {health.uncovered.map(r=><Amount key={r.id} label={r.name} value={-r.gap}/>)}
      <p className="horizon-note">{result.closed ? 'До зачёта остатков при закрытии. Это не текущий долг.' : 'Сравнение с выделенными деньгами. Не прибавляйте к превышению лимитов.'}</p></section>}
    {!!health.changes.length && <section><h4>Что изменилось</h4>
      {health.changes.slice(0,3).map((row,i)=><Amount key={i} label={`${row.name} · ${row.delta>0?'больше':'меньше'}`} value={Math.abs(row.delta)}/>)}
      <p className="horizon-note">По сравнению с прошлым месяцем, с 1-го по {view.store_stats?.day}-е число обоих месяцев.</p></section>}
    <section><h4>Откуда накопления</h4>
      <Amount label="Из доходов" value={result.saved_minor}/>
      {result.closed && health.saved > monthlyTarget && <Amount label={`Сверх ${money(monthlyTarget)}`} value={health.saved-monthlyTarget}/>}
      {result.closed && <Amount label="Дополнительно при закрытии" value={result.closing_minor}/>}
      <p className="horizon-note">{result.closed ? 'Взносы без процентов и начального остатка.' : 'Сколько дополнительно уйдёт в копилку, станет известно при закрытии.'} Сравнение расходов учитывает возвраты и перераспределения, без фондов и целей.</p>
    </section>
  </details>
}
