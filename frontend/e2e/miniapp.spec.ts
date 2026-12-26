import { expect, test, type Page } from '@playwright/test'
import type { Envelope, Goal, PlanData, TimelineData, TimelineEvent } from '../src/api'

test.beforeEach(async ({ page }) => {
  await page.route('**/api/preview', route => route.fulfill({ status: 204 }))
})

const bill = {
  id: 'bill:1:2026-12',
  date: '2026-12-08',
  due_on: '2026-12-04',
  overdue: true,
  name: 'Мобильная связь',
  description: 'Мобильная связь по тарифу',
  amount_minor: -4_500,
  balance_minor: 25_500,
  kind: 'bill',
  status: 'covered',
  reliable: false,
  covered_on: null,
  paid: false,
  editable: true,
} satisfies TimelineEvent

const timeline = {
  as_of: '2026-12-08',
  through: '2027-01-22',
  gateway_balance_minor: 30_000,
  gateway_account_title: 'Накопительный счет · Банк А',
  gateway_account_institution: 'Банк А',
  available_gateway_minor: 30_000,
  minimum_balance_minor: 22_027,
  minimum_balance_date: '2026-12-11',
  minimum_balance_event_name: 'Сервер',
  daily_monthly_budget_minor: 4_210_000,
  pending_review_count: 0,
  first_gap: null,
  windows: [{
    start_date: '2026-12-08',
    end_date: '2026-12-17',
    next_income_name: 'Аренда',
    next_income_date: '2026-12-18',
    daily_reserve_minor: 14_001,
    ending_balance_minor: 7_999,
    events: [
      bill,
      { ...bill, id: 'bill:2:2026-12', date: '2026-12-11', due_on: '2026-12-11',
        overdue: false, name: 'Сервер', balance_minor: 22_027, amount_minor: -3_473 },
      { ...bill, id: 'income:5:2026-12', date: '2026-12-12', due_on: '2026-12-12',
        kind: 'income', status: 'expected', overdue: false, name: 'Доп. доход', balance_minor: 22_000,
        amount_minor: 3_000_000 },
    ],
  }, {
    start_date: '2026-12-18', end_date: '2027-01-22', daily_reserve_minor: 0,
    ending_balance_minor: 7_999, events: [], next_income_name: null, next_income_date: null,
  }],
} satisfies TimelineData

const plan = {
  year_month: '2026-12',
  week_end_date: '2026-12-13', month_end_date: '2026-12-31',
  next_income_date: '2026-12-18', next_income_name: 'Аренда', net_reimbursement_minor: 0,
  expected_reliable_income_minor: 15_047_000,
  expected_optional_income_minor: 3_000_000,
  envelopes: [{
    id: 3, slug: 'pharmacy', name: 'Аптека и врачи', layer: 'sinking_fund',
    description: 'Лекарства, анализы, врачи и ветклиника (копится из месяца в месяц)',
    monthly_plan_minor: 100_000, available_minor: 42_000, allocated_minor: 42_000,
    spent_minor: 0, due_day: null, is_active: true, control_mode: 'monthly',
    weekly_remaining_minor: null, annual_target_minor: 1_200_000,
  }],
  goals: [],
  accounts: [],
  merchant_rules: [],
  fund_history: [],
  reimbursement_transfers: [],
  pending_reimbursement_minor: 0,
} satisfies PlanData

function gate() {
  let open!: () => void
  const wait = new Promise<void>(resolve => { open = resolve })
  return { open, wait }
}

async function waitForRender(page: Page) {
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
}

async function installTelegramFixture(page: Page, colorScheme: 'light' | 'dark' | null = 'dark', hasBackground = true) {
  await page.route('https://telegram.org/**', route => route.fulfill({ body: '' }))
  await page.addInitScript(({ initialTheme, hasBackground }) => {
    const calls: Record<string, string[]> = {}
    const record = (method: string, value = 'called') => { (calls[method] ??= []).push(value) }
    const mock = {
      initData: 'browser-fixture',
      colorScheme: initialTheme ?? undefined,
      themeParams: hasBackground ? { bg_color: '#171717' } : {},
      ready: () => record('ready'),
      expand: () => record('expand'),
      setHeaderColor: (value: string) => record('header', value),
      setBackgroundColor: (value: string) => record('background', value),
      setBottomBarColor: (value: string) => record('bottomBar', value),
      onEvent(event: string, callback: EventListener) { window.addEventListener(event, callback) },
      offEvent(event: string, callback: EventListener) { window.removeEventListener(event, callback) },
    }
    Object.assign(window, { Telegram: { WebApp: mock }, telegramCalls: calls })
    window.addEventListener('fixture-light-theme', () => {
      mock.colorScheme = 'light'
      mock.themeParams = { bg_color: '#ffffff' }
      window.dispatchEvent(new Event('themeChanged'))
    })
    window.addEventListener('fixture-android-theme', () => {
      mock.colorScheme = 'light'
      mock.themeParams = { bg_color: '#17212b' }
      window.dispatchEvent(new Event('themeChanged'))
    })
  }, { initialTheme: colorScheme, hasBackground })
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: timeline }))
  await page.route('**/api/plan', route => route.fulfill({ json: plan }))
  await page.route('**/api/plan/sync', route => route.fulfill({ json: { synced: false } }))
}

