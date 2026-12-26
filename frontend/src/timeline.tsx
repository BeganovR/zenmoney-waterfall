import { useState, type ReactNode } from 'react'
import { request, type TimelineData, type TimelineEvent } from './api'
import { Field, Problem, Sheet, useAction, useSheetSelection, type SheetControls } from './controls'
import { Description } from './description'
import { displayName, money, shortDate, toMinor } from './format'

export function eventStatus(event: TimelineEvent) {
  if (event.status === 'covered_after_income' && event.covered_on) {
    return `Покроется с ${shortDate(event.covered_on)}`
  }
  return ({
    covered: 'Обеспечено',
    reserved: 'Отложено в копилку',
    covered_after_income: 'Покроется с дохода',
    shortfall: 'Дефицит',
    expected: event.reliable ? 'Ожидается' : 'Возможный доход',
    paid: event.kind === 'income' ? 'Получено' : 'Оплачено',
  })[event.status]
}

type Selection = { event: TimelineEvent } | { expenseAt: string } | { help: true }

const dayInMilliseconds = 86_400_000

function daysBetween(from: string, through: string) {
  return (Date.parse(through) - Date.parse(from)) / dayInMilliseconds + 1
}

function showsBalance(event: TimelineEvent) {
  return event.paid || event.kind !== 'income' || event.reliable
}

