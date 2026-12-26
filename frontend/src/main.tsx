import { StrictMode, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { request, type PlanData, type TimelineData } from './api'
import { AnnualCalendar, Plan, type PlanTab } from './plan'
import { Timeline } from './timeline'
import { SpendingGuide } from './outlook'
import { haptic } from './controls'
import './styles.css'
import './calendar.css'

function useData<T>(path: string) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const latestRequest = useRef(0)
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const version = ++latestRequest.current
    try {
      const result = await request<T>(path, 'GET', undefined, { signal })
      if (version === latestRequest.current && !signal?.aborted) {
        setData(result)
        setError('')
      }
    } catch (issue) {
      if (version !== latestRequest.current || signal?.aborted) return
      setError(issue instanceof Error && issue.name !== 'TimeoutError' ? issue.message : 'Сервер не ответил вовремя.')
    }
  }, [path])
  useEffect(() => {
    const controller = new AbortController()
    void refresh(controller.signal)
    return () => controller.abort()
  }, [refresh])
  return { data, error, refresh }
}

type Theme = 'light' | 'dark'

declare global {
  interface Window {
    waterfallTheme: {
      applyTheme: (theme: Theme) => void
    }
  }
}

const destinations = [
  ['calendar', 'Календарь', 'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM7 3v4m10-4v4M3 10h18M8 15h2m4 0h2'],
  ['budget', 'Бюджет', 'M4 6h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2ZM2 11h20M6 16h4'],
  ['funds', 'Фонды', 'M4 11h16v9H4zM3 7h18v4H3zM12 7v13M12 7C5 7 5 1 9 3c2 1 3 4 3 4Zm0 0c7 0 7-6 3-4-2 1-3 4-3 4Z'],
  ['accounts', 'Счета', 'M3 9h18L12 3 3 9Zm3 3v6m6-6v6m6-6v6M3 21h18'],
  ['reports', 'Отчёты', 'M4 3v18h17M9 16v-4m5 4V6m5 10V9'],
] as const

function PrivateView({section}:{section: 'calendar'|PlanTab}) {
  const rows={calendar:['Ближайшие платежи','Поступления'],budget:['Повседневные конверты','План месяца'],funds:['Общая копилка','Разовые цели','Фонды'],accounts:['Банковские счета'],reports:['Доходы','Расходы','Накопления'],bills:['Платежи по датам']}
  return <section className="surface private-view"><h2>Суммы скрыты</h2>
    {rows[section].map(label=><div className="plan-row" key={label}><span>{label}</span><strong>•••• ₽</strong></div>)}
    <p>Нажмите на глаз, чтобы вернуться к бюджету.</p>
  </section>
}

function nextSync() {
  const [h,m]=new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'}).split(':').map(Number)
  const now=h*60+m, slot=481+5*Math.max(0,Math.floor((now-481)/5)+1)
  return slot>1381?'завтра в 08:01':`${String(Math.floor(slot/60)).padStart(2,'0')}:${String(slot%60).padStart(2,'0')}`
}

const disclosures = new WeakMap<HTMLDetailsElement, Animation>()

function animateSummary(event: React.MouseEvent) {
  const summary = event.target instanceof Element && event.target.closest('summary')
  const panel = summary && summary.parentElement
  if (!(panel instanceof HTMLDetailsElement) || event.defaultPrevented || !panel.animate) return
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
  if (motion.matches) {
    disclosures.get(panel)?.cancel()
    disclosures.delete(panel)
    panel.removeAttribute('data-folding')
    panel.style.removeProperty('overflow')
    return
  }
  event.preventDefault()
  const from = panel.getBoundingClientRect().height
  const expanding = !panel.open || panel.hasAttribute('data-folding')
  disclosures.get(panel)?.cancel()
  panel.toggleAttribute('data-folding', !expanding)
  panel.open = expanding
  const to = panel.getBoundingClientRect().height
  panel.open = true
  const animation = panel.animate([{height: `${from}px`}, {height: `${to}px`}], {
    duration: expanding ? 220 : 175, easing: 'cubic-bezier(.22,.75,.22,1)',
  })
  disclosures.set(panel, animation)
  panel.style.overflow = 'hidden'
  const finish = () => {
    motion.removeEventListener?.('change', finish)
    if (disclosures.get(panel) !== animation) return
    panel.open = expanding
    panel.removeAttribute('data-folding')
    panel.style.removeProperty('overflow')
    disclosures.delete(panel)
    animation.cancel()
  }
  motion.addEventListener?.('change', finish)
  animation.onfinish = finish
  animation.oncancel = () => motion.removeEventListener?.('change', finish)
  haptic('select')
}

