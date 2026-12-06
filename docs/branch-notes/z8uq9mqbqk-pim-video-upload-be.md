# z8uq9mqbqk: PIM video upload in dashboard (backend)

Branch `feat/z8uq9mqbqk-pim-video-upload-be`. Source: ruling PIM-VIDEO-UPLOAD-IN-DASHBOARD and Manager decision PIM-VIDEO-UPLOAD-LESSON-GATING (2026-12-07). No TWCinc code. No migration.

## What it does

The catalog-owner store owner uploads a video file in Product Information > Media library. The video is created in the store's OWN Stream library (`stream.library_for_site`), a `PicMedia` row of kind `video` is added (url `https://iframe.mediadelivery.net/embed/<library>/<guid>`, passes `staff_validate.bunny_video_url`, so the pickers and the storefront need no change), and the browser gets a TUS signature. No new switch; `MEDIA_VIDEO_BUNNY_ENABLED` is not read. Gate: the existing owner PIM gates (MEMBERS_ENABLED, owner session + Origin, own Santé site, `is_catalog_writer`, all 404) plus library + key like a lesson (`503 video_not_available`, "Video uploads are not available yet.").

Code: `apps/education/pim_video.py` (new), routing in `apps/education/staff_pim.py` `_media`/`_route`, audit naming in `apps/education/api_owner_pim.py`. Tests: `apps/education/tests/test_pim_video_upload.py`.

## API (owner route; base `/v1/sites/{site_id}/pim/`)

### POST `media/video/upload/`
Needs the allowed Origin (a write). Body JSON `{name, size, alt?}`: `name` 1-200 plain text, `size` positive integer bytes (the file's size), `alt` optional up to 300.

201:
```
{"media": {"id", "key", "name", "alt", "kind": "video", "size": null, "url": "https://iframe.mediadelivery.net/embed/<library>/<guid>", "restricted": false},
 "upload": {"endpoint", "library_id", "video_id", "signature", "expires"}}
```
`upload` is exactly what `training.js` feeds to `tus.js` for a lesson (same keys as `stream.tus_signature`, valid 6 hours). The FE uploads the file to `upload.endpoint` with TUS headers `AuthorizationSignature`, `AuthorizationExpire`, `VideoId`, `LibraryId` as for lessons.

Errors (body `{"error": {code, message, field?}}`):
- 400 `video_too_large` (field `size`, "This video is too large to upload.") when `size > MEDIA_VIDEO_MAX_BYTES` (default 2,000,000,000)
- 400 `invalid_request` (field `name` or `size` or the unknown field)
- 503 `video_not_available` "Video uploads are not available yet." (no library row or key variable missing)
- 502 `video_failed` "The video could not be started. Try again." (Bunny create failed: no row left)
- 403 `origin_required`, 401 not signed in, 404 not the catalog-owner site or switch off
- 403 `upload_not_offered` on the HQ staff route (`/staff/v1/pim/media/video/upload/`): "Video files are uploaded in the store dashboard. Paste a link here."

If the row write fails after the Bunny create, the Bunny video is deleted again. One AccountAuditEvent `pic.media-video` with `{site_id, kind: "media", row_id, status: null}` (no name, no content).

### GET `media/{id}/video/status/`
Read only (no Origin needed, not audited). Asks Bunny (store's own key) and answers 200 `{"media": <media row>, "status": "processing" | "ready" | "failed"}`. Bunny `uploading` (bytes not all there yet) reads as `processing`. On `ready` the row's `size` is recorded from Bunny's storage size, so `media.size` is set from then on. Poll it (for example every 3-5 seconds) until `ready` or `failed`.
- 404 `not_found` for an unknown id, a non-video row, or a video whose link is not in this store's own library (a pasted link)
- 503 `video_not_available` no library/key, 502 `video_failed` Bunny could not be read, 403 `upload_not_offered` on the staff route, 405 for POST

### Unchanged
`POST media/` with `{kind: "video", url, name, alt}` (paste a Bunny Stream link) and `GET media/?kind=video` work as before. The Media list does not carry a ready/processing flag (no column; no migration): a freshly uploaded row is not playable until `status` says `ready`, so the FE should call `status` for its own just-uploaded row, and for the video pickers should check `status` of a chosen own-library row if it wants to block unready ones.

## Not covered (open points for the Supervisor)
- A `failed` upload leaves its row in the Media library; no delete route for media rows exists. FE could hide it after `failed`, or a follow-up could add a delete (deleting the Bunny video too).
- If the audit write fails after a successful create, the row rolls back (same transaction) and the empty Bunny video stays orphaned (no bytes, no cost). The lesson path avoids this only because it has no audit in the same transaction.
- The Bunny create happens inside the owner write's transaction (audit atomicity), like no other owner PIM write; it is one short API call.
