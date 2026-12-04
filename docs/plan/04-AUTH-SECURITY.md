# 04 · Authentication and security

Other teams will attack this app in the Week 12 audit, and every confirmed security bug costs
marks. This file is the spec, and it doubles as the checklist every reviewer uses.

## Authentication

| Item | Design |
|---|---|
| Accounts | email + password + role (`candidate` or `employer`), chosen at sign-up |
| Password hashing | `werkzeug.security.generate_password_hash(password)` (salted, scrypt by default). Verify with `check_password_hash`. Never store or log the password. |
| Password rules | from the brief; default minimum 8 characters, maximum 128 |
| Email | trimmed; local part case-folded, domain normalized to ASCII IDNA; unique by canonical key |
| Sign-up errors | field messages, HTTP 400, form refilled except password |
| Duplicate email | same generic message as other errors where the brief allows, to limit account probing |
| Session | Flask signed cookie with user ID, role, CSRF token, and a random login token. SQLite holds the login token's digest and expiry. |
| Sign in | Clear the previous cookie session, issue a new login token, and rotate the CSRF token. |
| Sign out | POST with CSRF. Revoke the current login token and clear the cookie session. |
| Cookie flags | `SESSION_COOKIE_HTTPONLY=True`, `SESSION_COOKIE_SAMESITE="Lax"`, `SESSION_COOKIE_SECURE` on when served over HTTPS |
| Session lifetime | `PERMANENT_SESSION_LIFETIME` defaults to 8 hours from sign-in. |
| Brute force | per email and per IP: 5 failed logins in 10 minutes blocks the next try for 10 minutes (in-memory dict, fine for one process). Message does not say whether the email exists. |
| Current user | `security.load_user` runs before every request. A live login-token digest tied to an existing user provides `g.user`. Expired, revoked, and legacy sessions are cleared. |

## Authorization

- `@login_required`: no user, redirect to sign-in (GET) or 401 (POST).
- `@role_required("employer")` or `("candidate")`: wrong role gives 403.
- **Object ownership is checked in the service, every time**, with the actor id passed in.
  Never trust an id from the form or URL on its own.
- A missing object gives **404** (`NotFound`). An object that exists but belongs to another user
  gives **403** (`Forbidden`) (FP-AUTH-3: "authenticated user with the wrong role or owner: 403
  Forbidden"; "missing object that the caller would otherwise be allowed to access: 404 Not Found").
- One exception: `get_resume_for_viewer` checks ownership before existence, so any id that is not the
  caller's own gives 403, including a missing one (D10).
- Ownership helpers (in services): `get_owned_job(conn, employer_id, job_id)`,
  `delete_slot(...)`, `get_own_application(...)`, `get_resume_for_viewer(conn, viewer_id, candidate_id)`.

## Request security

| Threat | Control |
|---|---|
| CSRF | Every POST form includes the token from `csrf_field()`. An unauthenticated write to a protected route returns 401. Public forms and authenticated writes return 403 for missing or invalid tokens. Valid-format tokens are compared with `hmac.compare_digest`. |
| SQL injection | Only `?` placeholders. No f-strings or `%` or `+` in SQL. Column and sort names, if dynamic, come from a fixed allowlist dict. |
| XSS | Jinja autoescape stays on. Never use `|safe` or `Markup()` on user data. No inline event handlers. |
| Open redirect | `next` must begin with a single slash and contain neither backslashes nor ASCII control characters. |
| Clickjacking | `X-Frame-Options: DENY` and CSP `frame-ancestors 'none'` |
| Content sniffing | `X-Content-Type-Options: nosniff` on every response |
| CSP | `default-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'` |
| Referrer | `Referrer-Policy: same-origin` |
| Debug leaks | `debug` off in Docker. Error handlers render plain pages for 400, 403, 404, 413, 500 without tracebacks. |
| Secrets | `SECRET_KEY` from env only. Never committed. `.env` stays gitignored. |
| Mass assignment | Services take named fields only. Never `**request.form`. `role` is never editable after sign-up. |
| Integer ids | Route converters such as `<int:job_id>` return 404 for values outside SQLite's integer range. |

## Resumes

- Each candidate can save one plain-text résumé and one optional CV PDF. PDFs are stored under
  `UPLOAD_DIR` with server-generated filenames.
- Both direct routes require the candidate role and ownership. Jinja escapes the résumé text.
- Employers can read an applicant's PDF through the separate route that checks ownership of the job
  tied to the application.

## Data privacy

- Only the owning candidate can read the plain-text résumé or use the direct PDF route.
- Employers see applicants only for their own jobs.
- The audit log never stores passwords, tokens or file contents.
- Demo data uses fake people and companies only.

## Security review checklist (reviewers tick every line)

1. Every new route has `@login_required` and the right `@role_required`, or a written reason why not.
2. Every POST form includes `csrf_field()`. No route skips the CSRF check.
3. Every service that loads an object by id also checks the actor owns it or may see it.
4. A missing object gives 404; another user's object gives 403 (except resume view, 403 for both).
   Try an id that belongs to another user.
5. All SQL uses `?` placeholders. Search the diff for `f"`, `.format(`, `%` and `+` near `execute`.
6. No `|safe`, `Markup(` or `autoescape false` on anything a user typed.
7. CV uploads validate format and size. Disk paths come from generated names inside `UPLOAD_DIR`.
8. Redirects use `url_for`, or a `next` value that passes the safe-redirect check.
9. No secret, password, token or traceback appears in logs, flash messages, audit detail or HTML.
10. Error responses use the error templates, with the right status code.
11. Sign-in clears the session first. Sign-out is POST with CSRF.
12. Role cannot be changed through any form field.
