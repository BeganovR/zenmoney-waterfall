const rubles = new Intl.NumberFormat('ru-RU')
const dayMonth = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'short', timeZone: 'UTC',
})
const monthYear = new Intl.DateTimeFormat('ru-RU', {
  month: 'long', year: 'numeric', timeZone: 'UTC',
})
const compactMonthYear = new Intl.DateTimeFormat('ru-RU', {
  month: 'short', year: 'numeric', timeZone: 'UTC',
})

export function money(amount: number, signed = false, wholeRubles = false) {
  const absolute = BigInt(Math.abs(amount))
  const minor = wholeRubles ? ((absolute + 50n) / 100n) * 100n : absolute
  const sign = minor === 0n ? '' : amount < 0 ? '−' : signed ? '+' : ''
  const cents = minor % 100n
  const fraction = cents === 0n ? '' : `,${String(cents).padStart(2, '0').replace(/0$/, '')}`
  return `${sign}${rubles.format(minor / 100n)}${fraction} ₽`
}

export function toMinor(input: string, allowZero = false) {
  const value = input.trim().replace(/\s/g, '')
  const match = /^(\d+)(?:[.,](\d{1,2}))?$/.exec(value)
  if (!match) throw new Error('Укажите сумму в рублях с точностью до копейки.')
  const minor = BigInt(match[1]) * 100n + BigInt((match[2] ?? '').padEnd(2, '0'))
  if (minor > BigInt(Number.MAX_SAFE_INTEGER) || (!allowZero && minor === 0n)) {
    throw new Error('Сумма выходит за допустимый диапазон.')
  }
  return Number(minor)
}

export function displayName(value: string | null | undefined) {
  return (value ?? '')
    .replace(/[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\u200d\ufe0e\ufe0f\u20e3\u{e0020}-\u{e007f}]/gu, '')
    .replace(/\s+/g, ' ')
    .trim()
}

export function shortDate(value: string) {
  return dayMonth.format(new Date(`${value}T00:00:00Z`)).replace('.', '')
}

export function shortMonth(value: string) {
  return compactMonthYear.format(new Date(`${value}-01T00:00:00Z`)).replace(/\sг\.$/, '').replace('.', '')
}

export function longMonth(value: string) {
  return monthYear.format(new Date(`${value}-01T00:00:00Z`)).replace(/\sг\.$/, '')
}

export function progress(value: number, goal: number | null) {
  return goal && goal > 0 ? Math.max(0, Math.min(100, (value / goal) * 100)) : 0
}