test('both tabs load before Zenmoney and refresh in place after synchronization', async ({ page }) => {
  await installTelegramFixture(page)
  const releaseSync = gate()
  let synchronized = false
  let timelineGets = 0
  let planGets = 0
  let posts = 0
  await page.route('**/api/timeline?days=45', route => {
    timelineGets += 1
    return route.fulfill({ json: {
      ...timeline, pending_review_count: synchronized ? 0 : 2,
    } })
  })
  await page.route('**/api/plan', route => {
    planGets += 1
    return route.fulfill({ json: {
      ...plan,
      envelopes: plan.envelopes.map(item => ({
        ...item,
        allocated_minor: synchronized ? 50_000 : 42_000,
        available_minor: synchronized ? 50_000 : 42_000,
      })),
    } })
  })
  await page.route('**/api/plan/sync', async route => {
    posts += 1
    expect(route.request().method()).toBe('POST')
    await releaseSync.wait
    synchronized = true
    await route.fulfill({ json: { synced: true } })
  })
  await page.goto('/')
  await expect(page.getByText('Синхронизация…')).toBeVisible()
  const reviewRow = page.getByRole('listitem').filter({ hasText: 'Разобрать в Telegram' })
  await expect(reviewRow.getByText('Разобрать в Telegram', { exact: true })).toBeVisible()
  await expect(reviewRow.getByText('2', { exact: true })).toBeVisible()
  await expect(page.getByText('Подписки')).toHaveCount(0)
  await expect.poll(() => [timelineGets, planGets, posts]).toEqual([1, 1, 1])
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const fund = page.getByRole('button', { name: /Аптека и врачи/ })
  await expect(fund.locator('.tile-amount')).toHaveText('420 ₽')
  await expect(fund).toContainText(/1\s000 ₽\/мес/)
  await expect(page.getByText('Загрузка бюджета…')).toHaveCount(0)
  releaseSync.open()
  await expect(fund.locator('.tile-amount')).toHaveText('500 ₽')
  await expect(fund).toContainText(/1\s000 ₽\/мес/)
  await expect(page.getByText('Синхронизация…')).toBeHidden()
  await page.getByRole('button', { name: 'Календарь' }).click()
  await expect(reviewRow).toHaveCount(0)
  expect([timelineGets, planGets, posts]).toEqual([2, 2, 1])
})

test('calendar shows only actionable items and opens the bill from the action list', async ({ page }) => {
  await installTelegramFixture(page)
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: {
    ...timeline,
    net_reimbursement_minor: -52_000,
    pending_review_count: 2,
    windows: [{ ...timeline.windows[0], events: [
      ...timeline.windows[0].events,
      { ...bill, id: 'bill:later', name: 'Поздний счёт', date: '2026-12-12', due_on: '2026-12-12', overdue: false },
      { ...bill, id: 'bill:paid', name: 'Оплаченный счёт', paid: true, status: 'paid' },
      { ...bill, id: 'bill:reserved', name: 'Копилка', status: 'reserved' },
    ] }],
  } }))
  await page.goto('/')
  const actions = page.getByRole('region', { name: 'Ближайшие действия' })
  const reviewRow = actions.getByRole('listitem').filter({ hasText: 'Разобрать в Telegram' })
  await expect(reviewRow.getByText('Разобрать в Telegram', { exact: true })).toBeVisible()
  await expect(reviewRow.getByText('2', { exact: true })).toBeVisible()
  const repayment = actions.getByRole('button', { name: /Вернуть на счёт расходов.*520 ₽/ })
  await expect(repayment).toBeVisible()
  await expect(actions.getByRole('button')).toHaveCount(3)
  await expect(actions.getByRole('button', { name: /Мобильная связь/ })).toBeVisible()
  await actions.getByRole('button', { name: /Сервер/ }).click()
  const sheet = page.getByRole('dialog', { name: 'Сервер' })
  await expect(sheet.getByRole('button', { name: 'Перенести' })).toBeDisabled()
  await expect(sheet.getByRole('button', { name: 'Добавить разовый расход' })).toHaveCount(0)
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await repayment.click()
  await expect(page.getByRole('button', { name: 'Счета' })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('heading', { name: 'Счета', exact: true })).toBeVisible()

  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: { ...timeline, windows: [] } }))
  await page.reload()
  await expect(page.getByText('Денег хватит на все счета на 45 дней')).toBeVisible()
  await expect(actions).toHaveCount(0)
})