export function Timeline({ data, refresh, openAccounts, annual }: {
  annual?: ReactNode
  data: TimelineData; refresh: () => Promise<void>; openAccounts: () => void
}) {
  const { selection, open, sheet } = useSheetSelection<Selection>(data.budget_version)
  const gap = data.first_gap
  const shortfall = gap && money(gap.amount_minor, false, true)
  const gatewayTitle = displayName(data.gateway_account_title) || ['Счёт расходов', displayName(data.gateway_account_institution)].filter(Boolean).join(' · ')
  const reserved = data.gateway_reserved_minor ?? 0
  const reserveNames = data.gateway_reserved_items?.map((item) => displayName(item.name)).join(', ')
  const minimumName = displayName(data.minimum_balance_event_name)
  const minimumAt = [
    data.minimum_balance_date && shortDate(data.minimum_balance_date),
    minimumName && `после операции «${minimumName}»`,
  ].filter(Boolean).join(', ')
  const reimbursement = data.net_reimbursement_minor ?? 0
  const urgentBills = data.windows.flatMap(({ events }) => events).filter((event) =>
    event.kind === 'bill' && !event.paid && event.status !== 'reserved' &&
    daysBetween(data.as_of, event.due_on ?? event.date) <= 4)
  const hasActions = data.pending_review_count > 0 || reimbursement !== 0 || urgentBills.length > 0
  return (
    <>
      {hasActions && <section className="surface timeline-actions" aria-labelledby="timeline-actions-title">
        <h2 id="timeline-actions-title">Ближайшие действия</h2>
        <ul>
          {data.pending_review_count > 0 && <li className="timeline-action timeline-review">
            <span>Разобрать в Telegram</span>
            <strong>{data.pending_review_count}</strong>
          </li>}
          {reimbursement !== 0 && <li>
            <button className="timeline-action" type="button" onClick={openAccounts}>
              <span>{reimbursement < 0 ? 'Вернуть на счёт расходов' : 'Вернуть на карту'}</span>
              <strong className="timeline-amount">{money(Math.abs(reimbursement))}</strong>
            </button>
          </li>}
          {urgentBills.map((event) => <li key={event.id}>
            <button className="timeline-action" type="button" onClick={() => open({ event })}>
              <time dateTime={event.due_on ?? event.date}>{shortDate(event.due_on ?? event.date)}</time>
              <span>{displayName(event.name)}</span>
              <strong className="timeline-amount">{money(Math.abs(event.amount_minor))}</strong>
            </button>
          </li>)}
        </ul>
      </section>}
      <header className="summary surface">
        <div className="cashflow-hero">
          <h2>{gatewayTitle}</h2>
          <strong>{money(data.gateway_balance_minor)}</strong>
        </div>
        <dl className="cashflow-available">
          <div><dt><span>На оплату ближайших счетов</span>
            <small>Деньги на регулярные счета и переводы на карту</small>
          </dt><dd><strong>{money(data.available_gateway_minor, false, true)}</strong></dd></div>
          <div><dt><span>Отложено (не трогаем)</span>
            {reserveNames && <small>{reserveNames}</small>}
          </dt><dd><strong>{money(reserved, false, true)}</strong></dd></div>
        </dl>
        {gap ? <div className="cashflow-state negative" role="status">
          <strong>{gap.date === data.as_of ? `Сегодня не хватает ${shortfall}` : `Не хватит ${shortfall} к ${shortDate(gap.date)}`}</strong>
          <p>Проверьте сроки платежей и запланированные поступления.</p>
        </div> : <div className="cashflow-state positive" role="status">
          <strong>Денег хватит на все счета на 45 дней</strong>
          <p>Минимум на счёте: <span className="timeline-amount">{money(data.minimum_balance_minor, false, true)}</span>{minimumAt && ` (${minimumAt})`}</p>
        </div>}
        <button className="quiet forecast-help" type="button" onClick={() => open({ help: true })}>
          <span aria-hidden="true">?</span> Как считается?
        </button>
      </header>
      {annual}
      <div className="section-head timeline-head">
        <h2>Ближайшие 45 дней</h2>
        <button className="quiet" type="button" onClick={() => open({ expenseAt: data.as_of })}>Разовый расход</button>
      </div>
      {data.windows.map((window) => {
        const daysInWindow = daysBetween(window.start_date, window.end_date)
        const today = daysInWindow === 1 && window.start_date === data.as_of
        const events = window.events.filter((event) => !event.paid || (event.due_on ?? event.date) >= data.as_of)
        const repeatedBalance = events.length === 1 && window.daily_reserve_minor === 0 &&
          showsBalance(events[0]) && events[0].balance_minor === window.ending_balance_minor
        return (
          <section className="surface timeline-window" key={window.start_date}>
            <h3>{today && 'Сегодня, '}<time dateTime={window.start_date}>{shortDate(window.start_date)}</time>
              {daysInWindow > 1 && <>{' — '}<time dateTime={window.end_date}>{shortDate(window.end_date)}</time></>}</h3>
            {events.length === 0 ? <p className="empty">Счетов и поступлений нет</p> : (
              <ol className="timeline-list">
                {events.map((event) => (
                  <li key={event.id} data-kind={event.kind} data-paid={event.paid} data-today={(event.due_on ?? event.date)===data.as_of} data-alert={event.status==='shortfall'||event.overdue}>
                    <button className="event-row" type="button" onClick={() => open({ event })}>
                      <time dateTime={event.due_on ?? event.date}>{shortDate(event.due_on ?? event.date)}</time>
                      <span className="event-detail">
                        <strong>{displayName(event.name) || 'Операция'}</strong>
                        <span className={`event-status ${event.status}`}>
                          {event.overdue ? 'Просрочено · ' : ''}{eventStatus(event)}
                        </span>
                      </span>
                      <span className="event-money">
                        <strong>{money(event.amount_minor, true)}</strong>
                        {!showsBalance(event) ? <span>не в прогнозе</span> :
                          <span title={event.paid ? undefined : 'Прогнозный остаток Шлюза'}>{event.paid ? 'остаток' : 'станет'} <span className="timeline-amount">{money(event.balance_minor, false, true)}</span></span>}
                      </span>
                    </button>
                  </li>
                ))}
              </ol>
            )}
            {!repeatedBalance && <footer className="window-summary">
              {window.daily_reserve_minor > 0 && <span title="Эта сумма уже вычтена из прогнозного остатка">На карту (на {daysInWindow} дн.): <span className="timeline-amount">{money(window.daily_reserve_minor, false, true)}</span></span>}
              <span>Остаток Шлюза к {shortDate(window.end_date)}: <span className="timeline-amount">{money(window.ending_balance_minor, false, true)}</span></span>
            </footer>}
          </section>
        )
      })}
      {selection && 'help' in selection && <ForecastHelp sheet={sheet} />}
      {selection && !('help' in selection) && <TimelineSheet key={'event' in selection ? selection.event.id : 'new'} selection={selection} sheet={sheet} done={async () => {
        await refresh()
        sheet.close()
      }} />}
    </>
  )
}

function ForecastHelp({ sheet }: { sheet: SheetControls }) {
  return (
    <Sheet title="Как считается прогноз" {...sheet}>
      <dl className="forecast-explanation">
        <div><dt>Деньги на Шлюзе</dt><dd>Со Шлюза оплачиваются счета и пополняется Повседневная карта.</dd></div>
        <div><dt>Что отложено</dt><dd>Деньги на цели и копилки хранятся на Шлюзе отдельно от денег на ближайшие счета.</dd></div>
        <div><dt>Минимум на счёте</dt><dd>За 45 дней учитываем гарантированные доходы, платежи и пополнения карты. Минимум показывает самый низкий остаток за этот срок.</dd></div>
      </dl>
    </Sheet>
  )
}

function expenseFields(form: FormData) {
  return { name: form.get('name'), date: form.get('date'), amount_minor: toMinor(String(form.get('amount'))) }
}

