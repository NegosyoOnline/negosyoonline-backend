# z8uq9mqc3r: PIM featured video shows on its own (backend)

Branch `fix/z8uq9mqbqk-featured-video-be`. Source: ruling FEATURED-VIDEO-OVERVIEW-ONLY (Coach Ed, 2026-12-06). No TWCinc code. No migration, no new switch.

`apps/education/pic.py` `_videos_out`: the Featured video (`featured_video`, resolved with the same family/variant override and hidden rules) leads the member `videos` list with `featured: true` when it is a valid media-library video, even if it is not in Education videos. If it is also listed there it appears once, first, keeping that item's title, description, poster and transcript. Other videos follow in their order with `featured: false`. An invalid key is ignored; no featured key leaves the output unchanged. Videos have no `is_hidden` rule of their own; a variant that hides `videos` or `featured_video` is handled by the resolver as before.

Tests: `FeaturedVideoTests` in `apps/education/tests/test_pic.py`.