test('both screens fit on 360px, explain the budget, and reset the chosen theme on reopen', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  await installTelegramFixture(page)
  await page.addInitScript(() => localStorage.setItem('waterfall-theme', 'light'))
  await page.goto('/')
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  await expect(page.locator('html')).toHaveCSS('--canvas', '#f4f6f9')
  expect(await page.evaluate(() => localStorage.getItem('waterfall_theme_manual_v3'))).toBeNull()
  await expect(page.getByText('Просрочено · Обеспечено')).toBeVisible()
  await expect(page.locator('.summary').getByRole('heading', { name: 'Накопительный счет · Банк А' })).toBeVisible()
  await expect(page.getByText('станет 255 ₽')).toBeVisible()
  await expect(page.getByText('станет 220 ₽')).toBeVisible()
  await expect(page.locator('.cashflow-state')).toContainText('Минимум на счёте: 220 ₽ (11 дек, после операции «Сервер»)')
  await expect(page.getByText('Минимальный запас')).toHaveCount(0)
  await expect(page.getByRole('button', { name: /Доп\. доход/ })).toContainText('не в прогнозе')
  await expect(page.getByText(/На карту \(на 10 дн\.\):.*140 ₽/)).toBeVisible()
  await expect(page.getByText(/Остаток Шлюза к 17 дек:.*80 ₽/)).toBeVisible()
  await expect(page.getByText(/На карту \(на \d+/)).toHaveCount(1)
  await expect(page.getByRole('heading', { name: '8 дек — 17 дек' })).toBeVisible()
  await expect(page.getByText(/до аренды 18 дек|до конца прогноза/i)).toHaveCount(0)
  await expect(page.getByText('Денег хватит на все счета на 45 дней')).toBeVisible()
  await expect(page.getByText('Счетов и поступлений нет')).toBeVisible()
  await expect(page.locator('.timeline-list time[datetime="2026-12-04"]')).toHaveText('4 дек')
  await expect(page.locator('.summary strong').first()).toHaveCSS('font-variant-numeric', 'tabular-nums')
  await expect(page.locator('.summary')).toHaveCSS('position', 'static')
  const fit = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
  expect(await fit()).toBe(true)
  const plain = () => page.locator('body').innerText()
  expect(await plain()).not.toMatch(/\p{Extended_Pictographic}/u)
  const nativeCalls = () => page.evaluate(() => {
    const calls = (window as Window & { telegramCalls?: Record<string, string[]> }).telegramCalls ?? {}
    return Object.fromEntries(Object.entries(calls).map(([method, values]) => [
      method, method === 'ready' || method === 'expand' ? values.length : [...new Set(values)],
    ]))
  })
  await expect.poll(nativeCalls).toEqual(expect.objectContaining({
    ready: expect.any(Number), expand: expect.any(Number), header: ['#f4f6f9'], background: ['#f4f6f9'], bottomBar: ['#ffffff'],
  }))
  const startupCalls = await nativeCalls()
  await page.locator('.timeline-list').getByRole('button', { name: /Мобильная связь/ }).click()
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByText(bill.description)).toBeVisible()
  expect(await sheet.evaluate(el => el.getAnimations({ subtree: true }).length)).toBeGreaterThan(0)
  await page.getByRole('button', { name: 'Закрыть' }).click()
  await expect(page.locator('dialog[data-closing][open]')).toHaveCount(1)
  await expect(sheet).toHaveCount(0)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Накопительные фонды' })).toBeVisible()
  const fund = page.getByRole('button', { name: /Аптека и врачи/ })
  await fund.click()
  await sheet.getByText('Что входит в фонд').click()
  await expect(sheet.getByText(plan.envelopes[0].description)).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(sheet).toHaveCount(0)
  expect(await fit()).toBe(true)
  await page.evaluate(() => window.dispatchEvent(new Event('fixture-light-theme')))
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  const theme = page.getByRole('button', { name: 'Переключить тему' })
  await expect(theme.locator('svg')).toHaveCount(1)
  await expect(theme).toHaveText('')
  await theme.click()
  await expect(page.locator('html')).toHaveCSS('color-scheme', 'dark')
  expect(await page.evaluate(() => localStorage.getItem('waterfall_theme_manual_v3'))).toBeNull()
  await expect.poll(nativeCalls).toEqual(expect.objectContaining({
    ready: startupCalls.ready, expand: startupCalls.expand, header: ['#f4f6f9', '#111827'],
    background: ['#f4f6f9', '#111827'], bottomBar: ['#ffffff', '#1a2435'],
  }))
  await page.reload()
  await page.evaluate(() => window.dispatchEvent(new Event('fixture-light-theme')))
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  await page.getByRole('button', { name: 'Бюджет' }).click()
  await page.getByRole('button', { name: 'Счета' }).click()
  await page.getByText('Настройки счетов').click()
  await page.getByRole('button', { name: 'Роли счетов' }).click()
  await expect(sheet).toBeVisible()
  expect(await fit()).toBe(true)
  expect(await plain()).not.toMatch(/\p{Extended_Pictographic}/u)
  expect(errors).toEqual([])
})

