import { readdirSync, readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import type { Envelope, TimelineEvent, PlanData, Goal } from './api'
import { calendarYear, commitments, monthHealth, simulate, shiftMonth } from './planning'
import { eventStatus } from './timeline'
import { fundRemaining, pace, spendable } from './plan'

const event: TimelineEvent = {
  id: 'bill:1:2026-12', date: '2026-12-04', name: 'Связь', amount_minor: -30000,
  kind: 'bill', status: 'covered_after_income', balance_minor: 200000, reliable: true,
  covered_on: '2026-12-02', paid: false, editable: true,
}

describe('Mini App text', () => {
  it('distinguishes future coverage, shortfall and optional income', () => {
    expect(eventStatus(event)).toBe('Покроется с 2 дек')
    expect(eventStatus({ ...event, status: 'shortfall' })).toBe('Дефицит')
    expect(eventStatus({ ...event, kind: 'income', status: 'expected', reliable: false })).toBe('Возможный доход')
  })

  it('keeps visual text free of emoji glyphs', () => {
    const source = new URL('.', import.meta.url)
    const components = readdirSync(source).filter((entry) => entry.endsWith('.tsx'))
    for (const component of components) {
      const text = readFileSync(new URL(component, source), 'utf8')
      expect(text).not.toMatch(/[\p{Extended_Pictographic}\p{Regional_Indicator}\uFE0F]/u)
    }
  })
})

describe('fund contribution still needed this month', () => {
  const fund: Envelope = {
    id: 19, name: 'Подарки', slug: 'gifts_flowers', layer: 'sinking_fund', is_active: true,
    control_mode: 'accumulating', monthly_plan_minor: 300000, allocated_minor: 100000,
    available_minor: 470000, spent_minor: 0, fund_limit_minor: 500000, due_day: null,
    annual_target_minor: null, weekly_remaining_minor: null,
  }
  it('limits the next contribution to available space', () => {
    expect(fundRemaining(fund)).toBe(30000)
    expect(fundRemaining({...fund, available_minor: 530000})).toBe(0)
    expect(fundRemaining({...fund, is_active:false})).toBe(0)
  })
  it('does not refill spent monthly contributions or count them twice', () => {
    expect(fundRemaining({...fund, fund_limit_minor:null})).toBe(200000)
    expect(fundRemaining({...fund, allocated_minor:300000, spent_minor:50000})).toBe(0)
    expect(fundRemaining({...fund, plan_snapshot_minor:105000})).toBe(5000)
  })
})

describe('daily spending pace',()=>{
  const period={year_month:'2026-12',next_income_date:'2026-12-18',week_end_date:'2026-12-20',month_end_date:'2026-12-31',month_result:{start:'2026-12-03',through:'2026-12-16',income_minor:0,saved_minor:0,interest_minor:0,goal_spent_minor:0,closing_minor:0}}
  const item={is_active:true,allocated_minor:40000,monthly_plan_minor:80000,spent_minor:30000,available_minor:10000} as Envelope
  it('respects the income boundary and the first tracked day',()=>{
    expect(pace(item,period)).toMatchObject({daily:5000,average:2143,end:'2026-12-17',tone:'ahead'})
    expect(pace({...item,available_minor:0},period)?.tone).toBe('empty')
    expect(pace({...item,is_active:false},period)).toBeNull()
  })
  it('uses the weekly allowance and weekly spending together',()=>{
    expect(pace({...item,weekly_remaining_minor:600,weekly_spent_minor:12000},period)).toMatchObject({daily:300,average:4000,tone:'low'})
  })
})

it('counts an exceptional month once and never outside the forecast window',async()=>{
  const {savingsScenario}=await import('./plan')
  const plan={year_month:'2026-12',expected_reliable_income_minor:14000000,expected_optional_income_minor:3000000,
    envelopes:[{is_active:true,monthly_plan_minor:8000000}],goals:[],savings_balance_minor:10000,
    forecast_adjustments:{'2026-12':400000,'2027-01':750000,'2027-04':-200000}} as unknown as import('./api').PlanData
  expect(savingsScenario(plan,3,true,false)).toEqual({monthly:9000000,missing:0,adjustment:750000,balance:27760000})
  expect(savingsScenario(plan,6,false,true).adjustment).toBe(550000)
})


it('never offers an unfunded weekly target as real money',()=>{
  const empty={spent_minor:0,allocated_minor:0,available_minor:0,weekly_remaining_minor:600000} as Envelope
  expect(spendable(empty)).toBe(0)
  expect(spendable({...empty,spent_minor:4198,available_minor:-4198,weekly_remaining_minor:595802})).toBe(-4198)
  expect(spendable({...empty,allocated_minor:10000,available_minor:10000,weekly_remaining_minor:5000})).toBe(5000)
})

it('separates funded daily estimates, weekly limits and protected reserves',async()=>{
  const {outlook,purchaseCheck}=await import('./outlook')
  const food={id:1,is_active:true,layer:'daily',allocated_minor:110000,spent_minor:10000,available_minor:100000,weekly_remaining_minor:12000,weekly_spent_minor:5000,monthly_plan_minor:110000} as Envelope
  const fund={...food,id:2,layer:'sinking_fund',weekly_remaining_minor:null,available_minor:800000} as Envelope
  const data={month_result:{start:'2026-12-01',through:'2026-12-10'},week_end_date:'2026-12-13',month_end_date:'2026-12-31',envelopes:[food,fund,{...food,id:3,layer:'mandatory'},{...food,is_active:false}]} as unknown as import('./api').PlanData
  expect(outlook(data)).toMatchObject({limit:3000,balance:100000,projection:79000})
  expect(purchaseCheck(food,30000)).toMatchObject({left:70000,weeklyOver:18000,missing:0})
  expect(purchaseCheck(fund,800050)).toMatchObject({left:-50,weeklyOver:0,missing:50})
  expect(outlook({...data,envelopes:[food,{...food,allocated_minor:0,spent_minor:99900,available_minor:-99900,weekly_remaining_minor:0}]}).limit).toBe(100)
  expect(outlook({...data,month_result:undefined}).projection).toBeNull()
})

it('uses the next unpaid real date and never invents the cancelled session',async()=>{
  const {paymentDay}=await import('./outlook')
  const item={id:2,due_day:7,period_override_minor:750000} as Envelope
  const timeline={windows:[{events:[{...event,id:'bill:2:2027-01:0',date:'2027-01-25',due_on:'2027-01-25'}]}]} as unknown as import('./api').TimelineData
  expect(paymentDay(item,'2027-01',timeline)).toBe('2027-01-25')
  expect(paymentDay(item,'2027-01')).toBeNull()
  expect(paymentDay({...item,period_override_minor:undefined,due_day:31},'2027-02')).toBe('2027-02-28')
})


const newYear = {
  year_month:'2026-12', savings_balance_minor: 1_000_000,
  expected_reliable_income_minor: 15_047_000, expected_optional_income_minor: 3_000_000,
  planning_income: [{id:1, name:'Аренда', expected_amount_minor:5_500_000, is_reliable:true}],
  forecast_adjustments: {'2027-01':750_000},
  envelopes: [
    {id:1, is_active:true, layer:'mandatory', slug:'health_fixed', name:'Здоровье', monthly_plan_minor:1_500_000},
    {id:2, is_active:true, layer:'mandatory', name:'ЖКХ', monthly_plan_minor:600_000},
    {id:3, is_active:true, layer:'daily', name:'Остальные', monthly_plan_minor:6_540_000},
    {id:4, is_active:false, layer:'daily', monthly_plan_minor:1_000_000},
  ], goals:[],
} as unknown as PlanData

describe('planning in kopecks',()=>{
  const goal = {id:2,name:'Подарки',target_month:'2027-03',preferred_day:8,status:'active',target_amount_minor:400_000,
    spent_minor:40_000, funded_minor:100_001} as Goal
  const data = {...newYear, goals:[goal,{...goal,id:3,status:'funded' as const,funded_minor:400_000},
    {...goal,id:4,status:'cancelled' as const}, {...goal,id:5,status:'completed' as const}, {...goal,id:6,spent_minor:400_000}],
    planned_expenses:[{name:'Страховка',date:'2027-01-02',amount_minor:40_000,reserved_minor:21_009}]}
  it('displays the unpaid part only; a funded purchase needs no second deposit',()=>{
    const year = calendarYear(data,data.year_month)
    expect(year).toHaveLength(12)
    expect(year[11].month).toBe('2027-11')
    expect(year[3]).toMatchObject({due:720_000, missing:299_999, rate:150_000})
    expect(year[3].items[0].date).toBe('2027-03-08')
    expect(year[1]).toMatchObject({due:40_000,missing:18_991,rate:null})
    expect(shiftMonth('2027-12',1)).toBe('2028-01')
  })
  it('subtracts reserves once, including overdue items only in the first month',()=>{
    const plan = {...data,goals:[...data.goals,{...goal,id:7,target_month:'2026-11'}]}
    expect(commitments(plan)).toHaveLength(4)
    expect(calendarYear(plan,'2026-12')[0].missing).toBe(299_999)
    expect(calendarYear(plan,'2027-01')[0].missing).toBe(18_991)
    const full = simulate(plan,{months:3,goals:true,optional:false})
    expect(full.schedule.map(m=>m.need)).toEqual([318_990,0,299_999])
    expect(full.balance).toBe(1_000_000 + 3*6_407_000 + 750_000 - 618_989)
    expect(simulate(plan,{months:3,goals:false,optional:false}).schedule[0].need).toBe(18_991)
  })
  it('simulates several changes, an optional income and a single purchase, without mutating data',()=>{
    const before = structuredClone(newYear)
    const result = simulate(newYear,{months:3,goals:true,optional:true,values:{'income:1':'50000','limit:2':'6200,01'},purchase:{offset:2,value:'3000'}})
    expect(result.monthly).toBe(8_886_999)
    expect(result.schedule.map(m=>m.change)).toEqual([9_636_999,8_586_999,8_886_999])
    expect(result.balance).toBe(28_110_997)
    expect(newYear).toEqual(before)
  })
  it('keeps the fixed single visit unchanged even when trying a new recurring price',()=>{
    const result = simulate(newYear,{months:2,optional:false,goals:true,values:{'limit:1':'0'}})
    expect(result.schedule.map(m=>m.change)).toEqual([7_157_000,7_907_000])
  })
  it('accepts zero, handles partial input, and rejects invalid amounts instead of silently ignoring them',()=>{
    const run = (value:string)=>simulate(newYear,{months:1,goals:true,optional:false,values:{'income:1':value}})
    expect(run('0').monthly).toBe(907_000)
    expect(run('').monthly).toBe(6_407_000)
    for (const value of ['-2','0,001','не число','9007199254740991','1,']) expect(()=>run(value)).toThrow()
  })
  it('flags a costly month even when the annual balance stays positive',()=>{
    const plan = {...newYear, goals:[{...goal, target_month:'2027-01',target_amount_minor:9_000_000,spent_minor:0,funded_minor:0}]}
    expect(calendarYear(plan,'2026-12')[1].shortfall).toBe(1_843_000)
    const result = simulate(plan,{months:12,goals:true,optional:false})
    expect(result.schedule[0].balance).toBe(-843_000)
    expect(result.balance).toBeGreaterThan(0)
  })
  it('uses the real monthly limit, not funding or regular settings, and excludes funds from overspending',()=>{
    const row={...newYear.envelopes[2],plan_snapshot_minor:40000,allocated_minor:20000,spent_minor:30000}
    const health=monthHealth({month_result:{start:'2026-12-03',through:'2026-12-20',pending_count:2,saved_minor:300,closing_minor:200,interest_minor:900},
      envelopes:[row,{...row,layer:'sinking_fund',spent_minor:500000},{...row,id:7,layer:'mandatory',spent_minor:50000},
        {...row,id:8,has_month_plan:false,spent_minor:90000}]} as unknown as PlanData)!
    expect(health).toMatchObject({compared:2,partial:true,pending:true,saved:500,above:10000})
    expect(health.under[0].delta).toBe(-10000)
    expect(health.uncovered.map(item=>item.gap)).toEqual([-10000])
    expect(health.changes).toHaveLength(0)
  })
})