function App() {
  const [privateMode,hide]=useState(false)
  const [expanded,expand]=useState(false)
  const [page, setPage] = useState<'calendar' | PlanTab>('calendar')
  const [theme, setTheme] = useState<Theme>('light')
  const [preview, setPreview] = useState<{plan: PlanData; timeline: TimelineData}>()
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    void request<typeof preview>('/preview', 'GET', undefined, { signal }).then(result => {
      if (!signal.aborted && result?.plan?.envelopes && result.timeline?.windows) setPreview(result)
    }).catch(() => undefined)
    return () => controller.abort()
  }, [])
  const timeline = useData<TimelineData>('/timeline?days=45')
  const plan = useData<PlanData>('/plan')
  const refreshTimeline = timeline.refresh
  const refreshPlan = plan.refresh
  const hasBudgetData = Boolean(timeline.data || plan.data)
  const initialReadsDone = Boolean((timeline.data || timeline.error) && (plan.data || plan.error))
  const ready = hasBudgetData && initialReadsDone
  useEffect(() => {
    if (initialReadsDone) setPreview(undefined)
  }, [initialReadsDone, preview])
  const [reconnecting,setReconnecting] = useState(false)
  const reconnect = useCallback(async () => {
    setReconnecting(true)
    try { await Promise.all([refreshTimeline(),refreshPlan()]) }
    finally { setReconnecting(false) }
  }, [refreshTimeline,refreshPlan])
  useEffect(()=>{
    if (hasBudgetData || !initialReadsDone || reconnecting) return
    window.addEventListener('online',reconnect)
    return ()=>window.removeEventListener('online',reconnect)
  },[hasBudgetData,initialReadsDone,reconnecting,reconnect])
  const [demo, setDemo] = useState(false)
  const [syncError, setSyncError] = useState(false)
  const [attempt, retrySync] = useState(0)
  const [syncing, setSyncing] = useState(false)

  useEffect(() => {
    if (!ready || reconnecting) return
    const controller = new AbortController()
    const { signal } = controller
    setSyncing(true)
    async function syncBudget() {
      try {
        const { synced, demo: local } = await request<{ synced: boolean; demo?: boolean }>('/plan/sync', 'POST', undefined, { signal, opening: attempt===0 })
        if (!signal.aborted) {
          setDemo(Boolean(local))
          setSyncError(!synced && !local)
        }
        if ((synced || local || attempt) && !signal.aborted) {
          await Promise.allSettled([refreshTimeline(signal), refreshPlan(signal)])
        }
      } catch {
        if (!signal.aborted) setSyncError(true)
      } finally {
        if (!signal.aborted) setSyncing(false)
      }
    }
    void syncBudget()
    return () => controller.abort()
  }, [ready, reconnecting, refreshTimeline, refreshPlan, attempt])

  useEffect(() => {
    if (!ready || reconnecting) return
    const controller = new AbortController()
    let running = false
    async function refreshShared() {
      if (running || !navigator.onLine || document.hidden || document.querySelector('dialog[open]')) return
      running = true
      try {
        await Promise.all([refreshTimeline(controller.signal), refreshPlan(controller.signal)])
      } finally {
        running = false
      }
    }
    const timer = window.setInterval(refreshShared, 15000)
    window.addEventListener('focus', refreshShared)
    window.addEventListener('online', refreshShared)
    document.addEventListener('visibilitychange', refreshShared)
    window.addEventListener('budget-conflict', refreshSharedAfterClose)
    let conflict = false
    function refreshSharedAfterClose() {
      conflict = true
      if (!document.querySelector('dialog[open]')) afterClose()
    }
    function afterClose() {
      if (!conflict) return
      conflict = false
      void refreshShared()
    }
    window.addEventListener('budget-sheet-closed', afterClose)
    return () => {
      controller.abort()
      window.clearInterval(timer)
      window.removeEventListener('focus', refreshShared)
      window.removeEventListener('online', refreshShared)
      document.removeEventListener('visibilitychange', refreshShared)
      window.removeEventListener('budget-conflict', refreshSharedAfterClose)
      window.removeEventListener('budget-sheet-closed', afterClose)
    }
  }, [ready, reconnecting, refreshPlan, refreshTimeline])

  async function refreshAfterChange(synced?: boolean) {
    if (!demo && synced !== undefined) setSyncError(!synced)
    await Promise.all([refreshTimeline(), refreshPlan()])
  }
  useLayoutEffect(() => {
    window.waterfallTheme.applyTheme(theme)
  }, [theme])

  useEffect(() => {
    const telegram = window.Telegram?.WebApp
    const adjustTelegram = [
      () => telegram?.ready?.(),
      () => telegram?.expand?.(),
    ]
    for (const adjust of adjustTelegram) {
      try { adjust() } catch { /* Older Telegram clients may reject individual calls. */ }
    }
  }, [])

  function toggleTheme() {
    const next = theme === 'light' ? 'dark' : 'light'
    setTheme(next)
  }

  function open(destination: 'calendar' | PlanTab) {
    if (destination !== page) {
      haptic('select')
      expand(false)
      setPage(destination)
      window.scrollTo(0, 0)
    }
  }

  const section = page === 'bills' ? 'budget' : page
  const active = page === 'calendar' ? timeline : plan
  const calendarView = timeline.data ?? preview?.timeline
  const budgetView = plan.data ?? preview?.plan
  const currentTimeline = calendarView && budgetView && calendarView.budget_version === budgetView.budget_version && calendarView.as_of.startsWith(budgetView.year_month) ? calendarView : undefined
  const stale = Boolean(syncError || budgetView?.sync_failed || timeline.error || plan.error || !currentTimeline)
  const showingPreview = !active.data && !active.error && Boolean(preview)
  return (
    <div className="shell tabular-nums">
      <header className="app-head">
        <div className="app-title">
          <h1>{section === 'funds' ? 'Фонды и цели' : section === 'accounts' ? 'Счета и правила' : destinations.find(([key]) => key === section)?.[1]}</h1>
          {syncing ? <p className="background-sync" role="status">Синхронизация…</p> : plan.data?.last_sync_at && !privateMode && <button className="sync-stamp" type="button" aria-expanded={expanded} aria-label="Синхронизация" onClick={()=>expand(x=>!x)}>↻ {new Date(plan.data.last_sync_at).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'})}</button>}
        </div>
        <button type="button" className="theme-toggle" aria-label={privateMode?'Показать суммы':'Скрыть суммы'} aria-pressed={privateMode} onClick={()=>{hide(v=>!v); expand(false)}}>
          <svg width="21" height="21" aria-hidden="true" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.7" fill="none"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/>{privateMode && <path d="M3 3l18 18"/>}</svg>
        </button>
        <button className="theme-toggle" type="button" aria-label="Переключить тему"
          title={theme === 'light' ? 'Включить тёмную тему' : 'Включить светлую тему'} onClick={toggleTheme}>
          <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none"
            stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
            {theme === 'light' ? <path d="M20.9 13.1A8.9 8.9 0 0 1 10.9 3a9 9 0 1 0 10 10.1Z" /> :
              <><circle cx="12" cy="12" r="4" /><path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4m0-14.2-1.4 1.4M6.3 17.7l-1.4 1.4" /></>}
          </svg>
        </button>
      </header>
      <main onClick={animateSummary}>
        {demo && <p className="sync-info" role="status">Демо · вымышленные данные, без синхронизации</p>}
        {privateMode ? <PrivateView section={page}/> : <>
        {expanded && plan.data?.last_sync_at && <section className="sync-info surface empty">
          <p>Синхронизировано · {new Date(plan.data.last_sync_at).toLocaleString('ru-RU', {day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit', timeZone:'Europe/Moscow'})} МСК</p>
          Автоматически каждые 5 минут с 08:01 до 23:01 по времени бюджета. Ночью — при открытии или по команде /sync.
          <p>Следующая проверка: {nextSync()} МСК</p>
          <button type="button" disabled={syncing} className="quiet" onClick={()=>retrySync(v=>v+1)}>Обновить сейчас</button>
        </section>}
        {hasBudgetData && (syncError || plan.data?.sync_failed || timeline.error || plan.error) && (
          <section className="surface empty" role="alert">
            <p>Данные могут быть устаревшими. {active.error || (syncError || plan.data?.sync_failed ? 'Не удалось обновить Zenmoney.' : 'Одна из вкладок не обновилась.')}</p>
            <button type="button" className="quiet standalone" disabled={syncing} onClick={() => retrySync(v => v + 1)}>Повторить синхронизацию</button>
          </section>
        )}
        {!hasBudgetData && active.error && (
          <section className="surface empty" role="alert">
            <p>{active.error}</p>
            <button className="quiet standalone" type="button" disabled={reconnecting} onClick={reconnect}>{reconnecting ? 'Подключаюсь…':'Повторить'}</button>
          </section>
        )}
        {showingPreview && <p className="sync-info" role="status">Предпросмотр · обновляем суммы. Изменения пока недоступны.</p>}
        {!active.error && !active.data && !showingPreview && <section className="budget-placeholder" role="status">
          <span>Загрузка бюджета…</span>
          <div className="surface" aria-hidden="true"/><div className="surface" aria-hidden="true"/><div className="surface" aria-hidden="true"/>
        </section>}
        {page === 'calendar' && calendarView && (timeline.data || showingPreview) &&
          <div className="tab-content" key="calendar" inert={showingPreview}>
            {budgetView && currentTimeline && <SpendingGuide data={budgetView} timeline={currentTimeline} stale={stale} />}
            <Timeline data={calendarView} refresh={refreshAfterChange}
              annual={plan.data && <AnnualCalendar data={plan.data} refresh={refreshAfterChange} />}
              openAccounts={() => open('accounts')} /></div>}
        {page !== 'calendar' && budgetView && (plan.data || showingPreview) &&
          <div className="tab-content" key="plan" inert={showingPreview}><Plan timeline={currentTimeline} stale={stale} data={budgetView} refresh={refreshAfterChange} tab={page} setTab={open} /></div>}
        </>}
      </main>
      <nav className="dock" aria-label="Разделы">
        <span aria-hidden="true" className="dock-glider" style={{transform:`translateX(${destinations.findIndex(([key])=>key===section)*100}%)`}} />
        {destinations.map(([key, title, path]) => (
          <button type="button" key={key} aria-current={section === key ? 'page' : undefined}
            onClick={() => page === key ? window.scrollTo(0, 0) : open(key)}>
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d={path} /></svg>
            {title}
          </button>
        ))}
      </nav>
    </div>
  )
}

const root = document.getElementById('root')
if (root) createRoot(root).render(<StrictMode><App /></StrictMode>)