test('no screen exposes escape sequences in text or generated content', async ({ page }) => {
  await installTelegramFixture(page)
  await page.route('**/api/plan', route => route.fulfill({ json: {
    ...plan,
    net_reimbursement_minor: -52_000,
    accounts: [{
      id: 1, title: 'Повседневная карта', institution: 'Банк А',
      current_balance_minor: 52_000, is_archived: false,
      bindings: [{ role: 'daily_card', is_primary: true }],
      balance_audit: {
        bank_minor: 52_000, budget_minor: 52_000, difference_minor: 0,
        status: 'reimbursement_pending', components_minor: { reimbursement: 52_000 },
      },
    }],
  } }))
  await page.goto('/')
  await expect(page.locator('.summary')).toBeVisible()
  const assertNoEscapes = async () => {
    const rendered = await page.evaluate(() => [
      document.body.innerText,
      ...Array.from(document.body.querySelectorAll('*')).flatMap(element =>
        ['::before', '::after'].map(pseudo => getComputedStyle(element, pseudo).content)),
    ].join('\n'))
    expect(rendered).not.toMatch(/\\(?:2194|fe0e|u)/i)
  }
  await assertNoEscapes()
  await page.getByRole('button', { name: 'Бюджет' }).click()
  await expect(page.getByRole('heading', { name: 'План месяца' })).toBeVisible()
  await assertNoEscapes()
  await page.getByRole('button', { name: 'Платежи по датам' }).click()
  await assertNoEscapes()
  await page.getByRole('button', { name: 'Счета' }).click()
  await expect(page.getByText(/Вернуть на счёт расходов.*520 ₽/)).toBeVisible()
  await assertNoEscapes()
})

test('system color scheme is ignored when Telegram has no theme', async ({ page }) => {
  await installTelegramFixture(page, null, false)
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/')
  await expect(page.locator('html')).toHaveCSS('color-scheme', 'light')
  await page.emulateMedia({ colorScheme: 'light' })
  await expect(page.locator('html')).toHaveCSS('color-scheme', 'light')
})

test('Android Telegram stays light on first paint and after data and a conflicting SDK event', async ({ page }) => {
  await installTelegramFixture(page, 'light', false)
  await page.emulateMedia({ colorScheme: 'light' })
  await page.addInitScript(() => localStorage.setItem('waterfall-theme-preference-v2', 'light'))
  const launch = new URLSearchParams({ tgWebAppThemeParams: JSON.stringify({ bg_color: '#17212b' }) })
  const bundle = gate()
  const response = gate()
  await page.route('**/assets/index-*.js', async route => {
    await bundle.wait
    await route.continue()
  })
  await page.route('**/api/timeline?days=45', async route => {
    await response.wait
    await route.fulfill({ json: timeline })
  })
  try {
    await page.goto(`/#${launch}`, { waitUntil: 'commit' })
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
    await expect(page.locator('html')).toHaveCSS('background-color', 'rgb(244, 246, 249)')
  } finally {
    bundle.open()
  }
  try {
    await expect(page.getByText('Загрузка бюджета…')).toBeVisible()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
    await page.evaluate(() => history.replaceState(null, '', '/'))
  } finally {
    response.open()
  }
  await expect(page.getByText('Денег хватит на все счета на 45 дней')).toBeVisible()
  await page.evaluate(() => window.dispatchEvent(new Event('fixture-android-theme')))
  await waitForRender(page)
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  expect(await page.evaluate(() => localStorage.getItem('waterfall_theme_manual_v3'))).toBeNull()
  await page.evaluate(() => window.dispatchEvent(new Event('fixture-light-theme')))
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
})

test('reduced motion opens and closes the sheet without animating', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await installTelegramFixture(page)
  await page.goto('/')
  await page.locator('.timeline-list').getByRole('button', { name: /Мобильная связь/ }).click()
  const sheet = page.getByRole('dialog')
  await expect(sheet).toBeVisible()
  expect(await sheet.evaluate(el => el.getAnimations({ subtree: true }).length)).toBe(0)
  await page.keyboard.press('Escape')
  await expect(sheet).toHaveCount(0)
})

test('cashflow shortfall gives the date, amount and next step in the gateway summary', async ({ page }) => {
  await installTelegramFixture(page)
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: {
    ...timeline, minimum_balance_minor: -123_456,
    first_gap: { date: '2026-12-11', amount_minor: 123_456 },
  } }))
  await page.goto('/')
  const status = page.locator('.summary').getByRole('status')
  await expect(status).toContainText(/Не хватит 1\s235 ₽ к 11 дек/)
  await expect(status).toContainText('Проверьте сроки платежей и запланированные поступления.')
})

