import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import HealthCore from '../pages/Workspace/HealthCore'
import type { WorkspaceAlert } from '../api/types'

function alert(name: string): WorkspaceAlert {
  return {
    id: name, name, state: 'firing', severity: 'warning', instance: '', context: '',
    summary: 'raw summary', description: '', runbook_url: '', active_at: '',
  }
}

function renderCore(name: string) {
  const body = { configured: true, reachable: true, reason: '', watchdog_firing: true, alerts: [alert(name)] }
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  })))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter><HealthCore /></MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

describe('secret store alerts', () => {
  it('shows the sealed line as a warning, with the detail behind the info symbol', async () => {
    renderCore('SecretStoreSealed')
    expect(await screen.findByText('The secret store is locked.')).toBeTruthy()
    expect(screen.getByText('warning')).toBeTruthy()
    expect(screen.queryByText('raw summary')).toBeNull()
    fireEvent.click(screen.getByText('About this problem'))
    expect(screen.getByText(/After a restart the secret store stays locked\. Running services keep working\. Upgrades, playbook reruns and password changes wait until it is unlocked\./)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /unlock/i })).toBeNull()
  })

  it('shows the unreachable alert in plain words without unlock wording', async () => {
    renderCore('SecretStoreUnreachable')
    expect(await screen.findByText('The secret store does not answer.')).toBeTruthy()
    expect(screen.queryByText(/unlock/i)).toBeNull()
  })
})
