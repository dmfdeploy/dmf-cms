import { requestFailureText } from '../lib/requestFailureText'

export interface Outcome {
  /** Wording of the button or menu item that started the action. */
  label?: string
  /** A failed request; its kind sentence is the text shown. */
  error?: unknown
  /** Plain text, for results that do not come from a request. */
  text?: string
}

/**
 * One line that says how an action ended. It stays until the person
 * dismisses it or starts another action in the same place, so a menu
 * closing or a rerender does not hide it.
 * The label and the text are separate strings, joined only here.
 */
export default function ActionOutcome({ outcome, onDismiss }: { outcome: Outcome; onDismiss: () => void }) {
  const text = outcome.text ?? requestFailureText(outcome.error)
  return (
    <div role="status" className="mt-2 flex items-center gap-3 text-sm text-text">
      <span>{outcome.label ? `${outcome.label}: ${text}` : text}</span>
      <button
        type="button"
        aria-label="Dismiss message"
        onClick={onDismiss}
        className="text-xs underline hover:no-underline cursor-pointer"
      >
        Dismiss
      </button>
    </div>
  )
}
