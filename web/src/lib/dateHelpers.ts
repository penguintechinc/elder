/**
 * Safe date formatting helpers that return `null` (or a fallback string)
 * instead of `"Invalid Date"` when given null, undefined, empty, or
 * unparseable date strings.
 */

export function parseValidDate(value?: string | null): Date | null {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

export function formatValidDate(
  value?: string | null,
  options?: Intl.DateTimeFormatOptions,
  locale?: string,
): string | null {
  const date = parseValidDate(value)
  if (!date) return null
  return options ? date.toLocaleDateString(locale, options) : date.toLocaleDateString(locale)
}

export function formatValidDateTime(
  value?: string | null,
  options?: Intl.DateTimeFormatOptions,
  locale?: string,
): string | null {
  const date = parseValidDate(value)
  if (!date) return null
  return options ? date.toLocaleString(locale, options) : date.toLocaleString(locale)
}

export function formatSafeDate(
  value?: string | null,
  fallback = '—',
  options?: Intl.DateTimeFormatOptions,
  locale?: string,
): string {
  return formatValidDate(value, options, locale) ?? fallback
}

export function formatSafeDateTime(
  value?: string | null,
  fallback = '—',
  options?: Intl.DateTimeFormatOptions,
  locale?: string,
): string {
  return formatValidDateTime(value, options, locale) ?? fallback
}
