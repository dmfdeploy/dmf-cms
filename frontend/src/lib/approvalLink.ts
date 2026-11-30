/** The approval page's link for one session. It carries the session ID and nothing else. */
export function approvalSessionLink(pageName: string, session: string): string {
  return `https://${pageName}/#${session}`
}
