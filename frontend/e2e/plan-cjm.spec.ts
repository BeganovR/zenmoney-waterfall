import { expect, test, type Page, type Route } from '@playwright/test'
import type { Binding, Envelope, Goal, PlanData, TimelineData, TimelineEvent } from '../src/api'

test.beforeEach(async ({ page }) => {
  await page.route('**/api/preview', route => route.fulfill({ status: 204 }))
})

const month = '2026-12'
const timeline = {
  as_of: '2026-12-01', through: '2027-01-14', gateway_balance_minor: 0, available_gateway_minor: 0,
  minimum_balance_minor: 0, pending_review_count: 0, first_gap: null, windows: [],
} satisfies TimelineData

function envelope(id: number, data: Partial<Envelope>): Envelope {
  return {
    id, slug: `envelope_${id}`, name: 'Конверт', layer: 'daily', description: null,
    monthly_plan_minor: 200_000, available_minor: 0, allocated_minor: 0, spent_minor: 0,
    due_day: null, is_active: true, control_mode: 'monthly',
    weekly_remaining_minor: null, annual_target_minor: null, ...data,
  }
}

function initialPlan(): PlanData {
  return {
    year_month: month,
    week_end_date: '2026-12-06', month_end_date: '2026-12-31',
    next_income_date: '2026-12-18', next_income_name: 'Аренда', net_reimbursement_minor: 60_000,
    expected_reliable_income_minor: 14_000_000, expected_optional_income_minor: 3_000_000,
    envelopes: [
      envelope(1, { name: 'Аптека и врачи', layer: 'sinking_fund', fund_limit_minor: 2_400_000,
        available_minor: 600_000, description_items: ['Лекарства и анализы', 'Врачи и обследования'] }),
      envelope(2, { name: 'Техника', layer: 'sinking_fund', monthly_plan_minor: 1_450_000 }),
      envelope(3, { name: 'Продукты', slug: 'groceries', monthly_plan_minor: 4_210_000, spent_minor: 4198,
        weekly_remaining_minor: 425_831, weekly_budget_minor: 430_029, weekly_spent_minor: 4198 }),
      envelope(4, { name: 'Кредиты', slug: 'loans', layer: 'mandatory', due_day: 30, monthly_plan_minor: 3_128_500 }),
      envelope(5, { name: 'Подписки', slug: 'subscriptions', layer: 'mandatory', due_day: 2,
        monthly_plan_minor: 130_000, description_items: ['Облако — 700 ₽/мес', 'Копилка на годовые — 600 ₽/мес'] }),
    ],
    accounts: [
      { id: 1, title: 'Расчётный', institution: 'Банк А', current_balance_minor: 625_050, is_archived: false,
        bindings: [{ role: 'daily_card', is_primary: true }] },
      { id: 2, title: 'Кредит', institution: 'Банк Б', current_balance_minor: -45_000_000, is_archived: false,
        bindings: [{ role: 'ignored', is_primary: false }] },
    ],
    goals: [],
    merchant_rules: [{ id: 3, pattern: 'Аптечная сеть', match_type: 'contains', target_envelope_id: 1,
      auto_approve: false, never_auto_approve: false, is_active: true }],
    pending_reimbursement_minor: 60_000,
    reimbursement_transfers: [{ raw_tx_id: 2, date: '2026-12-01', amount_minor: 60_000 }],
    fund_history: [],
  }
}

async function openPlan(page: Page, data: PlanData, sync?: (route: Route) => Promise<void>) {
  await page.route('https://telegram.org/**', route => route.fulfill({ body: '' }))
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: timeline }))
  await page.route('**/api/plan', route => route.fulfill({ json: data }))
  await page.route('**/api/plan/sync', sync ?? (route => route.fulfill({ json: { synced: false } })))
  await page.goto('/')
  await page.getByRole('button', { name: 'Бюджет' }).click()
}

async function assertMobileLayout(page: Page) {
  const result = await page.evaluate(() => ({
    fits: document.documentElement.scrollWidth <= window.innerWidth,
    wrapped: [...document.querySelectorAll('.tile-amount, .section-total, .plan-row strong')]
      .some((item) => getComputedStyle(item).whiteSpace !== 'nowrap'),
  }))
  expect(result).toEqual({ fits: true, wrapped: false })
}

test('calendar aligns the Telegram review count and hides only repeated window balances', async ({ page }) => {
  const balance = 133_100
  const windowFor = (day: string, properties?: Partial<TimelineData['windows'][number]>) => {
    const date = `2026-12-${day}`
    const event: TimelineEvent = {
      id: `bill:${day}`, date, name: 'Платёж', amount_minor: -10_000, balance_minor: balance,
      kind: 'bill', status: 'covered', reliable: true, covered_on: null, paid: false, editable: true,
    }
    return { start_date: date, end_date: date, daily_reserve_minor: 0, ending_balance_minor: balance,
      events: [event], ...properties }
  }
  const additionalBill = { ...windowFor('06').events[0], id: 'bill:06-extra' }
  const optionalIncome: TimelineEvent = {
    ...windowFor('07').events[0], kind: 'income', status: 'expected', reliable: false,
  }
  await page.route('https://telegram.org/**', route => route.fulfill({ body: '' }))
  await page.route('**/api/plan', route => route.fulfill({ json: initialPlan() }))
  await page.route('**/api/plan/sync', route => route.fulfill({ json: { synced: false } }))
  await page.route('**/api/timeline?days=45', route => route.fulfill({ json: {
    ...timeline, pending_review_count: 3, windows: [
      windowFor('02'),
      windowFor('03', { daily_reserve_minor: 500 }),
      windowFor('04', { ending_balance_minor: balance + 100 }),
      windowFor('05', { events: [] }),
      windowFor('06', { events: [...windowFor('06').events, additionalBill] }),
      windowFor('07', { events: [optionalIncome] }),
    ],
  } }))
  await page.goto('/')

  const actions = page.getByRole('region', { name: 'Ближайшие действия' })
  const review = actions.getByRole('listitem').filter({ hasText: 'Разобрать в Telegram' })
  await expect(review.locator('span')).toHaveText('Разобрать в Telegram')
  await expect(review.locator('strong')).toHaveText('3')
  const count = (await review.locator('strong').boundingBox())!
  const billAmount = (await actions.getByRole('button').first().locator('strong').boundingBox())!
  expect(count.x + count.width).toBeCloseTo(billAmount.x + billAmount.width)

  const windows = page.locator('.timeline-window')
  await expect(windows.nth(0).getByText(/станет 1\s331 ₽/)).toBeVisible()
  await expect(windows.nth(0).locator('footer')).toHaveCount(0)
  await expect(windows.nth(1).locator('footer')).toContainText('На карту')
  await expect(windows.locator('footer').getByText(/Остаток Шлюза/)).toHaveCount(5)
  await assertMobileLayout(page)
})

for (const [difference, direction] of [[571, 'больше'], [-571, 'меньше']] as const) {
  test(`account check explains when the bank has ${direction} and refreshes after synchronization`, async ({ page }) => {
    const data = initialPlan()
    data.unverified_plan_count = 1
    const hint = difference > 0
      ? 'Возможно, операция ещё не дошла из Zenmoney или был неучтённый перевод.'
      : 'Проверьте, не оплачивалась ли статья без предварительного резерва и все ли переводы отмечены.'
    data.accounts[0].balance_audit = {
      bank_minor: 619_000 + difference, budget_minor: 619_000, difference_minor: difference, status: 'discrepancy', hint,
    }
    let syncCalls = 0
    await openPlan(page, data, (route) => {
      expect(route.request().method()).toBe('POST')
      if (++syncCalls === 1) return route.fulfill({ json: { synced: false } })
      data.unverified_plan_count = 0
      Object.assign(data.accounts[0].balance_audit!, {
        bank_minor: 619_000, difference_minor: 0, status: 'balanced', hint: null,
      })
      return route.fulfill({ json: { synced: true } })
    })
    await page.getByRole('button', { name: 'Счета' }).click()
    const notice = page.getByText(difference > 0
      ? 'На карте лишние 5,71 ₽ сверх конвертов'
      : `В банке на 5,71 ₽ ${direction}, чем в бюджете`)
    await expect(notice).toBeVisible()
    await expect(page.locator('.account-check').getByText(hint)).toBeVisible()
    await expect(page.getByText(/В банке 6\s\d{3},\d{2} ₽ · по бюджету 6\s190 ₽/)).toBeVisible()
    await expect(page.getByText('Планов с неподтверждёнными переводами · 1')).toBeVisible()
    await page.getByRole('button', { name: 'Обновить' }).click()
    await expect(page.getByRole('status')).toHaveText('Остатки обновлены и сверены.')
    await expect(page.getByText('✓ Сходится с бюджетом')).toBeVisible()
    await expect(notice).toBeHidden()
    await expect(page.getByText(hint)).toBeHidden()
    await assertMobileLayout(page)
  })
}

for (const mode of ['allocate_envelope', 'adjust_buffer'] as const) {
  test(`card excess can be resolved with ${mode} and refreshes both views`, async ({ page }) => {
    const data = initialPlan()
    data.balance_review_count = 0
    const target = envelope(8, { name: 'Досуг', slug: 'leisure', available_minor: 85_100,
      allocated_minor: 137_100, spent_minor: 52_000, monthly_plan_minor: 250_000 })
    data.envelopes.push(target, envelope(9, { name: 'Выключенная категория', is_active: false }))
    const account = data.accounts[0]
    account.balance_audit = {
      status: 'discrepancy', bank_minor: 625_050, budget_minor: 620_925, difference_minor: 4125,
      hint: 'Добавьте деньги в конверт или оставьте буфером карты.',
    }
    let mutations = 0
    await page.route('**/api/plan/accounts/1/reconcile', route => {
      mutations++
      expect(route.request().method()).toBe('POST')
      expect(route.request().headers()['idempotency-key']).toBeTruthy()
      expect(route.request().postDataJSON()).toEqual(mode === 'allocate_envelope'
        ? { mode, envelope_id: target.id } : { mode })
      if (mode === 'allocate_envelope') {
        target.allocated_minor += 4125
        target.available_minor += 4125
      }
      Object.assign(account.balance_audit!, { status: 'balanced', budget_minor: 625_050, difference_minor: 0, hint: null })
      return route.fulfill({ json: { ...data, reconciliation_amount_minor: 4125 } })
    })
    await openPlan(page, data)
    await page.getByRole('button', { name: 'Счета' }).click()
    const notice = page.locator('.account-check[data-difference="excess"]')
    await expect(notice).toContainText('На карте лишние 41,25 ₽ сверх конвертов')
    await assertMobileLayout(page)
    const refreshedPlan = page.waitForResponse(response => response.url().endsWith('/api/plan'))
    const refreshedTimeline = page.waitForResponse(response => response.url().includes('/api/timeline?days=45'))
    if (mode === 'allocate_envelope') {
      await notice.getByRole('button', { name: 'Добавить в конверт' }).click()
      const dialog = page.getByRole('dialog', { name: 'Добавить в конверт' })
      await expect(dialog.getByRole('button', { name: 'Выключенная категория' })).toHaveCount(0)
      await dialog.getByRole('button', { name: 'Досуг' }).click()
      await expect(dialog).toHaveCount(0)
    } else {
      await notice.getByRole('button', { name: 'Оставить буфером' }).click()
    }
    await Promise.all([refreshedPlan, refreshedTimeline])
    await expect(page.getByRole('status')).toHaveText(mode === 'allocate_envelope'
      ? '+41,25 ₽ добавлено в «Досуг»' : 'Сверка выровнена')
    await expect(page.getByText('✓ Сходится с бюджетом')).toBeVisible()
    expect(mutations).toBe(1)
    await page.getByRole('button', { name: 'Бюджет' }).click()
    await expect(page.getByRole('button', { name: /Досуг/ }).locator('.tile-amount')).toHaveText(
      mode === 'allocate_envelope' ? '892 ₽' : '851 ₽',
    )
  })
}

