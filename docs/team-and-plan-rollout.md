# Project access and manual subscription changes

## Release sequence

1. Back up PostgreSQL and verify recovery on a separate instance. Use PostgreSQL 17 and the existing migration principal with permission to create and transfer the restricted reader role. Preflight any existing `automio_workspace_reader` role. It must have no login, inherited memberships, or privileged attributes.
2. Check for legacy subscriptions before enabling billing. The migration adds missing catalog values without converting old contracts. If the query returns rows, reconcile their terms with the account owner before rollout. Never infer a replacement entitlement from the legacy name.

   ```sql
   SELECT tier::text, status::text, count(*)
     FROM public.subscriptions
    WHERE tier::text IN ('BASIC','PRO') OR status::text='INACTIVE'
    GROUP BY 1,2;
   ```

3. From the backend, apply `python -m alembic upgrade head` through the migration connection. Verify revision `2026_12_28_team_plans` and the team and administrator views. Use the ordinary `automio_app` role for API traffic. Keep testing flags off.
4. Release the API before either UI. Run `npm ci` and `npm run build` separately in `frontend` and `admin-panel`. The customer API base is the API origin. The admin base includes `/api/v1`. Configure SPA routes for `/team`, `/subscription`, and the admin `/billing`.
5. Smoke-test with an owner, member, unrelated user, and a separate platform administrator. Verify that access is absent before acceptance and after removal, that a pending request survives refresh, and that no entitlement changes before approval. Review the audit log after a test approval. Use isolated test accounts for this check.

## Operating rules

- An owner can grant immediate access or invite an existing active Automio account. New accounts still use the platform administrator's onboarding process. The invitation appears in the recipient's Team page for seven days. No email is sent by team invitations.
- Each distinct collaborator counts once across an owner's projects. The owner and pending invitations consume no seats. Admission checks the limit again on acceptance. Existing access is preserved if the limit decreases.
- One request can be pending per account. The server supplies the price. Withdrawing or declining never changes the active plan.
- Verify payment or free-tier authorization separately before approval. Enter a non-sensitive reconciliation reference only. There is no payment capture, revenue booking, or automatic renewal here. Approval applies the catalog limits for a calendar month or year, effective immediately. Free access has no expiry.
- An active paid term must end or be reconciled separately before replacement. Resolve outstanding trial reservations first. Provider-managed subscriptions and internal test accounts stay on their existing billing path. Never approve from the requesting account.
- Roll back the UIs and API together if required. The migration is forward-only. Preserve invitation and request tables for reconciliation. Code rollback does not reverse access or plan changes. Reconcile any applied changes against the audit log.

## Verification

Use an isolated, explicitly approved test database with the same roles and migrations as backend CI. Run `python -m pytest tests/test_projects_security.py tests/test_team_and_plan_changes.py`. The new HTTP tests use signed tokens and switch to `automio_app` inside test transactions. Run `node --test tests/*.test.js` from the customer frontend. Verify both builds independently.
