import { displayName } from './format'

export function Description({ description, items }: {
  description?: string | null
  items?: string[]
}) {
  const lines = (items ?? []).map(displayName).filter(Boolean)
  const summary = displayName(description)
  if (!lines.length && !summary) return null
  return (
    <section className="sheet-description">
      <h3>Что это</h3>
      {lines.length > 1
        ? <ul>{lines.map((line) => <li key={line}>{line}</li>)}</ul>
        : <p>{[...new Set([summary, ...lines].filter(Boolean))].join(' ')}</p>}
    </section>
  )
}