test('calendar skips past payments and shows actual balances for payments today', async ({ page }) => {
  await installTelegramFixture(page)
  const data = structuredClone<TimelineData>(timeline)
  data.gateway_reserved_minor = 8_000
  data.gateway_reserved_items = [
    { name: 'Подарки', amount_minor: 6_000 }, { name: 'Подписки', amount_minor: 2_000 },
  ]
  data.available_gateway_minor = 22_000
  data.windows[0].events.push(
    { ...bill, id: 'bill:4:2026-12', name: 'Вчерашняя оплата', date: '2026-12-07',
      due_on: '2026-12-07', description: null, paid: true, editable: false, status: 'paid', overdue: false },
    { ...bill, id: 'bill:5:2026-12', name: 'Сегодняшняя оплата', date: '2026-12-08',
      due_on: '2026-12-08', description: null, paid: true, editable: false, status: 'paid', overdue: false },
  )
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: data }))
  await page.goto('/')
  const split = page.locator('.cashflow-available')
  await expect(split.locator('dt > span')).toHaveText(['На оплату ближайших счетов', 'Отложено (не трогаем)'])
  await expect(split.locator('dd')).toHaveText(['220 ₽', '80 ₽'])
  await expect(split.getByText('Подарки, Подписки')).toBeVisible()
  await expect(split.locator('strong').first()).toHaveCSS('white-space', 'nowrap')
  await expect(page.getByRole('button', { name: /Вчерашняя оплата/ })).toHaveCount(0)
  const today = page.getByRole('button', { name: /Сегодняшняя оплата/ })
  await expect(today).toContainText('остаток 255 ₽')
  await expect(page.locator('.window-summary').first()).toContainText('На карту (на 10 дн.): 140 ₽')
  await today.click()
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByText('Что это')).toHaveCount(0)
  await expect(sheet.getByRole('button', { name: 'Перенести' })).toHaveCount(0)
})

test('calendar explains the forecast and preserves bill, income and expense changes', async ({ page }) => {
  await installTelegramFixture(page)
  const server: TimelineData = structuredClone(timeline)
  const first = server.windows[0]
  const second = server.windows[1]
  first.start_date = '2026-12-08'
  first.end_date = first.start_date
  const vps = Object.assign(first.events[0], {
    name: 'Подписки',
    description_items: ['Облако — 700 ₽/мес', 'Копилка на годовые — 600 ₽/мес'],
  })
  const income: TimelineEvent = {
    ...bill, id: 'income:3:2026-12', kind: 'income', name: 'Аренда',
    description: 'Оплата аренды от арендатора', overdue: false, date: '2026-12-18', due_on: null,
    status: 'expected', amount_minor: 6_000_000, reliable: true,
  }
  second.events.push(income)
  server.available_gateway_minor = 27_000
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: server }))
  await page.route('**/api/timeline/events/*/*', async route => {
    expect(route.request().method()).toBe('POST')
    const [id, method] = new URL(route.request().url()).pathname.split('/').slice(-2)
    const event = server.windows.flatMap(window => window.events).find(item => item.id === decodeURIComponent(id))!
    if (method === 'reschedule') {
      const { date } = route.request().postDataJSON()
      Object.assign(event, { date, due_on: event.kind === 'bill' ? date : null, overdue: false })
    } else {
      expect(method).toBe('mark-paid')
      Object.assign(event, { paid: true, editable: false, status: 'paid' })
    }
    await route.fulfill({ json: server })
  })
  await page.route('**/api/timeline/expenses', async route => {
    expect(route.request().method()).toBe('POST')
    const expense = route.request().postDataJSON()
    expect(expense).toEqual({ name: 'Внезапный ремонт', date: '2026-12-08', amount_minor: 25_000 })
    server.minimum_balance_minor -= expense.amount_minor
    server.first_gap = { date: expense.date, amount_minor: -server.minimum_balance_minor }
    first.ending_balance_minor -= expense.amount_minor
    first.events.push({ ...bill, ...expense, due_on: null, overdue: false, id: 'expense:1', kind: 'expense',
      amount_minor: -expense.amount_minor, balance_minor: first.ending_balance_minor, status: 'shortfall' })
    await route.fulfill({ status: 201, json: server })
  })

  await page.goto('/')
  await expect(page.getByText('На оплату ближайших счетов', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: /Сегодня, 8 дек/ })).toBeVisible()
  await page.getByRole('button', { name: 'Как считается?' }).click()
  const sheet = page.getByRole('dialog')
  await expect(sheet.locator('dt')).toHaveText(['Деньги на Шлюзе', 'Что отложено', 'Минимум на счёте'])
  await expect(sheet.getByText(/Минимум показывает самый низкий остаток за этот срок/)).toBeVisible()
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await expect(sheet).toHaveCount(0)

  for (const { event, newDate, action, status } of [
    { event: vps, newDate: '2026-12-10', action: 'Отметить оплату', status: 'Оплачено' },
    { event: income, newDate: '2026-12-20', action: 'Отметить получение', status: 'Получено' },
  ]) {
    const button = page.locator('.timeline-list').getByRole('button', { name: new RegExp(event.name) })
    await button.click()
    await expect(sheet.getByText('Что это')).toBeVisible()
    await expect(sheet.locator('.sheet-event-summary dt')).toHaveText(['Дата', 'Сумма', 'Статус'])
    if (event.description_items) await expect(sheet.locator('li')).toHaveText(event.description_items)
    await expect(sheet.getByRole('button', { name: 'Перенести', exact: true })).toBeDisabled()
    await expect(sheet.getByText('Добавить разовый расход')).toHaveCount(0)
    await sheet.getByLabel('Перенос даты').fill(newDate)
    await sheet.getByRole('button', { name: 'Перенести', exact: true }).click()
    await expect(sheet).toHaveCount(0)
    await page.reload()
    await expect(button.locator('time')).toHaveAttribute('datetime', newDate)
    await button.click()
    await sheet.getByRole('button', { name: action }).click()
    await expect(sheet).toHaveCount(0)
    await expect(button).toContainText(status)
    await button.click()
    await expect(sheet.getByLabel('Перенос даты')).toHaveCount(0)
    await sheet.getByRole('button', { name: 'Закрыть' }).click()
  }

  await page.getByRole('button', { name: 'Разовый расход', exact: true }).click()
  await sheet.getByLabel('Название').fill('Внезапный ремонт')
  await sheet.getByLabel('Сумма, ₽').fill('250')
  await sheet.getByRole('button', { name: 'Добавить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(page.getByRole('button', { name: /Внезапный ремонт/ })).toBeVisible()
  await expect(page.locator('.summary').getByRole('status')).toContainText('Сегодня не хватает 30 ₽')
  await expect(page.locator('.timeline-window').first().locator('footer')).toContainText('Остаток Шлюза к 8 дек: −170 ₽')
})

