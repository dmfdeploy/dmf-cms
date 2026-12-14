import type { ApprovalEntry } from '../api/types'

// Console texts for alerts that need more than a title, kept apart from the
// components so they can be translated. `detail` is a list of sentences shown
// behind the info symbol: one line adds or changes a sentence. `action` names the
// approval entry a button starts and the button's label.
export const ALERT_TEXTS: Record<
  string,
  { title: string; detail?: string[]; action?: { entry: ApprovalEntry; label: string } }
> = {
  SecretStoreSealed: {
    title: 'The secret store is locked.',
    detail: [
      'After a restart the secret store stays locked.',
      'Running services keep working.',
      'Upgrades, playbook reruns and password changes wait until it is unlocked.',
      'Unlock it with a passkey on a device that is already enrolled.',
    ],
    action: { entry: 'unseal', label: 'Unlock with passkey' },
  },
  SecretStoreUnreachable: { title: 'The secret store does not answer.' },
}
