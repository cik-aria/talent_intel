# User management

The app uses PocketBase's normal `users` collection for sign-in. The Users page lets an admin list accounts, add one, change a role, set a new password and remove an account. There are no reset emails and no SMTP setup.

The code is in `pb_hooks/talent_users.pb.js` and `pb_hooks/talent_users_lib.js`. The integration fixture targets PocketBase **0.22.14**. Copy both files into your `pb_hooks` folder and restart PocketBase. The routes require the users role field and locked direct write rules. Configure those first with the local bootstrap or account setup script.

## Who can do what

- Every route needs a signed-in `users` account whose stored role is currently `admin`. Normal users, anonymous requests and PocketBase superuser tokens cannot use them.
- The server checks the role again inside each change, so demoting an admin takes effect at once. The role the browser remembers is only for display.
- Roles you can set are `admin` and `user`.
- An admin cannot demote or remove themselves, and the last admin cannot be removed.
- Service accounts are protected: the username `service`, the reserved addresses in `talent_users_lib.js`, and any address in the `TALENT_SERVICE_USER_EMAILS` setting (comma separated). Their role and password cannot be changed here and they cannot be removed here.
- Removing an account is permanent. The admin has to type the exact email. If other records point at that user, removal is blocked and nothing is deleted.
- There is no disable switch, no bulk action and no editing of other account fields.

## Routes

All responses are `no-store`. A user item has exactly: `id`, `name`, `email`, `username`, `role`, `verified`, `created`, `updated`, `is_self`, `is_service`. No password, hash or token is ever returned.

| Route | Body | Result |
|---|---|---|
| `GET /api/talent/users?page=1&perPage=10` | none (1 to 50 per page) | page of users |
| `POST /api/talent/users` | `name, email, role, password, passwordConfirm` | 201 with the new user |
| `POST /api/talent/users/:id/role` | `role, expected_role, expected_updated` | the updated user |
| `POST /api/talent/users/:id/password` | `password, passwordConfirm, expected_updated` | `password_updated` |
| `POST /api/talent/users/:id/remove` | `expected_role, expected_updated, confirm_email` | `user_removed` |

Only the listed keys are accepted. Passwords must match, be at least 12 characters and fit in 72 UTF-8 bytes (the bcrypt limit). Longer ones are rejected rather than cut.

Changes compare the record's exact `updated` time. If it moved, you get 409 `user_changed`: refresh and try again. A blocked removal returns 409 `user_referenced`. Other codes: 400 bad input, 401 not signed in, 403 not allowed, 404 no such user.

Setting a password signs that user out everywhere, because it rotates their token key. If you reset your own, the app clears your session and returns you to the login page. After a role change, ask the person to sign in again so their menu updates.

## Testing

```
python -m pytest tests/test_user_management.py
```

You need a PocketBase 0.22.14 binary. Set `TALENT_RELATIONAL_PB_BINARY` to its path. The tests use throwaway databases and fake accounts.

## Putting it on a server

Back up first. Copy only the two hook files and leave your other hooks alone. Do not create, demote or remove a real account just to test.