test('calendar edits and deletes unpaid scheduled expenses and keeps paid ones read-only', async ({ page }) => {
  await installTelegramFixture(page)
  const server: TimelineData = structuredClone(timeline)
  const expense: TimelineEvent = {
    ...bill, id: 'expense:1', name: 'Ресторан', date: '2026-12-12', amount_minor: -500_000,
    kind: 'expense', description: null, due_on: null, overdue: false, status: 'covered',
  }
  const events = server.windows[0].events
  events.push(expense, { ...expense, id: 'expense:2', name: 'Оплаченный заказ', paid: true, editable: false, status: 'paid' })
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: server }))
  const mutations: string[] = []
  await page.route('**/api/timeline/expenses/*', async route => {
    const request = route.request()
    expect(decodeURIComponent(new URL(request.url()).pathname.split('/').at(-1)!)).toBe(expense.id)
    expect(request.headers()['idempotency-key']).toBeTruthy()
    mutations.push(request.method())
    if (request.method() === 'PATCH') {
      const { name, date, amount_minor } = request.postDataJSON()
      expect({ name, date, amount_minor }).toEqual({ name: 'Ужин', date: '2026-12-14', amount_minor: 512_050 })
      Object.assign(expense, { name, date, amount_minor: -amount_minor })
      await route.fulfill({ json: server })
    } else {
      expect(request.method()).toBe('DELETE')
      events.splice(events.indexOf(expense), 1)
      await route.fulfill({ status: 204 })
    }
  })

  await page.goto('/')
  const sheet = page.getByRole('dialog')
  await page.getByRole('button', { name: /Оплаченный заказ/ }).click()
  await expect(sheet.getByLabel('Сумма, ₽')).toHaveCount(0)
  await expect(sheet.getByRole('button', { name: 'Отменить расход' })).toHaveCount(0)
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await page.getByRole('button', { name: /Ресторан/ }).click()
  await expect(sheet.getByLabel('Сумма, ₽')).toHaveValue(/5\s000/)
  await expect(sheet.getByRole('button', { name: 'Отметить оплату' })).toBeVisible()
  await sheet.getByLabel('Название').fill('Ужин')
  await sheet.getByLabel('Дата', { exact: true }).fill('2026-12-14')
  await sheet.getByLabel('Сумма, ₽').fill('5120,50')
  await sheet.getByRole('button', { name: 'Сохранить' }).click()
  await expect(sheet).toHaveCount(0)
  await page.reload()
  const edited = page.getByRole('button', { name: /Ужин/ })
  await expect(edited.locator('time')).toHaveAttribute('datetime', '2026-12-14')
  await expect(edited).toContainText(/−5\s120,5 ₽/)
  await edited.click()
  await sheet.getByRole('button', { name: 'Отменить расход' }).click()
  await sheet.getByRole('button', { name: 'Отмена' }).click()
  expect(mutations).toEqual(['PATCH'])
  await expect(edited).toBeVisible()
  await sheet.getByRole('button', { name: 'Отменить расход' }).click()
  await sheet.getByRole('button', { name: 'Подтвердить отмену' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(edited).toHaveCount(0)
  expect(mutations).toEqual(['PATCH', 'DELETE'])
})