function ExpenseFields({ date, event }: { date: string; event?: TimelineEvent }) {
  return <>
    <Field label="Название"><input name="name" maxLength={150} defaultValue={event?.name} required /></Field>
    <div className="paired-fields">
      <Field label="Дата"><input name="date" type="date" defaultValue={date} required /></Field>
      <Field label="Сумма, ₽"><input name="amount" inputMode="decimal" required
        defaultValue={event && money(Math.abs(event.amount_minor)).replace(' ₽', '')} /></Field>
    </div>
  </>
}

function TimelineSheet({ selection, sheet, done }: {
  selection: Exclude<Selection, { help: true }>; sheet: SheetControls; done: () => Promise<void>
}) {
  const actions = useAction()
  const [idempotencyKey] = useState(() => crypto.randomUUID())
  const [deleting, setDeleting] = useState<string>()
  const [newDate, setNewDate] = useState('event' in selection ? (selection.event.due_on ?? selection.event.date) : '')
  if ('expenseAt' in selection) {
    return (
      <Sheet title="Разовый расход" {...sheet}>
        <p className="expense-note">Водопад зарезервирует сумму на Шлюзе к выбранной дате (в пределах 45 дней).</p>
        <form data-pending={actions.busy} onSubmit={(e) => actions.submit(e, async (form) => {
          await request('/timeline/expenses', 'POST', expenseFields(form), { idempotencyKey })
          await done()
        })}>
          <ExpenseFields date={selection.expenseAt} />
          <Problem error={actions.error} />
          <button className="primary" disabled={actions.busy}>Добавить</button>
        </form>
      </Sheet>
    )
  }
  const { event } = selection
  const eventId = encodeURIComponent(event.id)
  const eventPath = `/timeline/events/${eventId}`
  const expensePath = `/timeline/expenses/${eventId}`
  const scheduledExpense = event.id.startsWith('expense:')
  const markPaid = () => void actions.run(async () => {
    await request(`${eventPath}/mark-paid`, 'POST', undefined, { budgetVersion: sheet.budgetVersion })
    await done()
  })
  return (
    <Sheet title={displayName(event.name) || 'Операция'} {...sheet}>
      <dl className="sheet-event-summary">
        <div><dt>Дата</dt><dd><time dateTime={event.due_on ?? event.date}>{shortDate(event.due_on ?? event.date)}</time></dd></div>
        <div><dt>Сумма</dt><dd className="timeline-amount">{money(event.amount_minor, true)}</dd></div>
        <div><dt>Статус</dt><dd><span className={`event-status ${event.status}`}>{eventStatus(event)}</span>{event.overdue && <small>Просрочено</small>}</dd></div>
      </dl>
      <Description description={event.description} items={event.description_items} />
      {scheduledExpense && !event.paid && (
        <form data-pending={actions.busy} onSubmit={(e) => actions.submit(e, async (form) => {
          await request(expensePath, 'PATCH', expenseFields(form), { budgetVersion: sheet.budgetVersion, idempotencyKey: `${idempotencyKey}:edit` })
          await done()
        })}>
          <ExpenseFields date={event.date} event={event} />
          <p>При отмене резерв освободится без списания. Запись у поставщика услуги отменяется отдельно.</p>
          <div className="form-actions">
            <button className="primary" disabled={actions.busy}>Сохранить</button>
            <button className="quiet standalone" type="button" disabled={actions.busy} onClick={markPaid}>Отметить оплату</button>
          </div>
          <div className="form-actions">
            <button className="quiet danger standalone" type="button" disabled={actions.busy} onClick={() => {
              if (deleting !== event.id) setDeleting(event.id)
              else void actions.run(async () => {
                await request(expensePath, 'DELETE', undefined, { budgetVersion: sheet.budgetVersion, idempotencyKey: `${idempotencyKey}:delete` })
                await done()
              })
            }}>{deleting === event.id ? 'Подтвердить отмену' : 'Отменить расход'}</button>
            {deleting === event.id && <button className="quiet standalone" type="button"
              disabled={actions.busy} onClick={() => setDeleting(undefined)}>Отмена</button>}
          </div>
        </form>
      )}
      {!scheduledExpense && event.editable && !event.paid && (
        <form data-pending={actions.busy} onSubmit={(e) => actions.submit(e, async (form) => {
          await request(`${eventPath}/reschedule`, 'POST', { date: form.get('date') }, { budgetVersion: sheet.budgetVersion })
          await done()
        })}>
          <Field label="Перенос даты"><input name="date" type="date" value={newDate}
            onChange={(input) => setNewDate(input.target.value)} required /></Field>
          <div className="form-actions">
            <button className="primary" disabled={actions.busy || !newDate || newDate === (event.due_on ?? event.date)}>Перенести</button>
            <button className="quiet standalone" type="button" disabled={actions.busy}
              onClick={markPaid}>{event.kind === 'income' ? 'Отметить получение' : 'Отметить оплату'}</button>
          </div>
        </form>
      )}
      <Problem error={actions.error} />
    </Sheet>
  )
}
