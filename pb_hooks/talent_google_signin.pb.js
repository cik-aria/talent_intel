/** Google sign-in is for people who already have an account. PocketBase 0.22.14.
 *  A first-time Google account never creates a user: it must exist in `users` (matched by email) before it can sign in.
 *  Accounts are added through the Users page (or a superuser), never by signing in. */
onRecordBeforeAuthWithOAuth2Request(e => {
  if (e.isNewRecord || !e.record) {
    throw new ForbiddenError('This Google account has not been added. Ask the administrator for access.');
  }
}, 'users');
