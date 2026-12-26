import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'

const SHEET_EXIT_MS = 180

export interface SheetControls {
  budgetVersion?: string
  closing: boolean
  close: () => void
}

export function useSheetSelection<T>(version?: string) {
  const [budgetVersion, setBudgetVersion] = useState<string>()
  const [selection, setSelection] = useState<T>()
  const [closing, setClosing] = useState(false)
  const current = useRef<T | undefined>(undefined)
  const exitTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(exitTimer.current), [])

  function open(next: T) {
    clearTimeout(exitTimer.current)
    exitTimer.current = undefined
    if (!current.current) setBudgetVersion(version)
    current.current = next
    setClosing(false)
    setSelection(next)
  }

  function close() {
    if (!selection || current.current !== selection || exitTimer.current !== undefined) return
    function finish() {
      exitTimer.current = undefined
      current.current = undefined
      setSelection(undefined)
      setClosing(false)
    }
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) finish()
    else {
      setClosing(true)
      exitTimer.current = setTimeout(finish, SHEET_EXIT_MS)
    }
  }

  return { selection, open, sheet: { closing, close, budgetVersion } }
}

export function haptic(kind:'success'|'error'|'select') {
  try {
    const feedback=window.Telegram?.WebApp?.HapticFeedback
    if (!feedback || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    if (kind==='select') feedback.selectionChanged()
    else feedback.notificationOccurred(kind)
  } catch { /* Older WebViews may not support feedback. */ }
}

export function Sheet({ title, close, closing, children, dirty, fitViewport = false }: SheetControls & {
  title: string; children: ReactNode; dirty?: boolean; fitViewport?: boolean
}) {
  const [edited,setEdited]=useState(false)
  const [discard,setDiscard]=useState(false)
  function dismiss() {
    if (discard) setDiscard(false)
    else if (dialog.current?.querySelector("[data-pending=true]")) close()
    else if (dirty ?? edited) setDiscard(true)
    else close()
  }
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => {
      element?.close()
      window.dispatchEvent(new Event('budget-sheet-closed'))
    }
  }, [])
  useEffect(() => {
    const element = dialog.current
    const viewport = window.visualViewport
    if (!fitViewport || !element || !viewport) return
    function position() {
      if (!viewport || !element) return
      element.style.setProperty('--visible-height', `${viewport.height}px`)
      element.style.setProperty('--visible-bottom', `${Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop)}px`)
    }
    position()
    viewport.addEventListener('resize', position)
    viewport.addEventListener('scroll', position)
    window.addEventListener('resize', position)
    return () => {
      viewport.removeEventListener('resize', position)
      viewport.removeEventListener('scroll', position)
      window.removeEventListener('resize', position)
    }
  }, [fitViewport])

  return (
    <dialog
      ref={dialog}
      className={fitViewport ? 'sheet viewport-sheet' : 'sheet'}
      data-closing={closing || undefined}
      aria-labelledby="sheet-title"
      onCancel={(event) => { event.preventDefault(); dismiss() }}
      onClick={(event) => { if (event.target === event.currentTarget) dismiss() }}
    >
      {discard && <div role="alert" className="discard"><strong>Закрыть без сохранения?</strong>
        <button type="button" className="primary" onClick={()=>setDiscard(false)}>Продолжить редактирование</button>
        <button type="button" className="quiet danger" onClick={close}>Не сохранять</button>
      </div>}
      <article className="sheet-body" hidden={discard} inert={closing || discard} onChangeCapture={()=>setEdited(true)}>
        <header className="section-head">
          <h2 id="sheet-title">{title}</h2>
          <button className="quiet" type="button" onClick={dismiss}>Закрыть</button>
        </header>
        {children}
      </article>
    </dialog>
  )
}

export function ProgressBar({ label, value }: { label: string; value: number }) {
  const percent = Math.round(value)
  return <div className="progress-track" role="progressbar" aria-label={label} aria-valuenow={percent}>
    <div className="progress-fill" style={{ width: `${percent}%` }} />
  </div>
}

export function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)
  async function run(work: () => Promise<void>) {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    try {
      await work()
      haptic('success')
    } catch (issue) {
      haptic('error')
      setError(issue instanceof Error ? issue.message : 'Действие не выполнено.')
    } finally {
      pending.current = false
      setBusy(false)
    }
  }
  function submit(event: FormEvent<HTMLFormElement>, work: (data: FormData) => Promise<void>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    void run(() => work(data))
  }
  return { busy, error, run, submit }
}

export function Problem({ error }: { error?: string }) {
  return error ? <p role="alert" className="error">{error}</p> : null
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="field"><span>{label}</span>{children}</label>
}
