import { describe, expect, it } from 'vitest'
import { approvalSessionLink } from '../lib/approvalLink'

describe('approvalSessionLink', () => {
  it.each([
    ['new', 'https://dmf-ab12.local/#SESSIONID123.new'],
    ['approve', 'https://dmf-ab12.local/#SESSIONID123.approve'],
    ['remove', 'https://dmf-ab12.local/#SESSIONID123.remove'],
  ] as const)('builds the whole link for the name %s', (name, expected) => {
    expect(approvalSessionLink('dmf-ab12.local', 'SESSIONID123', name)).toBe(expected)
  })

  it('puts one dot between the session ID and the name', () => {
    const link = approvalSessionLink('dmf-ab12.local', 'SESSIONID123', 'new')
    expect(link.split('#')[1].split('.')).toEqual(['SESSIONID123', 'new'])
  })
})
