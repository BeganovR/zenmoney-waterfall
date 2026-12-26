import { describe, expect, it } from 'vitest'
import { money, progress, shortDate, toMinor } from './format'

describe('money and calendar formatting', () => {
  it('parses exact integer minor units', () => {
    expect(toMinor('1 234,09')).toBe(123409)
    expect(toMinor('3.1')).toBe(310)
    expect(toMinor('0', true)).toBe(0)
    expect(() => toMinor('1.005')).toThrow()
    expect(() => toMinor('0')).toThrow()
    expect(() => toMinor('-5')).toThrow()
    expect(() => toMinor('90071992547410')).toThrow()
  })

  it('renders signs and stable calendar dates', () => {
    expect(money(-123456)).toBe('−1 234,56 ₽')
    expect(money(3000000, true)).toBe('+30 000 ₽')
    expect(money(10_410)).toBe('104,1 ₽')
    expect(money(Number.MAX_SAFE_INTEGER)).toBe('90 071 992 547 409,91 ₽')
    expect(shortDate('2026-12-31')).toMatch(/31 дек/)
    expect(shortDate('2027-01-01')).toMatch(/1 янв/)
  })

  it('rounds forecast amounts symmetrically to whole rubles', () => {
    expect(money(2_552_363, false, true)).toBe('25 524 ₽'.replace(' ', '\u00a0'))
    expect(money(-2_172_902, false, true)).toBe('−21\u00a0729 ₽')
    expect(money(-49, false, true)).toBe('0 ₽')
    expect(money(-50, false, true)).toBe('−1 ₽')
  })

  it('bounds the displayed progress', () => {
    expect(progress(-1, 100)).toBe(0)
    expect(progress(101, 100)).toBe(100)
    expect(progress(78, 100)).toBe(78)
    expect(progress(78, 0)).toBe(0)
  })
})
