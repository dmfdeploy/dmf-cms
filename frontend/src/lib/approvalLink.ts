/** The screen names an approval link can carry. */
export type ApprovalScreenName = 'first' | 'new' | 'approve' | 'remove' | 'unseal'

/**
 * The approval page's link for one session. After `#` it carries the session ID and the
 * screen's name, with a dot between them.
 */
export function approvalSessionLink(
  pageName: string,
  session: string,
  name: ApprovalScreenName,
): string {
  return `https://${pageName}/#${session}.${name}`
}