test('delayed reschedule leaves another open event and its input intact', async ({ page }) => {
  await installTelegramFixture(page)
  const delayed = gate()
  const serverTimeline = structuredClone(timeline)
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: serverTimeline }))
  await page.route('**/api/timeline/events/*/reschedule', async route => {
    serverTimeline.windows[0].events[0] = { ...bill, date: '2026-12-10', due_on: '2026-12-10', overdue: false }
    await delayed.wait
    await route.fulfill({ json: serverTimeline })
  })
  await page.goto('/')
  await page.locator('.timeline-list').getByRole('button', { name: /Мобильная связь/ }).click()
  await page.getByLabel('Перенос даты').fill('2026-12-10')
  const submitted = page.waitForRequest(request => request.url().endsWith('/reschedule'))
  await page.getByRole('button', { name: 'Перенести', exact: true }).click()
  await submitted
  await page.getByRole('button', { name: 'Закрыть' }).click()
  await page.locator('.timeline-list').getByRole('button', { name: /Сервер/ }).click()
  await page.getByLabel('Перенос даты').fill('2026-12-20')
  delayed.open()
  await expect(page.locator('.timeline-list time[datetime="2026-12-10"]')).toHaveText('10 дек')
  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Сервер' })).toBeVisible()
  await expect(page.getByLabel('Перенос даты')).toHaveValue('2026-12-20')
})

test('an older successful reschedule does not restore a stale calendar', async ({ page }) => {
  await installTelegramFixture(page)
  const firstCommitted = gate()
  const firstResponse = gate()
  const serverTimeline: TimelineData = structuredClone(timeline)
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: serverTimeline }))
  await page.route('**/api/timeline/events/*/reschedule', async route => {
    const id = decodeURIComponent(new URL(route.request().url()).pathname.split('/').at(-2)!)
    const event = serverTimeline.windows[0].events.find(item => item.id === id)!
    const { date } = route.request().postDataJSON()
    Object.assign(event, { date, due_on: date, overdue: false })
    const snapshot = structuredClone(serverTimeline)
    if (id === bill.id) {
      firstCommitted.open()
      await firstResponse.wait
    }
    await route.fulfill({ json: snapshot })
  })
  await page.goto('/')
  await page.locator('.timeline-list').getByRole('button', { name: /Мобильная связь/ }).click()
  await page.getByLabel('Перенос даты').fill('2026-12-10')
  await page.getByRole('button', { name: 'Перенести', exact: true }).click()
  await firstCommitted.wait
  await page.getByRole('button', { name: 'Закрыть' }).click()
  await page.locator('.timeline-list').getByRole('button', { name: /Сервер/ }).click()
  await page.getByLabel('Перенос даты').fill('2026-12-20')
  await page.getByRole('button', { name: 'Перенести', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  const phoneDate = page.locator('.timeline-list').getByRole('button', { name: /Мобильная связь/ }).locator('time')
  const serverDate = page.locator('.timeline-list').getByRole('button', { name: /Сервер/ }).locator('time')
  await expect(phoneDate).toHaveAttribute('datetime', '2026-12-10')
  await expect(serverDate).toHaveAttribute('datetime', '2026-12-20')
  const staleWrite = page.waitForResponse(response => response.url().endsWith('/reschedule'))
  firstResponse.open()
  await (await staleWrite).finished()
  await waitForRender(page)
  await expect(phoneDate).toHaveAttribute('datetime', '2026-12-10')
  await expect(serverDate).toHaveAttribute('datetime', '2026-12-20')
})