test('mirrored card excess points to the transfer and cannot be allocated', async ({ page }) => {
  const data = initialPlan()
  data.balance_review_count = 0
  data.pending_reimbursement_minor = 0
  data.net_reimbursement_minor = -302_300
  data.reimbursement_transfers = [{ raw_tx_id: 2653, date: '2026-12-09', amount_minor: 22_700 }]
  data.accounts[0].balance_audit = {
    status: 'discrepancy', bank_minor: 625_050, budget_minor: 602_350, difference_minor: 22_700,
    mirror_discrepancy: true,
    hint: 'На Шлюзе не хватает столько же. Проверьте переводы между Картой и Шлюзом.',
  }
  data.accounts.push({
    id: 3, title: 'Шлюз', institution: 'Банк А', current_balance_minor: 600_000, is_archived: false,
    bindings: [{ role: 'gateway', is_primary: true }],
    balance_audit: {
      status: 'discrepancy', bank_minor: 600_000, budget_minor: 622_700, difference_minor: -22_700,
      mirror_discrepancy: true,
    },
  })
  await page.route('**/api/reimbursement/settle', route => {
    expect(route.request().postDataJSON()).toEqual({ raw_tx_id: 2653 })
    data.net_reimbursement_minor = -325_000
    data.reimbursement_transfers = []
    for (const account of [data.accounts[0], data.accounts[2]]) {
      Object.assign(account.balance_audit!, {
        difference_minor: 0, status: 'reimbursement_pending', mirror_discrepancy: false,
      })
    }
    return route.fulfill({ json: { settled_minor: 22_700 } })
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Счета' }).click()
  const notice = page.locator('.account-check[data-difference="excess"]')
  await expect(notice).toContainText('Проверьте перевод на карту · 227 ₽')
  await expect(notice).toContainText('На Шлюзе не хватает столько же')
  await expect(notice.getByRole('button', { name: 'Добавить в конверт' })).toHaveCount(0)
  await assertMobileLayout(page)
  await notice.getByRole('button', { name: 'Отметить возврат' }).click()
  const sheet = page.getByRole('dialog', { name: 'Зачесть возврат' })
  await expect(sheet.locator('select[name=transfer]')).toHaveValue('2653')
  await expect(sheet.getByLabel('Сумма частичного возврата, ₽')).toHaveCount(0)
  await sheet.getByRole('button', { name: 'Подтвердить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(notice).toHaveCount(0)
})

test('account shortfall requires confirmation and open reviews hide reconciliation actions', async ({ page }) => {
  const data = initialPlan()
  data.balance_review_count = 1
  const account = data.accounts[0]
  account.balance_audit = {
    status: 'discrepancy', bank_minor: 625_050, budget_minor: 629_175, difference_minor: -4125,
  }
  await openPlan(page, data, route => route.fulfill({ json: { synced: true } }))
  await page.getByRole('button', { name: 'Счета' }).click()
  const notice = page.locator('.account-check[data-difference="shortfall"]')
  await expect(notice).toContainText('В банке на 41,25 ₽ меньше, чем в бюджете')
  await expect(notice.getByRole('button')).toHaveCount(0)
  data.balance_review_count = 0
  let mutations = 0
  await page.route('**/api/plan/accounts/1/reconcile', route => {
    mutations++
    expect(route.request().postDataJSON()).toEqual({ mode: 'adjust_buffer' })
    Object.assign(account.balance_audit!, { status: 'balanced', budget_minor: 625_050, difference_minor: 0 })
    return route.fulfill({ json: { ...data, reconciliation_amount_minor: -4125 } })
  })
  await page.getByRole('button', { name: 'Обновить' }).click()
  await notice.getByRole('button', { name: 'Выровнять сверку' }).click()
  const dialog = page.getByRole('dialog', { name: 'Выровнять сверку' })
  await expect(dialog.getByText('В банке на 41,25 ₽ меньше. Учесть разницу в остатке счёта?')).toBeVisible()
  expect(mutations).toBe(0)
  await dialog.getByRole('button', { name: 'Подтвердить' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('✓ Сходится с бюджетом')).toBeVisible()
  expect(mutations).toBe(1)
})

test('account balances and audit panels align across rows on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 })
  const data = initialPlan()
  data.accounts[0].balance_audit = {
    bank_minor: 625_050, budget_minor: 625_050, difference_minor: 0, status: 'balanced', hint: null,
  }
  data.accounts[0].breakdown = [{ label: 'Повседневные конверты', amount_minor: 625_050 }]
  data.accounts.push({
    id: 8, title: 'Шлюз + Фонды', institution: 'Банк А', current_balance_minor: 1_700_000,
    is_archived: false, bindings: [{ role: 'gateway', is_primary: true }],
    balance_audit: {
      bank_minor: 1_700_000, budget_minor: 1_722_700, difference_minor: -22_700,
      status: 'pending_review', hint: 'Разберите операции в Telegram. Сверка обновится сама.',
    },
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Счета' }).click()
  const rows = page.locator('.account-row:has(.account-check)')
  await expect(rows).toHaveCount(2)
  await page.getByText("Из чего состоит баланс").first().click()
  const offsets = await rows.evaluateAll(accounts => accounts.map(account => {
    const right = account.getBoundingClientRect().right
    return Array.from(account.querySelectorAll('.account-heading strong, .account-check, .account-budget strong'),
      element => Math.round(right - element.getBoundingClientRect().right))
  }))
  expect(offsets).toEqual([[12, 12, 12], [12, 12]])
  await assertMobileLayout(page)
})

test('zero balances stay compact and secondary accounts start collapsed', async ({ page }) => {
  const data = initialPlan()
  const hint = 'В Telegram есть неразобранные операции — разберите их, и остаток пересчитается автоматически.'
  data.accounts[0].balance_audit = {
    bank_minor: 625_050, budget_minor: 550_000, difference_minor: 75_050, status: 'pending_review', hint,
  }
  const balancedZero = { bank_minor: 0, budget_minor: 0, difference_minor: 0, status: 'balanced', hint: null } as const
  data.accounts.push(
    {
      id: 8, title: 'Накопления', institution: 'Банк А', current_balance_minor: 0, is_archived: false,
      bindings: [{ role: 'savings', is_primary: true }], balance_audit: balancedZero,
      breakdown: [{ label: 'Накоплено по журналу', amount_minor: 0 }],
    },
    {
      id: 9, title: 'Резервная', institution: 'Банк В', current_balance_minor: 0, is_archived: false,
      bindings: [{ role: 'daily_card', is_primary: false }], balance_audit: balancedZero,
    },
    {
      id: 10, title: 'Ненулевой счёт', institution: null, current_balance_minor: 100, is_archived: false,
      bindings: [{ role: 'daily_card', is_primary: false }],
    },
  )
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Счета' }).click()
  await expect(page.getByRole('heading', { name: 'Счета', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Основные рабочие счета' })).toHaveCount(0)
  await expect(page.locator('.account-row').filter({ hasText: 'Ненулевой счёт' })).toBeVisible()
  await expect(page.locator('.account-check[data-status="pending_review"]').getByText(hint)).toBeVisible()
  const savings = page.locator('.account-row').filter({ hasText: 'Накопления' })
  await expect(savings.getByText('✓ Сходится · 0 ₽')).toBeVisible()
  await expect(savings.locator('.account-check, .account-budget')).toHaveCount(0)
  await expect(savings).toHaveCSS('user-select', 'none')
  await expect(page.getByText('Резервная', { exact: false })).toBeHidden()
  await page.getByText('Дополнительные счета (1)').click()
  await expect(page.locator('.account-row').filter({ hasText: 'Резервная' }).getByText('✓ Сходится · 0 ₽')).toBeVisible()
  await assertMobileLayout(page)
})

test('account reconciliation shows the same transfer with different guidance on each side', async ({ page }) => {
  const data = initialPlan()
  data.net_reimbursement_minor = -52_000
  Object.assign(data.accounts[0], {
    title: 'Повседневная карта',
    institution: 'Банк А',
    balance_audit: {
      bank_minor: 625_050, budget_minor: 625_040, difference_minor: 10,
      status: 'reimbursement_pending', components_minor: { reimbursement: 52_000 },
      hint: 'Переведите на Шлюз или оставьте — вычтется при следующем пополнении.',
    },
  })
  data.accounts.push({
    id: 3, title: 'Шлюз + Фонды', institution: 'Банк А', current_balance_minor: 200_000, is_archived: false,
    bindings: [{ role: 'gateway', is_primary: true }, { role: 'sinking_funds', is_primary: true }],
    balance_audit: {
      bank_minor: 200_000, budget_minor: 200_000, difference_minor: 0,
      status: 'reimbursement_pending', components_minor: { reimbursement: -52_000, funds: 0 },
      hint: '520 ₽ временно лежат на карте — вернутся при пополнении.',
    },
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Счета' }).click()
  const card = page.locator('.account-row').filter({ hasText: 'Повседневная карта' })
  const status = card.locator('.account-check')
  await expect(status).toHaveAttribute('data-status', 'reimbursement_pending')
  await expect(status).toHaveAttribute('data-reimbursement-action', 'true')
  await expect(status).toContainText('Вернуть на счёт расходов')
  await expect(status).toContainText('520 ₽')
  await expect(status.locator('svg[aria-hidden="true"]')).toBeVisible()
  await expect(status).toContainText('Если перевод уже сделан, дождитесь синхронизации.')
  await expect(status.getByText('по бюджету', { exact: false })).toHaveCount(0)
  await expect(card.locator('.account-heading small')).toHaveText('Банк А')
  await expect(card).toHaveCSS('user-select', 'none')
  const gateway = page.locator('.account-row').filter({ hasText: 'Шлюз + Фонды' })
  await expect(gateway.locator('.account-check')).toContainText('Ожидается возврат')
  await expect(gateway.locator('.account-check')).toContainText('520 ₽')
  expect(await status.locator(':scope > span').evaluate((item) => getComputedStyle(item, '::before').content)).toBe('none')
  await expect(gateway.getByText('Фонды', { exact: true })).toHaveCount(0)
  await expect(gateway.getByText('по бюджету', { exact: false })).toHaveCount(0)
  await page.getByText('Игнорируемые счета (1)').click()
  await expect(page.locator('.account-row').filter({ hasText: 'Кредит' }).locator('small')).toHaveText('Банк Б')
  await assertMobileLayout(page)
})

test('cover a fund deficit using the reserve of a goal', async ({ page }) => {
  const data = initialPlan()
  data.envelopes[0].available_minor = -120_000
  let submitted = false
  await page.route('**/api/reallocate/options?target_envelope_id=1', (route) => route.fulfill({
    json: {
      deficit_minor: 120_000,
      sources: [
        { kind: 'fund', id: 2, name: 'Техника', available_minor: 50_000 },
        { kind: 'goal', id: 4, name: 'Подарки друзьям', available_minor: 1_620_000 },
      ],
    },
  }))
  await page.route('**/api/reallocate', (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    expect(route.request().postDataJSON()).toEqual({
      target_envelope_id: 1, source_kind: 'goal', source_id: 4, amount_minor: 120_000,
    })
    data.envelopes[0].available_minor = 0
    submitted = true
    return route.fulfill({ json: { amount_minor: 120_000 } })
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const fund = page.getByRole('button', { name: /Аптека и врачи/ })
  await expect(fund).toContainText('Дефицит · нажать, чтобы покрыть')
  await fund.click()
  await page.getByRole('button', { name: 'Покрыть дефицит' }).click()
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByRole('button', { name: 'Покрыть 500 ₽' })).toBeVisible()
  await sheet.getByLabel('Из какого резерва').selectOption('goal:4')
  await sheet.getByRole('button', { name: /Покрыть 1\s200 ₽/ }).click()
  await expect(sheet).toBeHidden()
  await expect(fund.locator('.tile-amount')).toHaveText('0 ₽')
  await expect(fund).not.toContainText('Дефицит')
  expect(submitted).toBe(true)
})

test('compact tabs at 360px and live limit preview survive reloading', async ({ page }) => {
  const data = initialPlan()
  await page.route('**/api/envelopes/1', route => {
    expect(route.request().method()).toBe('PATCH')
    const changes = route.request().postDataJSON()
    expect(changes).toEqual({ monthly_plan_minor: 400_000, is_active: true })
    Object.assign(data.envelopes[0], changes)
    return route.fulfill({ json: data.envelopes[0] })
  })
  await page.route('**/api/envelopes/5', route => {
    expect(route.request().method()).toBe('PATCH')
    const changes = route.request().postDataJSON()
    expect(changes).toEqual({ monthly_plan_minor: 130_000, due_day: 12, is_active: false })
    Object.assign(data.envelopes[4], changes)
    return route.fulfill({ json: data.envelopes[4] })
  })
  await openPlan(page, data)
  await expect(page.getByRole('button', { name: 'Бюджет', exact: true })).toHaveAttribute('aria-current', 'page')
  await expect(page.locator('.month-structure')).toContainText(/91\s185 ₽/)
  await expect(page.locator('.month-structure')).toContainText(/48\s815 ₽/)
  await expect(page.locator('.month-structure')).toContainText(/Доход 140\s000 ₽\+ 30\s000 ₽ доп\./)
  await expect(page.locator('.month-structure')).not.toContainText('/мес')
  await expect(page.getByRole('button', { name: /Продукты/ })).toContainText('до вс 6 дек')
  await expect(page.locator('.daily-tile .tile-amount')).toHaveText('−42 ₽')
  await expect(page.locator('.budget-segments > span')).toHaveCount(4)
  await expect(page.locator('.tile-grid').first()).toHaveCSS('grid-template-columns', /^\d+(?:\.\d+)?px \d+(?:\.\d+)?px$/)
  await assertMobileLayout(page)

  await page.getByRole('button', { name: 'Платежи по датам' }).click()
  await expect(page.locator('.month-structure')).toHaveCount(0)
  await expect(page.locator('.bill-row').first()).toHaveText(/2-гоПодписки1\s300 ₽Ждёт дохода/)
  await assertMobileLayout(page)
  await page.getByRole('button', { name: 'Счета' }).click()
  await expect(page.locator('.month-structure')).toHaveCount(0)
  await expect(page.getByText('Кредит')).toBeHidden()
  await page.getByText('Игнорируемые счета (1)').click()
  await expect(page.getByText('Кредит')).toBeVisible()
  await assertMobileLayout(page)

  await page.getByRole('button', { name: 'Бюджет', exact: true }).click()
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await page.getByRole('button', { name: /Аптека и врачи/ }).click()
  const sheet = page.getByRole('dialog')
  await sheet.getByText('Что входит в фонд').click()
  await expect(sheet.getByText('Лекарства и анализы')).toBeVisible()
  await expect(sheet.getByText('Врачи и обследования')).toBeVisible()
  await sheet.getByText('Изменить взнос и предел').click()
  await sheet.getByText('Как изменится бюджет').click()
  const slider = sheet.getByRole('slider')
  const amount = sheet.getByLabel('Взнос в месяц, ₽')
  const budget = sheet.locator('.limit-metric').filter({ hasText: 'Бюджет месяца' })
  const savings = sheet.locator('.limit-metric').filter({ hasText: 'В копилку в месяц' })
  const enabled = sheet.getByRole('switch', { name: 'Активна в бюджете' })
  await expect(sheet.getByRole('button', { name: 'Нет изменений' })).toBeDisabled()
  await expect(budget.locator('.limit-badge')).toHaveAttribute('data-tone', 'neutral')
  const cardTops = await sheet.locator('.limit-metric').evaluateAll(cards => cards.map(card => card.getBoundingClientRect().top))
  expect(cardTops).toEqual([cardTops[0], cardTops[0]])
  await slider.focus()
  await slider.press('ArrowRight')
  await expect(amount).toHaveValue(/2\s100/)
  await expect(budget).toContainText(/91\s285 ₽/)
  await amount.fill('4 000')
  await expect(slider).toHaveValue('4000')
  await expect(slider).toHaveCSS('appearance', 'none')
  await expect(budget.locator('strong')).toHaveText(/93\s185 ₽/)
  await expect(budget.locator('.limit-badge')).toHaveText(/\+2\s000 ₽/)
  await expect(budget.locator('.limit-badge')).toHaveAttribute('data-tone', 'caution')
  await expect(savings.locator('strong')).toHaveText(/46\s815 ₽/)
  await expect(savings.locator('.limit-badge')).toHaveText(/−2\s000 ₽/)
  await amount.fill('-4')
  await expect(amount).toHaveAttribute('aria-invalid', 'true')
  await expect(sheet.getByRole('button', { name: 'Сохранить', exact: true })).toBeDisabled()
  await amount.fill('4 000')
  await sheet.getByText("Дополнительные настройки").click()
  await enabled.uncheck()
  await expect(budget).toContainText(/89\s185 ₽/)
  await expect(budget.locator('.limit-badge')).toHaveAttribute('data-tone', 'favorable')
  await enabled.check()
  await sheet.getByRole('button', { name: /Сохранить · \+2\s000 ₽\/мес/ }).click()
  await expect(sheet).toHaveCount(0)
  await page.getByRole('button', { name: 'Бюджет', exact: true }).click()
  await expect(page.locator('.month-structure')).toContainText(/93\s185 ₽/)
  await page.reload()
  await page.getByRole('button', { name: 'Бюджет' }).click()
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.getByRole('button', { name: /Аптека и врачи/ }).locator('small')).toHaveText([
    /4\s000 ₽\/мес/, /Предел: 24\s000 ₽/, /Ещё в этом месяце: 4\s000 ₽/,
  ])
  await page.getByRole('button', { name: 'Бюджет', exact: true }).click()
  await page.getByRole('button', { name: 'Платежи по датам' }).click()
  const bill = page.getByRole('button', { name: /Подписки/ })
  await bill.click()
  await expect(sheet.getByText(/Облако/)).toBeVisible()
  await expect(sheet.getByRole('spinbutton', { name: 'День списания' })).toHaveAccessibleDescription('Число месяца, к которому нужно отложить деньги')
  await sheet.getByLabel('День списания').fill('12')
  await sheet.getByText("Дополнительные настройки").click()
  await enabled.uncheck()
  await expect(budget).toContainText(/91\s885 ₽/)
  await sheet.getByRole('button', { name: 'Сохранить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(bill).toHaveText(/12-гоПодписки1\s300 ₽Выключен/)
})

test('budget shows available envelopes, bill reserves and account breakdowns at 360px', async ({ page }) => {
  const data = initialPlan()
  data.envelopes[0].available_minor = 0
  Object.assign(data.envelopes[2], { available_minor: 293_548, daily_balance_minor: 293_548, allocated_minor: 297_746, monthly_plan_minor: 700_000 })
  Object.assign(data.envelopes[4], { available_minor: 87_000, plan_snapshot_minor: 87_000 })
  data.envelopes.push(
    envelope(6, { name: 'Спортзал', layer: 'mandatory', due_day: 21, spent_minor: 200_000 }),
    envelope(7, { name: 'Здоровье', layer: 'mandatory', due_day: 7, available_minor: 570_000,
      spent_minor: 750_000, monthly_plan_minor: 1_500_000,
      description: 'Два регулярных платежа в месяц. Неиспользованный остаток уходит в Накопления.' }),
    envelope(8, { name: 'Досуг', slug: 'leisure', available_minor: 85_100, allocated_minor: 137_100,
      spent_minor: 52_000, monthly_plan_minor: 250_000 }),
    envelope(9, { name: 'Кафе и рестораны', slug: 'cafes', weekly_remaining_minor: -50_000,
      weekly_budget_minor: 100_000, weekly_spent_minor: 150_000 }),
    envelope(10, { name: 'Обеды', slug: 'lunch', weekly_remaining_minor: 60_000,
      weekly_budget_minor: 60_000, weekly_spent_minor: 0, allocated_minor:60_000, available_minor:60_000 }),
    envelope(11, { name: 'Такси', slug: 'taxi_carshare', available_minor: 10_000,
      allocated_minor: 50_000, spent_minor: 40_000 }),
    envelope(12, { name: 'Подписка на музыку', layer: 'mandatory', due_day: 5,
      spent_minor: 25_000, plan_snapshot_minor: 25_000, available_minor: -25_000 }),
    envelope(13, { name: 'Второй абонемент', layer: 'mandatory', due_day: 21, available_minor: 85_050 }),
  )
  data.accounts[0].balance_audit = {
    bank_minor: 625_050, budget_minor: 625_050, difference_minor: 0, status: 'balanced',
  }
  data.accounts[0].breakdown = [
    { label: 'Повседневные конверты', amount_minor: 625_050, detail: '3 конверта' },
  ]
  data.accounts.push({
    id: 8, title: 'Шлюз + Фонды', institution: 'Банк А', current_balance_minor: 3_710_000, is_archived: false,
    bindings: [{ role: 'gateway', is_primary: true }, { role: 'sinking_funds', is_primary: true }],
    balance_audit: {
      bank_minor: 3_710_000, budget_minor: 3_710_000, difference_minor: 0, status: 'balanced',
    },
    breakdown: [
      { label: 'Обязательные счета', amount_minor: 1_710_000,
        detail: 'Подписки, Здоровье, Спортзал №1, Спортзал №2, Мобильная связь' },
      { label: 'Разовые цели', amount_minor: 2_000_000, detail: 'Подарки друзьям' },
      { label: 'Фонды редких трат', amount_minor: 0 },
    ],
  })
  await openPlan(page, data)
  const groceries = page.getByRole('button', { name: /Продукты/ })
  await expect(groceries.locator('.tile-amount')).toHaveText(/2\s935 ₽/)
  await expect(groceries.locator('.tile-period')).toHaveText('до вс 6 дек')
  await expect(groceries.locator('.tile-plan')).toHaveText(/До 18 дек: 2\s935 ₽/)
  await expect(groceries.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '68')
  const leisure = page.getByRole('button', { name: /Досуг/ })
  await expect(leisure.locator('.tile-amount')).toHaveText('851 ₽')
  await expect(leisure.locator('.tile-period')).toHaveText(/до 18 дек из 1\s371 ₽/)
  await expect(leisure.locator('.tile-plan')).toHaveText(/Мес\. план: 2\s500 ₽/)
  await expect(leisure.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '62')
  const cafes = page.getByRole('button', { name: /Кафе/ })
  await expect(cafes.locator('.tile-amount.deficit')).toHaveText('−500 ₽')
  await expect(cafes.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0')
  await expect(cafes.locator('.daily-progress')).toHaveAttribute('data-tone', 'empty')
  const lunch = page.getByRole('button', { name: /Обеды/ })
  await expect(lunch.getByRole('progressbar', { name: 'Остаток · Обеды' })).toHaveAttribute('aria-valuenow', '100')
  await expect(lunch.locator('.progress-fill')).toHaveAttribute('style', 'width: 100%;')
  const taxi = page.getByRole('button', { name: /Такси/ })
  await expect(taxi.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '20')
  await expect(taxi.locator('.daily-progress')).toHaveAttribute('data-tone', 'low')
  await expect(page.locator('.daily-tile .tile-plan')).toHaveCount(5)
  expect(await page.locator('.daily-tile').evaluateAll((tiles) => tiles.every((tile) =>
    tile.getBoundingClientRect().height <= 110 && tile.scrollWidth <= tile.clientWidth
    && [...tile.querySelectorAll('.plan-name, .tile-period, .tile-plan')].every((line) =>
      getComputedStyle(line).whiteSpace === 'nowrap' && line.scrollWidth <= line.clientWidth),
  ))).toBe(true)
  await expect(page.getByText('Не все конверты пополнены полностью. Ближайший доход — 18 дек.')).toBeVisible()
  await expect(page.locator('.panel-title h3')).toHaveText(['Повседневные конверты'])
  await expect(page.locator('.account-badge')).toHaveText(['Повседневная карта'])
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.getByText('Сейчас 0 ₽ — пополнятся с дохода 18 дек после счетов и целей.')).toBeVisible()
  await expect(page.locator('.panel-title h3')).toHaveText(['Разовые цели', 'Накопительные фонды'])
  await expect(page.locator('.account-badge')).toHaveText(['Шлюз + Фонды', 'Шлюз + Фонды'])
  await assertMobileLayout(page)
  await page.getByRole('button', { name: 'Бюджет', exact: true }).click()
  await groceries.click()
  const sheet = page.getByRole('dialog')
  const details = sheet.locator('.envelope-month-detail')
  await expect(details.locator('dt')).toHaveText(['Потрачено за месяц', 'Выделено на карту', 'Недельный лимит', 'План месяца'])
  await expect(details.locator('dd').first()).toHaveText('41,98 ₽')
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await expect(sheet).toHaveCount(0)

  await page.getByRole('button', { name: 'Платежи по датам' }).click()
  await expect(page.getByRole('button', { name: /Подписки/ }).locator('.bill-reserve')).toHaveText('Отложено')
  const health = page.getByRole('button', { name: /Здоровье/ })
  await expect(health.locator('.bill-reserve')).toHaveText(/Оплачено 7\s500 · в резерве 5\s700 ₽/)
  await expect(page.getByRole('button', { name: /Спортзал/ }).locator('.bill-reserve')).toHaveText('Оплачено')
  const subscription = page.getByRole('button', { name: /Подписка на музыку/ })
  await expect(subscription.locator('.bill-reserve')).toHaveText('Оплачено · резерв восполнится 18 дек')
  await expect(subscription.locator('.bill-reserve .positive')).toHaveText('Оплачено')
  await expect(page.getByRole('button', { name: /Второй абонемент/ }).locator('.bill-reserve')).toHaveText('В резерве 851 ₽ · остаток с дохода')
  await expect(page.getByRole('button', { name: /Кредиты/ }).locator('.bill-reserve')).toHaveText('Ждёт дохода')
  await subscription.click()
  await expect(sheet.locator('.bill-context')).toHaveText(
    'Оплачено 250 ₽ без резерва — сумма автоматически восполнится с дохода 18 дек. Делать ничего не нужно.',
  )
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await expect(sheet).toHaveCount(0)
  await health.click()
  await expect(sheet.locator('.bill-context')).toHaveText(/Оплачено 7\s500 ₽ · ещё 5\s700 ₽ в резерве · остаток с дохода/)
  await expect(sheet.locator('.sheet-description p')).toHaveText(/Два регулярных платежа в месяц\./)
  await expect(sheet.locator('.sheet-description li')).toHaveCount(0)
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await expect(sheet).toHaveCount(0)
  await page.getByRole('button', { name: /Подписки/ }).click()
  await expect(sheet.getByText(/В текущем месяце: 870 ₽ · со следующего: 1\s300 ₽/)).toBeVisible()
  await expect(sheet.getByLabel('Лимит в месяц, ₽')).toHaveCSS('user-select', 'text')
  await sheet.getByRole('button', { name: 'Закрыть' }).click()
  await expect(sheet).toHaveCount(0)
  await assertMobileLayout(page)

  await page.getByRole('button', { name: 'Счета' }).click()
  const gateway = page.locator('.account-row').filter({ hasText: 'Шлюз + Фонды' })
  for (const part of await page.locator('.account-parts').all()) if (await part.getAttribute('open') == null) await part.locator('summary').click()
  await expect(gateway.getByRole('listitem').filter({ hasText: 'Обязательные счета' })).toContainText(/17\s100 ₽/)
  await expect(gateway.getByRole('listitem').filter({ hasText: 'Разовые цели' })).toContainText(/20\s000 ₽/)
  await expect(gateway.getByRole('listitem').filter({ hasText: 'Фонды редких трат' })).toHaveCount(0)
  await expect(gateway.getByText('Подарки друзьям', { exact: true })).toBeVisible()
  const billsDetail = gateway.getByRole('listitem').filter({ hasText: 'Обязательные счета' }).locator('small')
  await expect(billsDetail).toHaveText('Подписки, Здоровье, Спортзал №1, Спортзал №2, Мобильная связь')
  expect(await billsDetail.evaluate((element) =>
    element.getBoundingClientRect().height > parseFloat(getComputedStyle(element).lineHeight)
      && element.scrollWidth <= element.clientWidth)).toBe(true)
  await expect(page.locator('.account-row').filter({ hasText: 'Расчётный' })
    .getByRole('listitem').filter({ hasText: 'Повседневные конверты' })).toContainText(/6\s250,5 ₽/)
  await assertMobileLayout(page)
})

test('limit impact and save stay visible when Android keyboard shrinks the visual viewport', async ({ page }) => {
  await openPlan(page, initialPlan())
  await page.getByRole('button', { name: 'Переключить тему' }).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  await page.getByRole('button', { name: 'Платежи по датам' }).click()
  await page.getByRole('button', { name: /Подписки/ }).click()
  const sheet = page.getByRole('dialog')
  const amount = sheet.getByLabel('Лимит в месяц, ₽')
  const impact = sheet.locator('.limit-impact')
  await expect(impact.locator('.limit-metric').first()).toHaveCSS('background-color', 'rgb(36, 47, 67)')
  const save = sheet.getByRole('button', { name: 'Сохранить' })
  const plus = sheet.getByRole('button', { name: 'Увеличить лимит' })
  const minus = sheet.getByRole('button', { name: 'Уменьшить лимит' })
  expect((await impact.boundingBox())!.y).toBeLessThan((await amount.boundingBox())!.y)
  await expect(plus).toHaveCSS('border-radius', '50%')
  await expect(minus).toHaveCSS('border-radius', '50%')
  await expect(amount).toHaveCSS('font-size', '24px')
  await sheet.getByText("Дополнительные настройки").click()
  await expect(sheet.getByRole('switch', { name: 'Активна в бюджете' })).toBeChecked()
  await plus.click()
  await expect(amount).toHaveValue(/1\s400/)
  await minus.click()
  await expect(amount).toHaveValue(/1\s300/)
  await sheet.getByRole('button', { name: '+500 ₽', exact: true }).click()
  await expect(amount).toHaveValue(/1\s800/)
  await amount.fill('3500')
  await plus.click()
  await expect(amount).toHaveValue(/4\s000/)
  await minus.click()
  await expect(amount).toHaveValue(/3\s500/)
  await expect(sheet.getByText('С декабря 2026 · учтётся в ближайшем Водопаде')).toBeVisible()
  await amount.focus()
  await page.evaluate(() => {
    const viewport = window.visualViewport!
    Object.defineProperty(viewport, 'height', { value: 335, configurable: true })
    viewport.dispatchEvent(new Event('resize'))
  })
  await expect.poll(async () => (await impact.boundingBox())!.y).toBeLessThan(120)
  for (const control of [amount, impact, save]) {
    await expect.poll(async () => {
      const bounds = (await control.boundingBox())!
      return bounds.y + bounds.height
    }).toBeLessThanOrEqual(335)
  }
  await assertMobileLayout(page)
})

test('goal shows purchases, contributions, net spending, and its remaining balance', async ({ page }) => {
  const data = initialPlan()
  data.goals.push({
    id: 4, name: 'Подарки друзьям', target_month: month, status: 'funded', funding_mode: 'asap',
    target_amount_minor: 2_000_000, funded_minor: 2_000_000, spent_minor: 925_000,
    gross_spent_minor: 1_250_000, refunded_minor: 325_000,
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const goal = page.getByRole('button', { name: /Подарки друзьям/ })
  await expect(goal).toContainText(/Осталось 10\s750 ₽/)
  await expect(goal).toContainText(/Ваши траты 9\s250 ₽/)
  await assertMobileLayout(page)

  await goal.click()
  const dialog = page.getByRole('dialog', { name: 'Редактировать цель' })
  await expect(dialog.locator('.goal-ledger dt')).toHaveText([
    'Собрано', 'Покупки', 'Вернули / скинулись', 'Ваши траты', 'Остаток',
  ])
  await expect(dialog.locator('.goal-ledger dd')).toHaveText([
    /20\s000 ₽/, /12\s500 ₽/, /\+3\s250 ₽/, /9\s250 ₽/, /10\s750 ₽/,
  ])
  await assertMobileLayout(page)
})

test('create, edit, finish, and delete one-off goals', async ({ page }) => {
  const data = initialPlan()
  let nextId = 10
  await page.route('**/api/goals{,/**}', route => {
    const method = route.request().method()
    if (method === 'POST') {
      const changes = route.request().postDataJSON()
      expect(route.request().headers()['idempotency-key']).toBeTruthy()
      const goal = { id: nextId++, status: 'active', funded_minor: 0, spent_minor: 0,
        gross_spent_minor: 0, refunded_minor: 0, ...changes } as Goal
      data.goals.push(goal)
      return route.fulfill({ status: 201, json: goal })
    }
    const id = Number(new URL(route.request().url()).pathname.split('/').at(-1))
    const goal = data.goals.find((item) => item.id === id)
    expect(goal).toBeDefined()
    if (method === 'DELETE') {
      data.goals = data.goals.filter(item => item.id !== id)
      return route.fulfill({ status: 204 })
    }
    expect(method).toBe('PATCH')
    Object.assign(goal!, route.request().postDataJSON())
    return route.fulfill({ json: goal })
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const sheet = page.getByRole('dialog')
  const add = async (name: string) => {
    await page.getByRole('button', { name: 'Добавить', exact: true }).click()
    await sheet.getByLabel('Название').fill(name)
    await sheet.getByLabel('Сумма, ₽').fill('20000')
    await sheet.getByRole('button', { name: 'Сохранить' }).click()
    await expect(sheet).toHaveCount(0)
  }
  await add('Подарки друзьям')
  const goal = page.getByRole('button', { name: /Подарки друзьям/ })
  await expect(goal).toContainText(/0 ₽ \/ 20\s000 ₽/)
  await expect(goal).toContainText(/осталось 20\s000 ₽/)
  await goal.click()
  await sheet.getByLabel('Сумма, ₽').fill('25000')
  await sheet.getByRole('button', { name: 'Сохранить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(goal).toContainText(/25\s000 ₽/)
  await goal.click()
  await sheet.getByRole('button', { name: 'Завершить' }).click()
  await expect(goal).toHaveCount(0)
  await expect(sheet).toHaveCount(0)
  expect(data.goals[0].status).toBe('completed')
  await add('Временная цель')
  await page.getByRole('button', { name: /Временная цель/ }).click()
  await sheet.getByRole('button', { name: 'Удалить', exact: true }).click()
  await sheet.getByRole('button', { name: 'Подтвердить удаление' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(page.getByRole('button', { name: /Временная цель/ })).toHaveCount(0)
  expect(data.goals).toHaveLength(1)
})

test('settle reimbursement, manage bindings with validation, and edit classification rules', async ({ page }) => {
  const data = initialPlan()
  await page.route('**/api/reimbursement/settle', route => {
    expect(route.request().postDataJSON()).toEqual({ raw_tx_id: 2, amount_minor: 60_000 })
    data.pending_reimbursement_minor = 0
    data.net_reimbursement_minor = 0
    return route.fulfill({ json: { settled_minor: 60_000 } })
  })
  const statuses = [400, 409, 422, 200]
  await page.route('**/api/accounts/bindings', route => {
    expect(route.request().method()).toBe('PUT')
    const bindings = route.request().postDataJSON().bindings as Binding[]
    expect(bindings).toContainEqual({ account_id: 1, role: 'gateway', is_primary: true })
    const status = statuses.shift()
    if (status !== 200) return route.fulfill({ status, json: status === 409 ? {} : { detail: `Ошибка ${status}` } })
    data.accounts[0].bindings = bindings.filter(({ account_id }) => account_id === 1)
    return route.fulfill({ json: { bindings } })
  })
  await page.route('**/api/rules/3', route => {
    if (route.request().method() === 'DELETE') {
      data.merchant_rules = []
      return route.fulfill({ status: 204 })
    }
    expect(route.request().postDataJSON()).toEqual({ auto_approve: true })
    data.merchant_rules[0].auto_approve = true
    return route.fulfill({ json: data.merchant_rules[0] })
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const sheet = page.getByRole('dialog')
  await expect(page.getByRole('button', {name:'Отметить возврат'})).toHaveCount(0)
  await page.getByRole('button',{name:'Счета',exact:true}).click()
  await page.getByRole('button', { name: 'Отметить возврат' }).click()
  await sheet.getByLabel('Сумма частичного возврата, ₽').fill('600')
  await sheet.getByRole('button', { name: 'Подтвердить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(page.getByText('Вернуть на карту')).toHaveCount(0)
  await page.getByRole('button', { name: 'Счета' }).click()
  await page.getByText('Настройки счетов').click()
  await page.getByRole('button', { name: 'Роли счетов' }).click()
  await sheet.getByLabel('Добавить роль · Расчётный').selectOption('gateway')
  await sheet.getByLabel('Основной').last().check()
  const save = sheet.getByRole('button', { name: 'Сохранить привязку' })
  for (const error of ['Ошибка 400', /Данные изменились/, 'Ошибка 422']) {
    await save.click()
    await expect(sheet.getByRole('alert')).toHaveText(error)
  }
  await save.click()
  await expect(sheet).toHaveCount(0)
  await expect(page.getByText('Банк А · Повседневная карта · Шлюз')).toBeVisible()

  const rule = page.getByRole('button', { name: /Аптечная сеть/ })
  await expect(rule).toBeHidden()
  await page.getByText('Правила классификации (1)').click()
  await expect(rule).toContainText('Спрашивать')
  await rule.click()
  await sheet.getByLabel('Подтверждать автоматически').check()
  await sheet.getByRole('button', { name: 'Сохранить' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(rule).toContainText('Авто')
  await rule.click()
  await sheet.getByRole('button', { name: 'Удалить правило' }).click()
  await sheet.getByRole('button', { name: 'Подтвердить удаление' }).click()
  await expect(sheet).toHaveCount(0)
  await expect(rule).toHaveCount(0)
})

test('cover only part of a daily deficit with another daily category', async ({ page }) => {
  const data = initialPlan()
  data.envelopes.push(envelope(7, { name: 'Кафе', slug: 'cafes', available_minor: -56_800, spent_minor: 56_800 }))
  await page.route('**/api/reallocate/options?target_envelope_id=7', route => route.fulfill({ json: {
    deficit_minor: 56_800, sources: [{ kind: 'daily', id: 3, name: 'Продукты', available_minor: 95_000 }],
  } }))
  let moved = 0
  await page.route('**/api/reallocate', route => {
    const body = route.request().postDataJSON()
    expect(body).toEqual({ target_envelope_id: 7, source_kind: 'daily', source_id: 3, amount_minor: 20_050 })
    moved = body.amount_minor
    return route.fulfill({ json: { amount_minor: moved } })
  })
  await openPlan(page, data)
  await page.getByRole('button', { name: /Кафе/ }).click()
  await page.getByRole('button', { name: 'Покрыть дефицит' }).click()
  const form = page.getByRole('dialog')
  await form.getByRole('button', { name: '350 ₽', exact: true }).click()
  await expect(form.getByText('Осталось покрыть: 218 ₽')).toBeVisible()
  await expect(form.getByText('Останется в «Продукты»: 600 ₽')).toBeVisible()
  await form.getByLabel('Сумма покрытия, ₽').fill('350,')
  await expect(form.getByRole('button', { name: /Покрыть / })).toBeDisabled()
  await form.getByLabel('Сумма покрытия, ₽').fill('569')
  await expect(form.getByRole('button', { name: /Покрыть / })).toBeDisabled()
  await form.getByLabel('Сумма покрытия, ₽').fill('200,50')
  await form.getByRole('button', { name: 'Покрыть 200,5 ₽' }).click()
  await expect(form).toBeHidden()
  expect(moved).toEqual(20_050)
})

test('budget summary separates savings, current service reserve and future funding', async ({ page }) => {
  const data = initialPlan()
  data.savings_balance_minor = 3_005_025
  data.last_sync_at = '2026-12-21T19:41:00Z'
  Object.assign(data.envelopes.find(e => e.slug === 'subscriptions')!, {
    available_minor: 87_000, service_reserve_minor: 87_000, future_reserve_minor: 130_000,
  })
  await openPlan(page, data)
  await page.getByRole("button", {name:"Синхронизация", exact:true}).click()
  await expect(page.getByText(/Синхронизировано.*22:41 МСК/)).toBeVisible()
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await expect(page.locator('section').filter({ hasText: 'Общая копилка' }).first()).toContainText(/30\s050,25 ₽/)
  await page.getByRole('button', { name: 'Бюджет', exact: true }).click()
  await page.getByText(/Все лимиты на месяц/).click()
  await assertMobileLayout(page)
  await page.locator('details.plan-section').getByRole('button', { name: /Подписки/ }).click()
  const sheet = page.getByRole('dialog')
  await expect(sheet.getByText('Из них на годовые сервисы').locator('..')).toContainText('870 ₽')
  await expect(sheet.getByText('Отдельно на будущие месяцы').locator('..')).toContainText(/1\s300 ₽/)
  await expect(sheet.getByLabel('Лимит в месяц, ₽')).toBeEditable()
})

test('new accumulating fund starts empty and its ceiling can be changed', async ({page}) => {
  const data = initialPlan()
  data.budget_version = '2026-12-01:99'
  await page.route('**/api/funds', route => {
    const body = route.request().postDataJSON()
    expect(body).toEqual({name: 'Велосипед', monthly_plan_minor: 35000, fund_limit_minor: 400000})
    expect(route.request().headers()['x-budget-version']).toBe(data.budget_version)
    data.envelopes.push(envelope(73,{layer: 'sinking_fund', ...body}))
    return route.fulfill({status: 201, json:{id:73}})
  })
  await page.route('**/api/envelopes/73', route => {
    Object.assign(data.envelopes.at(-1)!,route.request().postDataJSON())
    return route.fulfill({status:204})
  })
  await openPlan(page,data)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await page.getByRole('button',{name:'Создать фонд'}).click()
  const form=page.getByRole('dialog')
  await form.getByLabel('Название').fill('Велосипед')
  await form.getByLabel('Взнос в месяц, ₽').fill('350')
  await form.getByLabel('Предел накоплений, ₽').fill('4000')
  await form.getByRole('button',{name:'Создать'}).click()
  const tile=page.getByRole('button',{name:/Велосипед/})
  await tile.click()
  await form.getByText('Изменить взнос и предел').click()
  await form.getByLabel('Предел накоплений, ₽').fill('5000')
  await form.getByRole('button',{name:'Сохранить'}).click()
  await expect(tile).toContainText(/Предел: 5\s000 ₽/)
})

test('gift budget separates one-off goals, previews ceilings and never writes on close', async ({page}) => {
  const data = initialPlan()
  data.envelopes.push(envelope(19, {slug:'gifts_flowers',name:'Подарки и цветы',layer:'sinking_fund',
    available_minor:200000,allocated_minor:200000,monthly_plan_minor:200000,fund_limit_minor:500000}))
  data.goals.push({id:41,name:'Подарки друзьям',target_month:month,status:'funded',funded_minor:2000000,
    spent_minor:1561200,gross_spent_minor:1561200,refunded_minor:0,target_amount_minor:2000000,funding_mode:'asap'})
  let saved = 0
  await page.route('**/api/envelopes/19', route => {
    saved++
    const changes=route.request().postDataJSON()
    expect(changes).toEqual({monthly_plan_minor:300000,fund_limit_minor:2000000,is_active:true})
    Object.assign(data.envelopes.at(-1)!,changes)
    return route.fulfill({status:204})
  })
  await openPlan(page,data)
  await expect(page.locator('.month-structure')).toContainText(/93\s185 ₽/)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  const gifts=page.locator('.fund-tile').filter({hasText:'Подарки и цветы'})
  await expect(gifts).toHaveCount(1)
  await expect(gifts).not.toContainText('Подарки друзьям')
  await expect(page.getByText('Подарки друзьям',{exact:true})).toHaveCount(1)
  await expect(page.locator('.goal-action')).toContainText(/4\s388 ₽/)
  await expect(gifts).toContainText('Взнос за месяц внесён')
  await gifts.click()
  await page.getByText('Изменить взнос и предел').click()
  const sheet=page.getByRole('dialog')
  await sheet.getByText('Сколько нужно на подарки за год?').click()
  await expect(sheet.getByText('Предел ниже', {exact:false})).toContainText(/15\s000 ₽/)
  await sheet.getByText(/Примерить/).click()
  await expect(sheet.getByText('Расходы за год').locator('..')).toContainText(/36\s000 ₽/)
  await expect(sheet.getByText('Остаток через год без трат').locator('..')).toContainText(/20\s000 ₽/)
  await sheet.getByLabel('Новый год, ₽').fill('')
  await expect(sheet.getByText('Введите обе суммы, можно 0.')).toBeVisible()
  await sheet.getByLabel('Новый год, ₽').fill('8000')
  await expect(sheet.getByText('Нужно в среднем в месяц').locator('..')).toContainText(/2\s000 ₽/)
  await assertMobileLayout(page)
  await sheet.getByRole('button',{name:'Закрыть'}).click()
  await sheet.getByRole('button',{name:'Не сохранять'}).click()
  expect(saved).toBe(0)
  await gifts.click()
  await page.getByText('Изменить взнос и предел').click()
  await sheet.getByText(/Примерить/).click()
  await sheet.getByRole('button',{name:/Сохранить/}).click()
  await expect(gifts).toContainText(/Ещё в этом месяце: 1\s000 ₽/)
  expect(saved).toBe(1)
})

test('fund a goal once, preview the missing amount and compare savings scenarios', async ({page}) => {
  const data = initialPlan()
  data.budget_version = '2026-12-01:99'
  data.savings_balance_minor = 1000000
  data.month_result = { start:'2026-12-03', through:'2026-12-22', income_minor:15414300, saved_minor:2807209, interest_minor:2770, goal_spent_minor:1561200, closing_minor:0 }
  let writes = 0
  await page.route('**/api/goals', route => {
    const request = route.request()
    const body = request.postDataJSON()
    expect(body.from_fund).toEqual({fund_id:1,amount_minor:500000})
    expect(request.headers()['x-budget-version']).toBe(data.budget_version)
    expect(request.headers()['idempotency-key']).toBeTruthy()
    writes++
    data.goals.push({...body,id:8,status:'active',funded_minor:500000,spent_minor:0,refunded_minor:0,gross_spent_minor:0})
    data.envelopes[0].available_minor -= 500000
    return route.fulfill({status:201,json:{id:8}})
  })
  await openPlan(page,data)
  await page.getByRole('button', { name: 'Отчёты', exact: true }).click()
  await page.getByText(/Итоги месяца/).click()
  await expect(page.locator('.report-totals')).toContainText(/28\s072,09/)
  await assertMobileLayout(page)
  await page.getByRole('button', { name: 'Фонды', exact: true }).click()
  await page.getByRole('button',{name:'Добавить',exact:true}).click()
  const dialog=page.getByRole('dialog')
  await dialog.getByLabel('Название').fill('Лечение')
  await dialog.getByLabel('Сумма, ₽').fill('7000')
  await dialog.getByLabel('Взять из фонда').selectOption('1')
  await dialog.getByLabel('Сумма из фонда, ₽').fill('6001')
  await expect(dialog.getByRole('button',{name:'Сохранить'})).toBeDisabled()
  await dialog.getByLabel('Сумма из фонда, ₽').fill('5000')
  await expect(dialog.getByText('Ещё из дохода').locator('..')).toContainText(/2\s000 ₽/)
  await dialog.getByRole('button',{name:/Сохранить и перенести/}).click()
  await expect(dialog).toHaveCount(0)
  expect(writes).toBe(1)
  await page.getByText('Прогноз накоплений').click()
  const forecast=page.locator('.savings-forecast')
  await expect(forecast).toContainText(/154\s445 ₽/)
  await forecast.getByLabel(/Доп. доход/).check()
  await expect(forecast).toContainText(/244\s445 ₽/)
  await forecast.getByLabel(/Вычесть/).uncheck()
  await expect(forecast).toContainText(/246\s445 ₽/)
  await assertMobileLayout(page)
})

test('prefer leftover taxi money to groceries without making any transfer',async ({page})=>{
  const data=initialPlan()
  data.envelopes.push(envelope(7,{slug:'cafes',name:'Кафе',available_minor:-56800,spent_minor:56800}),envelope(16,{slug:'taxi_card_legacy',name:'Такси · остаток',available_minor:124047,monthly_plan_minor:0}))
  await page.route('**/api/reallocate/options?target_envelope_id=7',route=>route.fulfill({json:{deficit_minor:56800,sources:[{kind:'daily',id:3,name:'Продукты',available_minor:800000},{kind:'daily',id:16,name:'Такси · остаток',available_minor:124047}]}}))
  await openPlan(page,data)
  await page.getByRole('button',{name:/Кафе/}).click()
  await page.getByRole('button',{name:'Покрыть дефицит'}).click()
  const sheet=page.getByRole('dialog')
  await expect(sheet.getByLabel('Из какой категории')).toHaveValue('daily:16')
  await expect(sheet).toContainText('остаток старого лимита')
  await sheet.getByRole('button',{name:'Закрыть'}).click()
})

for (const width of [320, 360, 430]) {
  test(`bottom navigation, daily balances and store rankings at ${width}px`, async ({page}) => {
    await page.setViewportSize({width, height: 800})
    const data = initialPlan()
    data.last_sync_at = '2026-12-21T19:41:00Z'
    data.savings_balance_minor = 3_005_025
    data.shops = [{id:3,name:'У дома',net:10000,count:6},{id:3,name:'Рынок',net:30000,count:1}]
    for (const [i,name] of ['Кафе','Обеды','Для дома','Досуг','Такси'].entries()) {
      data.envelopes.push(envelope(i+6, {name, available_minor: 143200, allocated_minor: 200000}))
    }
    await openPlan(page,data,route=>route.fulfill({json:{synced:true}}))
    const dock = page.getByRole('navigation',{name:'Разделы',exact:true})
    await expect(dock.getByRole('button')).toHaveText(['Календарь','Бюджет','Фонды','Счета','Отчёты'])
    await expect(page.locator('.daily-tile')).toHaveCount(6)
    await expect(page.locator('.everyday')).toBeInViewport({ratio:1})
    await expect(page.locator('.savings-card,.report-overview')).toHaveCount(0)
    expect(await page.evaluate(()=>document.querySelector('.daily-tile:last-child')!.getBoundingClientRect().bottom < document.querySelector('.dock')!.getBoundingClientRect().top)).toBe(true)
    await page.evaluate(()=>window.scrollTo(0,document.documentElement.scrollHeight))
    expect(await page.evaluate(()=>document.querySelector('main')!.getBoundingClientRect().bottom <= document.querySelector('.dock')!.getBoundingClientRect().top)).toBe(true)
    for (const name of ['Календарь','Бюджет','Фонды','Счета','Отчёты']) {
      const button = dock.getByRole('button',{name,exact:true})
      await button.click()
      await expect(button).toHaveAttribute('aria-current','page')
      await expect.poll(()=>page.evaluate(()=>window.scrollY)).toBe(0)
      await assertMobileLayout(page)
      expect(await button.evaluate(el=>el.scrollWidth<=el.clientWidth && el.clientHeight>=44)).toBe(true)
    }
    await page.getByText(/Продукты ·/).click()
    const shops = page.locator('.history[open] .plan-row')
    await expect(shops.first()).toContainText('Рынок')
    await page.getByRole('button',{name:'По частоте'}).click()
    await expect(shops.first()).toContainText('У дома')
  })
}

for (const width of [320,360,430]) {
  test(`privacy, trends, editing and both themes at ${width}px`, async ({page})=>{
    await page.setViewportSize({width,height:800})
    const data=initialPlan()
    data.month_result={start:'2026-12-03',through:'2026-12-05',income_minor:15414300,saved_minor:2807209,interest_minor:2770,goal_spent_minor:1561200,closing_minor:0}
    data.savings_balance_minor=12950000
    data.savings_curve=[10000000,13500000,12500000,12950000]
    data.envelopes.push(envelope(18,{slug:'clothes_care',name:'Одежда, уход и редкие покупки',layer:'sinking_fund',fund_limit_minor:5000000,available_minor:3750123}))
    data.shops=[{name:'Длинное название магазина в торговом центре',id:3,net:250000,count:2,gross:300000}]
    data.store_stats={day:5,changes:{'3':-50000},largest:{name:'Магазин',amount:250000},frequent:{name:'Магазин',count:2}}
    await openPlan(page,data,route=>route.fulfill({json:{synced:true}}))
    const dock=page.locator('.dock')
    const show = async (label:string)=>dock.getByRole('button',{name:label,exact:true}).click()
    for (const theme of ['light','dark']) {
      await expect(page.locator('html')).toHaveAttribute('data-theme',theme)
      for(const title of ['Календарь','Бюджет','Фонды','Счета','Отчёты']) {
        await show(title)
        await assertMobileLayout(page)
        if(title==='Фонды') await expect(page.locator('.savings-line polyline')).toHaveAttribute('points',/0,48 /)
        if(title==='Отчёты') {
          await page.getByText('К прошлому месяцу',{exact:false}).click()
          await page.locator('.store-group summary').click()
          await expect(page.locator('.store-group')).toContainText(/в среднем 1\s500 ₽/)
          await page.getByText(/Итоги месяца/).click()
          await assertMobileLayout(page)
        }
        const clipped=await page.locator('main :is(.tile-amount,.plan-name,.account-heading,.tile-plan,.money,.report-table,.plan-row),.dock button').evaluateAll(nodes=>nodes.filter(n=>n.clientWidth && n.scrollWidth>n.clientWidth+1).map(n=>[n.className,n.parentElement?.className,n.clientWidth,n.scrollWidth]))
        expect(clipped).toEqual([])
      }
      await page.getByRole('button',{name:'Переключить тему'}).click()
    }
    await page.getByRole('button',{name:'Скрыть суммы'}).click()
    for(const title of ['Календарь','Бюджет','Фонды','Счета','Отчёты']) {
      await show(title)
      await expect(page.locator('main')).not.toContainText(/\d/)
      await expect(page.locator('main svg,main input, main [role=progressbar]')).toHaveCount(0)
    }
    await page.getByRole('button',{name:'Показать суммы'}).click()
    await show('Бюджет')
    await page.getByRole('button',{name:/Продукты/}).click()
    const input=page.getByLabel('Лимит в месяц, ₽')
    await input.fill('17000')
    await expect(input).toHaveValue(/17\s000/)
    await page.keyboard.press('Escape')
    await page.getByText('Продолжить редактирование').click()
    await expect(input).toHaveValue(/17\s000/)
    await page.getByText('Закрыть',{exact:true}).click()
    await page.getByText('Не сохранять',{exact:true}).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
  })
}

for (const width of [320,360,430]) {
  test(`month picker, animated disclosure, forecast and dock at ${width}px`, async ({page})=>{
    await page.setViewportSize({width,height:760})
    const data=initialPlan()
    data.savings_balance_minor=1000000
    data.month_result={start:'2026-12-03',through:'2026-12-23',income_minor:15000000,saved_minor:3500000,interest_minor:0,closing_minor:0,goal_spent_minor:0}
    data.goals=[{id:2,name:'Курс',status:'active',funding_mode:'asap',target_amount_minor:300000,funded_minor:0,spent_minor:0,refunded_minor:0,gross_spent_minor:0,target_month:'2027-01'}]
    await page.route('**/api/snapshot?year_month=2026-11',route=>route.fulfill({json:{...data,year_month:'2026-11',month_result:{...data.month_result,start:'2026-11-01',through:'2026-11-30',income_minor:8000000},shops:[{name:'лавка',id:3,net:250000,count:1}]}}))
    await openPlan(page,data,route=>route.fulfill({json:{synced:true}}))
    await page.evaluate(()=>document.documentElement.style.setProperty('--tg-safe-area-inset-bottom','28px'))
    const dock=page.locator('.dock')
    expect(await dock.evaluate(el=>[el.getBoundingClientRect().bottom===innerHeight,getComputedStyle(el).paddingBottom])).toEqual([true,'33px'])
    await dock.getByText('Отчёты').click()
    const summary=page.locator('.report-summary')
    await expect(summary).toHaveCSS('list-style-type','none')
    expect(await summary.evaluate((el:HTMLElement)=>{el.click();return el.parentElement!.getAnimations().length})).toBeGreaterThan(0)
    await summary.evaluate((el:HTMLElement)=>{el.click();el.click()})
    await expect(page.locator('.report-totals')).toBeVisible()
    await page.locator('.month-current').click()
    const sheet=page.getByRole('dialog',{name:'Месяц отчёта'})
    await expect(sheet.locator('.month-year button')).toHaveCount(12)
    await sheet.getByRole('button',{name:/ноябрь 2026/i}).click()
    await expect(sheet).toHaveCount(0)
    await expect(page.locator('.report-overview')).toContainText(/80\s000 ₽/)
    await expect(summary).toContainText('30 ноя')
    await expect(page.locator('.store-group')).toContainText(/2\s500 ₽/)
    await page.getByLabel('Следующий месяц').click()
    await expect(page.locator('.report-overview')).toContainText(/150\s000 ₽/)
    await expect(page.locator('.store-group')).toHaveCount(0)
    await dock.getByText('Фонды').click()
    await page.getByText('Прогноз накоплений').click()
    const panel=page.locator('.forecast-panel')
    await panel.getByRole('button',{name:'6 мес.'}).click()
    await expect(panel.locator('.forecast-answer')).toContainText(/299\s890 ₽/)
    await panel.getByRole('switch',{name:/Доп. доход/}).check()
    await expect(panel.locator('.forecast-answer')).toContainText(/479\s890 ₽/)
    await panel.getByRole('switch',{name:/Вычесть/}).uncheck()
    await expect(panel.locator('.forecast-answer')).toContainText(/482\s890 ₽/)
    await panel.getByText('Из чего сложилась сумма').click()
    await expect(panel.locator('.forecast-math')).toContainText(/180\s000 ₽/)
    await assertMobileLayout(page)
    await page.emulateMedia({reducedMotion:'reduce'})
    await page.getByText('Прогноз накоплений').click()
    await expect(panel).toBeHidden()
    await page.getByText('Прогноз накоплений').click()
    expect(await panel.evaluate(el=>el.parentElement!.getAnimations().length)).toBe(0)
  })
}

for (const width of [320,360,430]) {
  test(`separate limit groups, fund overview and one transfer at ${width}px`, async ({page})=>{
    await page.setViewportSize({width,height:760})
    const data=initialPlan()
    data.reimbursement_transfers=[]
    data.net_reimbursement_minor=data.pending_reimbursement_minor=242400
    data.accounts[0].balance_audit={bank_minor:625050,budget_minor:625050,difference_minor:0,status:'reimbursement_pending',components_minor:{reimbursement:-242400}}
    data.accounts.push({...data.accounts[0],id:15,title:'Счёт расходов',bindings:[{role:'gateway',is_primary:true}],balance_audit:{bank_minor:625050,budget_minor:625050,difference_minor:0,status:'reimbursement_pending',components_minor:{reimbursement:242400}}})
    await openPlan(page,data,route=>route.fulfill({json:{synced:true}}))
    await page.locator('.all-limits summary').click()
    const groups=page.locator('.limit-group')
    await expect(groups.locator('h4')).toHaveText(['Обязательные платежи','Повседневные расходы','Накопительные фонды'])
    await expect(groups.locator('header strong')).toHaveText([/32\s585 ₽/,/42\s100 ₽/,/16\s500 ₽/])
    await expect(groups.locator('header').first()).not.toHaveCSS('background-color','rgba(0, 0, 0, 0)')
    await assertMobileLayout(page)
    await groups.getByRole('button',{name:/Аптека/}).click()
    const dialog=page.getByRole('dialog')
    await expect(dialog.locator('.fund-summary')).toContainText(/6\s000 ₽/)
    await expect(dialog.locator('input')).toHaveCount(0)
    await dialog.getByText('Изменить взнос и предел').click()
    await expect(dialog.getByLabel('Взнос в месяц, ₽')).toBeEditable()
    await expect(dialog.locator('.limit-impact')).toBeHidden()
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await page.locator('.dock').getByText('Фонды').click()
    await expect(page.getByText(/Вернуть на карту|Отметить возврат/)).toHaveCount(0)
    await page.locator('.dock').getByText('Счета').click()
    const statuses=page.locator('.transfer-state')
    await expect(statuses).toHaveCount(2)
    await expect(statuses.first()).toContainText(/Ожидается возврат.*2\s424 ₽/)
    await expect(statuses.last()).toContainText(/Вернуть на карту.*2\s424 ₽/)
    await expect(page.getByText('Отметить возврат')).toHaveCount(0)
    await expect(statuses.last()).toHaveCSS('background-color',await statuses.first().evaluate(el=>getComputedStyle(el).backgroundColor))
    await assertMobileLayout(page)
  })
}

for (const width of [320,360,430]) test(`multi-source coverage at ${width}px`, async ({page})=>{
  await page.setViewportSize({width,height:760})
  const data=initialPlan()
  data.budget_version='batch-v1'
  data.envelopes.push(envelope(7,{slug:'leisure',name:'Досуг',available_minor:-217097,spent_minor:280000}),
    envelope(16,{slug:'taxi_card_legacy',name:'Такси · остаток',available_minor:124047}),
    envelope(12,{slug:'cafes',name:'Кафе и рестораны',available_minor:76900}),
    envelope(14,{slug:'household',name:'Для дома',available_minor:84167}))
  const sources=data.envelopes.filter(e=>[12,14,16].includes(e.id)).map(({id,name,available_minor})=>({id,name,available_minor,kind:'daily'}))
  await page.route('**/api/reallocate/options?target_envelope_id=7',route=>route.fulfill({json:{deficit_minor:217097,sources}}))
  let writes=0
  await page.route('**/api/reallocate/daily',route=>{
    const req=route.request()
    expect(req.headers()['x-budget-version']).toBe('batch-v1')
    expect(req.headers()['idempotency-key']).toBeTruthy()
    expect(req.postDataJSON()).toEqual({target_envelope_id:7,parts:[{source_id:16,amount_minor:124047},{source_id:12,amount_minor:43050},{source_id:14,amount_minor:50000}]})
    writes++
    return route.fulfill({json:{amount_minor:217097}})
  })
  await openPlan(page,data)
  await page.getByRole('button',{name:/Досуг/}).click()
  await page.getByRole('button',{name:'Покрыть дефицит'}).click()
  const sheet=page.getByRole('dialog')
  const cat=sheet.getByLabel('Для дома')
  await expect(cat).toHaveValue('')
  await cat.fill('900')
  await expect(sheet.locator('.primary')).toBeDisabled()
  await cat.fill('500')
  await expect(sheet.locator('.primary')).toBeDisabled()
  await sheet.getByLabel('Кафе и рестораны').fill('430,50')
  await expect(sheet).toContainText('Осталось покрыть: 0 ₽')
  await expect(sheet).toContainText('Останется 341,67 ₽')
  expect(writes).toBe(0)
  for(const theme of ['dark','light']) {
    await page.evaluate(t=>document.documentElement.dataset.theme=t,theme)
    await page.setViewportSize({width,height:405})
    await cat.focus()
    await cat.evaluate(el=>el.scrollIntoView({block:"center"}))
    await expect(cat).toBeInViewport({ratio:0.98})
    await sheet.evaluate(async el=>{await Promise.all(el.getAnimations({subtree:true}).filter(a=>a.effect?.getTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{})))})
    expect(await sheet.evaluate(el=>el.scrollWidth<=el.clientWidth && [...el.querySelectorAll('input,button')].every(e=>e.getBoundingClientRect().height>=44))).toBe(true)
    await assertMobileLayout(page)
  }
  await sheet.getByRole('button',{name:/Покрыть 2\s170,97 ₽/}).click()
  await expect(sheet).toBeHidden()
  expect(writes).toBe(1)
})

test('store frequency changes categories and bars, with an independent merchant search',async({page})=>{
  await page.setViewportSize({width:320,height:680})
  const data=initialPlan()
  data.envelopes.push(envelope(9,{name:'Досуг',slug:'leisure'}))
  data.shops=[{name:'Перекрёсток',id:3,net:25000,count:6},{name:'Лавка',id:3,net:30000,count:1},{name:'Парк',id:9,net:100000,count:2}]
  data.merchants=data.shops.map(({name,count,net})=>({name,count,net}))
  await openPlan(page,data)
  await page.getByRole('button',{name:'Отчёты'}).click()
  const groups=page.locator('.store-group')
  await expect(groups.first()).toContainText('Досуг')
  await groups.last().locator('summary').click()
  await page.getByRole('button',{name:'По частоте'}).click()
  await expect(groups.first()).toHaveAttribute('open','')
  await expect(groups.first().locator('summary')).toContainText('7 пок.')
  await expect(groups.first().locator('.shop-line').first()).toContainText('Перекрёсток')
  expect(await groups.last().locator('summary i').evaluate(el=>parseFloat(el.style.width))).toBeCloseTo(200/7,2)
  await page.getByRole('button',{name:'Все магазины'}).click()
  const search=page.getByRole('searchbox')
  await search.fill('перекре')
  await expect(page.locator('.shop-line')).toHaveCount(1)
  await expect(page.locator('.shop-line')).toContainText('250 ₽')
  await search.fill('неизвестный')
  await expect(page.getByText('Магазинов с таким названием нет.')).toBeVisible()
  await assertMobileLayout(page)
})

test('a lost settlement reply reuses the same key and switching transfers resets the amount',async({page})=>{
  const data=initialPlan()
  data.reimbursement_transfers.push({raw_tx_id:15,date:'2026-12-05',amount_minor:110000})
  const keys:string[]=[]
  await page.route('**/api/reimbursement/settle',route=>{
    keys.push(route.request().headers()['idempotency-key'])
    return keys.length===1 ? route.abort() : route.fulfill({json:{settled_minor:20000}})
  })
  await openPlan(page,data)
  await page.getByRole('button',{name:'Счета',exact:true}).click()
  await page.getByRole('button',{name:'Отметить возврат'}).click()
  const sheet=page.getByRole('dialog'),amount=sheet.getByLabel('Сумма частичного возврата, ₽')
  await amount.fill('300')
  await sheet.locator('select[name=transfer]').selectOption('15')
  await expect(amount).toHaveValue('')
  await amount.fill('200')
  const save=sheet.getByRole('button',{name:'Подтвердить'})
  await save.click()
  await expect(sheet.getByRole('alert')).toBeVisible()
  await save.click()
  await expect(sheet).toBeHidden()
  expect(keys.length).toBe(2)
  expect(keys[0]).toBeTruthy()
  expect(keys[1]).toBe(keys[0])
})

test('both failed initial views reconnect together when online',async({page})=>{
  let online=false
  await page.route('https://telegram.org/**', route=>route.fulfill({body:''}))
  await page.route('**/api/timeline?days=45',route=>online?route.fulfill({json:timeline}):route.abort())
  await page.route('**/api/plan',route=>online?route.fulfill({json:initialPlan()}):route.abort())
  await page.route('**/api/plan/sync',route=>route.fulfill({json:{synced:true}}))
  await page.goto('/')
  await expect(page.getByText('Повторить',{exact:true})).toBeVisible()
  online=true
  await page.evaluate(()=>window.dispatchEvent(new Event('online')))
  await expect(page.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button',{name:'Бюджет'}).click()
  await expect(page.locator('.daily-tile').first()).toBeVisible()
})

for (const width of [320,360,430]) test(`daily guide and non-mutating purchase at ${width}px`, async ({page})=>{
  await page.setViewportSize({width,height:700})
  const data=initialPlan()
  data.savings_balance_minor=3_005_025
  data.month_result={start:'2026-12-01',through:'2026-12-01',income_minor:14000000,saved_minor:1500000,closing_minor:0,interest_minor:10000,goal_spent_minor:0}
  Object.assign(data.envelopes[2],{allocated_minor:104198,available_minor:100000,weekly_remaining_minor:12000})
  const requests:string[]=[]
  page.on('request',req=>{if(req.method()!=='GET'&&!req.url().endsWith('/plan/sync'))requests.push(req.url())})
  await openPlan(page,data)
  await page.getByRole('button',{name:'Календарь',exact:true}).click()
  await page.locator('.guide-hero').click()
  const sheet=page.getByRole('dialog')
  await expect(sheet.locator('.guide-total')).toContainText('20 ₽')
  await sheet.getByRole('button',{name:'Проверить покупку'}).click()
  await expect(sheet.locator('option')).toHaveCount(4)
  const input=sheet.getByLabel('Стоимость, ₽')
  await sheet.getByLabel('Откуда потратить').selectOption('3')
  await input.fill('250')
  await expect(sheet).toContainText('Сверх недельного остатка 130 ₽')
  await sheet.getByLabel('Откуда потратить').selectOption('1')
  await input.fill('6000,01')
  await expect(sheet).toContainText('На покупку не хватает 0,01 ₽')
  for(const theme of ['dark','light']) {
    await page.evaluate(t=>document.documentElement.dataset.theme=t,theme)
    await page.setViewportSize({width,height:380})
    await input.focus()
    await expect(input).toBeInViewport()
    await expect(sheet.locator('.purchase-result')).toBeInViewport()
    expect(await sheet.evaluate(el=>el.scrollWidth<=el.clientWidth && [...el.querySelectorAll('input,button,select')].every(e=>e.getBoundingClientRect().height>=44))).toBe(true)
  }
  await sheet.getByRole('button',{name:'Закрыть'}).click()
  await page.setViewportSize({width,height:700})
  await page.getByRole('button',{name:'Фонды',exact:true}).click()
  await expect(page.locator('.savings-target')).toContainText(/Осталось 5\s000 ₽/)
  await page.getByRole('button',{name:'Скрыть суммы'}).click()
  await expect(page.locator('.savings-target,.guide-hero')).toHaveCount(0)
  expect(requests).toEqual([])
})

function planningExample() {
  const data = initialPlan()
  data.savings_balance_minor = 1_000_000
  data.budget_version = '2026-12-01:99'
  data.month_result = {start:'2026-12-01',through:'2026-12-01',income_minor:14000000,saved_minor:5100000,interest_minor:15000,closing_minor:0,goal_spent_minor:0,pending_count:2}
  data.planning_income = [
    {id:2, name:'Аренда', expected_amount_minor:4000000, is_reliable:true},
    {id:3, name:'Зарплата', expected_amount_minor:10000000, is_reliable:true},
  ]
  data.goals = [{id:91,name:'Поездка на выходные',target_month:'2027-03',preferred_day:8,target_amount_minor:900000,
    funded_minor:400000,spent_minor:100000,gross_spent_minor:100000,refunded_minor:0,status:'active',funding_mode:'asap'}]
  data.planned_expenses=[{name:'Страховка',date:'2027-01-03',amount_minor:161100,reserved_minor:161100}]
  data.forecast_adjustments={'2027-01':750000}
  data.envelopes[2].plan_snapshot_minor = 4100
  return data
}

for (const width of [320,390,430]) test(`annual planning, local scenario and month health at ${width}px`, async({page})=>{
  await page.setViewportSize({width,height:720})
  const data = planningExample()
  const writes:string[]=[]
  page.on('request',req=>{if(req.method()!=='GET'&&!req.url().endsWith('/plan/sync'))writes.push(req.url())})
  await openPlan(page,data,route=>route.fulfill({json:{synced:true}}))
  const dialog=page.getByRole('dialog')
  const check=async (target: ReturnType<typeof page.locator>) => {
    await target.evaluate(async el=>{await Promise.all(el.getAnimations({subtree:true}).filter(a=>a.effect?.getTiming().iterations!==Infinity).map(a=>a.finished.catch(()=>{})))})
    for (const theme of ['dark','light']) {
      await page.evaluate(t=>document.documentElement.dataset.theme=t,theme)
      const problems=await target.evaluate(el=>[el,...el.querySelectorAll('button,summary,input,select,.horizon-line,.horizon-total,.year-grid')].filter(e=>{
        const box=e.getBoundingClientRect()
        return box.width && (e.scrollWidth>e.clientWidth+1 || box.right>innerWidth+1 || box.left<0 || (box.height<44 && e.matches('summary,button,input:not([type=checkbox]),select')))
      }).map(e=>`${e.tagName}.${e.className}:${e.getBoundingClientRect().height}`))
      expect(problems).toEqual([])
    }
  }
  const close=async()=>{await dialog.getByRole('button',{name:'Закрыть'}).click();await expect(dialog).toHaveCount(0)}
  await page.locator('.dock').getByText('Календарь').click()
  await page.getByRole('button',{name:'Крупные расходы на год'}).click()
  await expect(dialog.locator('.year-grid button')).toHaveCount(12)
  await expect(dialog.locator('.horizon-total')).toContainText(/9\s611 ₽/)
  await dialog.getByRole('button',{name:/март 2027/}).first().click()
  await expect(dialog.locator('.year-detail')).toContainText(/По 2\s500 ₽/)
  await check(dialog)
  await dialog.getByRole('button',{name:'2027 год'}).click()
  await expect(dialog.locator('.year-grid button').last()).toHaveAccessibleName(/декабрь 2027/)
  await dialog.locator('.year-grid button').first().click()
  await expect(dialog).toContainText('Вся сумма в резерве')
  await dialog.getByRole('button',{name:/Добавить цель/}).click()
  await expect(dialog.getByLabel('Месяц',{exact:true})).toHaveValue('2027-01')
  await close()
  await page.locator('.dock').getByText('Фонды').click()
  await page.getByRole('button',{name:'Конструктор сценариев'}).click()
  const scenario=dialog.locator('.scenario-answer')
  await expect(scenario).toContainText(/158\s945 ₽/)
  const selector=dialog.getByLabel('Что изменить ежемесячно')
  await selector.selectOption('income:2')
  await dialog.getByLabel('Аренда, ₽/мес').fill('50000')
  await selector.selectOption('limit:3')
  await dialog.getByLabel('Продукты, ₽/мес').fill('43100,01')
  await dialog.getByLabel('Доп. доход').check()
  const extra=dialog.getByLabel(/Разовая покупка/)
  await extra.fill('10000,002')
  await expect(dialog.getByRole('alert')).toBeVisible()
  await extra.fill('10000,02')
  await dialog.getByLabel('Когда купить').selectOption('2')
  await expect(scenario).toContainText(/\+106\s999,95 ₽/)
  await dialog.getByText('Прогноз по месяцам').click()
  await expect(dialog.locator('.scenario-month').nth(1)).toContainText(/Покупка: 10\s000,02 ₽/)
  await check(dialog)
  await page.setViewportSize({width,height:354})
  await extra.focus()
  await extra.scrollIntoViewIfNeeded()
  await expect(extra).toBeInViewport()
  await check(dialog)
  await page.setViewportSize({width,height:720})
  await dialog.getByRole('button',{name:'Сбросить сценарий'}).click()
  await expect(scenario).toContainText(/158\s945 ₽/)
  await close()
  await page.locator('.dock').getByText('Отчёты').click()
  const health=page.locator('.month-health')
  await health.locator('summary').click()
  await expect(health).toContainText('Итоги предварительные')
  await expect(health).toContainText('Операций на разбор: 2')
  await expect(health).toContainText('Выше плана · 0,98 ₽')
  await check(health)
  await page.getByRole('button',{name:'Скрыть суммы'}).click()
  await expect(page.locator('.month-health,.scenario-answer,.year-detail')).toHaveCount(0)
  expect(writes).toEqual([])
})

test('annual calendar creates a normal goal only after save and keeps it editable',async({page})=>{
  const data=planningExample()
  let writes=0
  await page.route('**/api/goals',route=>{
    const req=route.request()
    const body=req.postDataJSON()
    expect(req.headers()['x-budget-version']).toBe(data.budget_version)
    expect(req.headers()['idempotency-key']).toBeTruthy()
    expect(body).toMatchObject({name:'Страхование',target_month:'2027-08',target_amount_minor:850027,preferred_day:9})
    expect(body.from_fund).toBeUndefined()
    writes++
    data.goals.push({...body,id:92,status:'active',funded_minor:0,spent_minor:0,refunded_minor:0,gross_spent_minor:0})
    return route.fulfill({status:201,json:{id:92}})
  })
  await openPlan(page,data)
  await page.locator('.dock').getByText('Календарь').click()
  const dialog=page.getByRole('dialog')
  const august=async()=>{
    await page.locator('.year-open').click()
    await dialog.getByRole('button',{name:/август 2027/}).click()
  }
  await august()
  await dialog.getByRole('button',{name:/Добавить цель/}).click()
  await dialog.getByLabel('Название').fill('Страхование')
  await dialog.getByLabel('Сумма, ₽').fill('8500,27')
  await dialog.getByLabel('Желательно к числу').fill('9')
  expect(writes).toEqual(0)
  await dialog.getByRole('button',{name:'Сохранить',exact:true}).click()
  await expect(dialog).toHaveCount(0)
  await august()
  await dialog.getByRole('button',{name:/Страхование/}).click()
  await expect(dialog.getByLabel('Название')).toHaveValue('Страхование')
  expect(writes).toEqual(1)
})

test('a shorter forecast never moves the purchase; closed months do not show historical deficits as current debts', async({page})=>{
  const data=planningExample()
  await page.setViewportSize({width:320,height:690})
  data.planning_income![0].name='Аренда загородного дома и парковочного места с очень длинным названием'
  await page.route('**/api/snapshot?year_month=2026-11',route=>route.fulfill({json:{...data,year_month:'2026-11',month_result:{...data.month_result,start:'2026-11-01',through:'2026-11-30',pending_count:0,closed:true,closing_minor:700010}}}))
  await openPlan(page,data)
  await page.locator('.dock').getByText('Фонды').click()
  await page.locator('.scenario-open').click()
  const dialog=page.getByRole('dialog')
  await dialog.getByLabel('Что изменить ежемесячно').selectOption('income:2')
  await dialog.getByRole('textbox',{name:/Аренда загородного/}).fill('1000000000')
  await dialog.getByRole('button',{name:'12 мес.'}).click()
  expect(await dialog.locator('.scenario-view').evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true)
  await dialog.getByRole('button',{name:/Убрать: Аренда/}).click()
  await dialog.getByLabel(/Разовая покупка/).fill('100000')
  await expect(dialog.locator('.scenario-comparison')).toContainText('даже с учётом копилки')
  await dialog.getByLabel('Когда купить').selectOption('5')
  await dialog.getByRole('button',{name:'3 мес.'}).click()
  await expect(dialog).toContainText('за пределами прогноза')
  await expect(dialog.locator('.scenario-answer')).toContainText('Без изменений')
  await dialog.getByRole('button',{name:'6 мес.'}).click()
  await expect(dialog.getByLabel('Когда купить')).toHaveValue('5')
  await dialog.getByRole('button',{name:'Закрыть'}).click()
  await page.locator('.dock').getByText('Отчёты').click()
  await page.getByRole('button',{name:'Предыдущий месяц'}).click()
  const health=page.locator('.month-health')
  await health.locator('summary').click()
  await expect(health).toContainText('Месяц закрыт')
  await expect(health).toContainText('Это не текущий долг')
  await expect(health).toContainText(/Дополнительно при закрытии7\s000,1 ₽/)
  await expect(health).not.toContainText('Операций на разбор')
})
