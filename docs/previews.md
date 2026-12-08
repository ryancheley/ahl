# Coolify preview deployments

Each pull request gets its own copy of the site at `https://<pr>.ahl.ryancheley.com`.
Coolify builds the PR branch, keeps it updated on every push, and deletes the
preview when the PR is closed or merged. This replaces the old UAT server
(h-web-t-002, retired).

## How the container behaves in a preview

The database isn't in git. Prod serves the host file `/data/ahl/my_database.db`
through a bind mount of the host's `/data/ahl` at `/data` in the container. By
default Coolify mounts a preview's bind paths with a `-pr-<id>` suffix (host
`/data/ahl-pr-85`, an empty directory), so the preview needs that suffix turned
off (setup step 3).

`serve.sh` detects a preview from `COOLIFY_BRANCH=pull/<id>/head`, which
Coolify sets in every preview container (prod gets `main`); `AHL_PREVIEW=1`
forces preview mode locally. In a preview:

- It copies `/data/my_database.db` to `/tmp`, applies the branch's schema
  (`program.py schema`), and serves the copy. The shared file is only read.
- It exports `AHL_PREVIEW`, so `plugins/predictor.py` skips its startup
  retrain (`retrain.py` writes to `/data/my_database.db`).
- If the db isn't there, the container exits with
  `preview: /data/my_database.db missing. Turn off 'preview suffix'...`.

Previews show the PR's code and schema against production data as of the last
`just db-push`.

## One-time setup in Coolify

1. **DNS:** `*.ahl.ryancheley.com` → h-web-p-002 (`hcloud_zone_rrset.ryancheley_wildcard_ahl_a`
   in the infra repo).
2. **App → Preview Deployments:**
   - Enable preview deployments (`is_preview_deployments_enabled` on
     `coolify_application.ahl_data` in the infra repo, so an apply doesn't turn it off).
   - Keep Coolify's default URL template, `{{pr_id}}.{{domain}}`. The OpenTofu
     provider can't set the template, so the default keeps it out of the UI.
   - PR deployment access: **Repository members only**. A PR runs its code on
     the prod server, so don't allow fork PRs.
3. **App → Persistent Storage → Directories → `/data/ahl` → `/data`:** set PR
   suffix to "Share volume" (`is_preview_suffix_enabled = false`), so previews
   mount the same host folder. This stays in the UI: the OpenTofu provider can't
   manage host-path storages. Never add `AHL_PREVIEW` to the production variables.
4. **Trigger.** The app's source is currently the public repo, so previews are
   deployed by hand. Automatic deploys and PR comments with the preview link need the
   app's source to be the **GitHub App**, with "Pull requests: Read and write"
   and the "Pull request" event. A repository webhook can also trigger
   previews, but without the comments.
5. **Already-open PRs** aren't deployed automatically. Use **Load Pull
   Requests** → Deploy (for example, for #85).

## Caveats

- **Previews run on h-web-p-002 next to prod.** Each one uses about 100 MB RAM
  and a 90 MB db copy. Previews get the app's CPU/memory limits (Coolify
  builds their compose from the same settings). Check the preview container
  with `docker stats <uuid>-pr-<id>`.
- **Rate limits come from the app, not Traefik.** Coolify strips `traefik.*`
  custom labels from previews, so `plugins/hardening.py` enforces prod's numbers
  itself when `AHL_PREVIEW` is set: 10 req/s (burst 40) and 1 req/s (burst 5)
  for `?sql=`/`?_where=` per client IP, at most 4 open requests per IP and 24 in
  all. Client IP is the last `X-Forwarded-For` hop (Traefik's); requests without
  that header (Coolify's health check) are never limited. Prod is unaffected.
- **The Coolify token in `.env` only has start/stop scope**, so the API calls
  in this repo can't read or manage previews. A token with `read` (and `write`
  to trigger previews) is needed for that.