test('an older plan refresh cannot overwrite a newer snapshot', async ({ page }) => {
  await installTelegramFixture(page)
  const cafe: Envelope = {
    id: 1, slug: 'cafe', name: 'Кафе', layer: 'daily', monthly_plan_minor: 1_000,
    available_minor: 0, allocated_minor: 0, spent_minor: 0, due_day: null, is_active: true,
    control_mode: 'monthly', weekly_remaining_minor: null, annual_target_minor: null,
  }
  const serverPlan: PlanData = {
    ...plan,
    envelopes: [cafe, { ...cafe, id: 2, slug: 'transport', name: 'Транспорт' }],
  }
  const firstReadStarted = gate()
  const firstReadResponse = gate()
  await page.route('**/api/plan', async route => {
    const snapshot = structuredClone(serverPlan)
    if (snapshot.envelopes[0].monthly_plan_minor === 1_200 && snapshot.envelopes[1].monthly_plan_minor === 1_000) {
      firstReadStarted.open()
      await firstReadResponse.wait
    }
    await route.fulfill({ json: snapshot })
  })
  await page.route('**/api/envelopes/*', async route => {
    const id = Number(new URL(route.request().url()).pathname.split('/').at(-1))
    const envelope = serverPlan.envelopes.find(item => item.id === id)!
    envelope.monthly_plan_minor = route.request().postDataJSON().monthly_plan_minor
    await route.fulfill({ status: 204 })
  })
  await page.goto('/')
  await page.getByRole('button', { name: 'Бюджет' }).click()
  await page.getByRole('button', { name: /Кафе/ }).click()
  await page.getByLabel('Лимит в месяц, ₽').fill('12')
  await page.getByRole('button', { name: 'Сохранить' }).click()
  await firstReadStarted.wait
  await page.getByRole('button', { name: 'Закрыть' }).click()
  await page.getByRole('button', { name: /Транспорт/ }).click()
  await page.getByLabel('Лимит в месяц, ₽').fill('20')
  await page.getByRole('button', { name: 'Сохранить' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  const cafeTile = page.getByRole('button', { name: /Кафе/ })
  const transportTile = page.getByRole('button', { name: /Транспорт/ })
  await expect(cafeTile).toContainText('Мес. план: 12 ₽')
  await expect(transportTile).toContainText('Мес. план: 20 ₽')
  const staleRead = page.waitForResponse(response => response.url().endsWith('/api/plan'))
  firstReadResponse.open()
  await (await staleRead).finished()
  await waitForRender(page)
  await expect(cafeTile).toContainText('Мес. план: 12 ₽')
  await expect(transportTile).toContainText('Мес. план: 20 ₽')
})

test('a funded goal shows spending and remaining reserve and can be completed', async ({ page }) => {
  await installTelegramFixture(page)
  const gifts: Goal = {
    id: 4,
    name: 'Подарки друзьям',
    target_month: '2026-12',
    target_amount_minor: 2_000_000,
    funded_minor: 2_000_000,
    spent_minor: 600_000,
    gross_spent_minor: 600_000,
    refunded_minor: 0,
    status: 'funded',
    funding_mode: 'asap',
  }
  let completed = false
  await page.route('**/api/plan', route => route.fulfill({
    json: { ...plan, goals: [
      ...(completed ? [] : [gifts]), { ...gifts, id: 5, name: 'Поездка', spent_minor: 0 },
    ] },
  }))
  await page.route('**/api/goals/4', async route => {
    expect(route.request().method()).toBe('PATCH')
    expect(route.request().postDataJSON()).toEqual({ status: 'completed' })
    completed = true
    await route.fulfill({ status: 204 })
  })
  await page.goto('/')
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const row = page.getByRole('button', { name: /Подарки друзьям/ })
  await expect(page.getByRole('button', { name: /Поездка/ })).toContainText('Собрано к дек 2026 · в резерве')
  await expect(row).toContainText(/20\s000 ₽\s*\/\s*20\s000 ₽/)
  await expect(row).toContainText(/Потрачено 6\s000 ₽ · резерв 14\s000 ₽/)
  const breakdown = row.locator('.goal-breakdown')
  await expect(breakdown).toHaveCSS('white-space', 'nowrap')
  expect((await breakdown.boundingBox())!.width).toBe((await row.locator('.goal-head').boundingBox())!.width)
  expect(await breakdown.evaluate((element) => element.scrollWidth)).toBeLessThanOrEqual((await breakdown.boundingBox())!.width)
  await row.click()
  const sheet = page.getByRole('dialog', { name: 'Редактировать цель' })
  await sheet.getByRole('button', { name: 'Завершить', exact: true }).click()
  await expect(sheet).toHaveCount(0)
  await expect(row).toHaveCount(0)
})

test('slow fresh reads show both tabs read-only and never restart on focus', async ({page}) => {
  await installTelegramFixture(page)
  const first = gate(), second = gate()
  let reads = 0
  await page.route('**/api/preview', route => route.fulfill({json:{plan,timeline}}))
  await page.route('**/api/timeline?days=45', async route => {
    await first.wait
    await route.fulfill({json:timeline})
  })
  await page.route('**/api/plan', async route => {
    reads++
    await second.wait
    await route.fulfill({json:{...plan,envelopes:[{...plan.envelopes[0],available_minor:50000}]}})
  })
  await page.goto('/')
  await expect(page.getByText(/Предпросмотр · обновляем/)).toBeVisible()
  await expect(page.locator('[inert]')).toContainText('Денег хватит')
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.locator('[inert] .tile-amount').first()).toHaveText('420 ₽')
  first.open()
  await page.getByRole('button',{name:'Календарь'}).click()
  await expect(page.locator('.tab-content:not([inert])')).toBeVisible()
  await page.evaluate(()=>window.dispatchEvent(new Event('focus')))
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.locator('[inert]')).toBeVisible()
  second.open()
  const fund=page.getByRole('button',{name:/Аптека и врачи/})
  await expect(fund.locator('.tile-amount')).toHaveText('500 ₽')
  await fund.click()
  await expect(page.getByRole('dialog')).toBeVisible()
  expect(reads).toBe(1)
})
