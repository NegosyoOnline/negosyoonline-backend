"""Avatar picture limits: a JPEG is opened already reduced; PNG and WebP, always decoded at full
size, get a lower pixel limit. The result must stay what the old code gave."""
import io
from unittest import mock

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageStat

from apps.common.errors import ApiError
from apps.fraternity.tests.test_picture_limits import (
    BLUE, GREEN, RED, PictureTestCase, encode, halves, orientation, pixel_loads, transparent_cases,
    upload,
)
from apps.members import account_settings

# The limit is the last pair accepted; one more row of pixels is refused.
LIMITS = {"JPEG": (8000, 5000), "PNG": (4000, 2000), "WEBP": (4000, 2000)}
# A reduced JPEG decode is not the same filter as a full one, so the sharp grid edges differ a little.
# Per channel, on 0 to 255. Measured here: mean up to 2.7, single pixel up to about 55. For scale, the
# same picture moved 4 pixels differs by a mean of 30 or more, and turned wrong by over 100.
MEAN_TOLERANCE, MAX_TOLERANCE = 4.0, 80


def old_avatar(raw):
    """The pipeline before this change (commit 958c27df), for a picture without transparency."""
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    edge = min(account_settings.AVATAR_EDGE, *image.size)
    image = ImageOps.fit(image, (edge, edge), method=Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()


def detailed(size):
    """Coloured areas and a grid: a wrong crop or turn shows in the pixels."""
    width, height = size
    image = halves(size)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, height // 2, width // 2, height), fill=GREEN)
    draw.ellipse((width // 8, height // 8, width // 2, height // 2), fill=(240, 220, 40))
    step = max(width, height) // 16
    for x in range(0, width, step):
        draw.line((x, 0, x, height), fill=(0, 0, 0), width=step // 10 + 1)
    for y in range(0, height, step):
        draw.line((0, y, width, y), fill=(255, 255, 255), width=step // 10 + 1)
    return image


class AvatarPictureLimitTests(PictureTestCase):
    def made(self, raw, fmt):
        return Image.open(io.BytesIO(account_settings.prepare_avatar(upload(raw, fmt))))

    def assertLikeOld(self, raw, fmt):
        new = self.made(raw, fmt).convert("RGB")
        old = Image.open(io.BytesIO(old_avatar(raw))).convert("RGB")
        self.assertEqual(new.size, old.size)
        difference = ImageStat.Stat(ImageChops.difference(new, old))
        self.assertLessEqual(max(difference.mean), MEAN_TOLERANCE)
        self.assertLessEqual(max(high for _, high in difference.extrema), MAX_TOLERANCE)
        return new

    def test_each_type_just_under_its_limit_is_accepted(self):
        for fmt, size in LIMITS.items():
            with self.subTest(fmt):
                raw = encode(Image.new("L" if fmt == "JPEG" else "RGB", size, 90), fmt)
                self.assertEqual(self.made(raw, fmt).size, (512, 512))

    def test_each_type_just_over_its_limit_is_refused_before_any_pixel_is_loaded(self):
        for fmt, (width, height) in LIMITS.items():
            with self.subTest(fmt):
                raw = encode(Image.new("L" if fmt == "JPEG" else "RGB", (width, height + 1), 90), fmt)
                with pixel_loads() as seen, self.assertRaises(ApiError) as refused:
                    account_settings.prepare_avatar(upload(raw, fmt))
                self.assertEqual(refused.exception.code, "image_too_large")
                self.assertEqual(refused.exception.fields,
                                 {"image": ["This photo is too large. Use a smaller one."]})
                self.assertEqual(seen, [])

    def test_a_jpeg_is_judged_by_what_it_still_measures_once_reduced(self):
        # 2047 wide is too narrow to be reduced; 4032 by 3024 is halved.
        for size in ((2047, 5862), (4032, 3024), (3024, 4032)):
            with self.subTest(size=size):
                raw = encode(Image.new("L", size, 90), "JPEG")
                self.assertEqual(self.made(raw, "JPEG").size, (512, 512))

    def test_a_long_narrow_jpeg_is_refused_before_any_pixel_is_loaded(self):
        for size in ((2047, 5863), (2047, 19540)):
            with self.subTest(size=size):
                raw = encode(Image.new("L", size, 90), "JPEG")
                with pixel_loads() as seen, self.assertRaises(ApiError) as refused:
                    account_settings.prepare_avatar(upload(raw, "JPEG"))
                self.assertEqual(refused.exception.code, "image_too_large")
                self.assertEqual(seen, [])

    def test_a_png_and_a_webp_just_under_their_limit_still_pass(self):
        for fmt in ("PNG", "WEBP"):
            with self.subTest(fmt):
                raw = encode(Image.new("RGB", (4000, 1999), (90, 90, 90)), fmt)
                self.assertEqual(self.made(raw, fmt).size, (512, 512))

    def test_a_large_jpeg_is_opened_reduced_and_stored_upright(self):
        raw = encode(halves((6000, 4000)), "JPEG", exif=orientation(6))
        with mock.patch.object(ImageOps, "exif_transpose", wraps=ImageOps.exif_transpose) as transpose:
            result = self.made(raw, "JPEG")
        self.assertEqual(transpose.call_args.args[0].size, (3000, 2000))
        self.assertEqual(result.size, (512, 512))
        self.assertColour(result, (256, 20), RED)
        self.assertColour(result, (256, 490), BLUE)

    def test_rotated_jpegs_match_the_old_result(self):
        for value in (1, 3, 6, 8):
            for size in ((4031, 3023), (3023, 4031)):
                with self.subTest(orientation=value, size=size):
                    self.assertLikeOld(encode(detailed(size), "JPEG", exif=orientation(value)), "JPEG")

    def test_a_two_picture_jpeg_matches_the_old_result(self):
        first = detailed((4032, 3024))
        raw = encode(first, "MPO", save_all=True, append_images=[Image.new("RGB", first.size, BLUE)],
                     exif=orientation(6))
        self.assertEqual(Image.open(io.BytesIO(raw)).format, "MPO")
        self.assertEqual(self.assertLikeOld(raw, "MPO").size, (512, 512))

    def test_a_cmyk_jpeg_matches_the_old_result(self):
        raw = encode(detailed((4032, 3024)).convert("CMYK"), "JPEG", exif=orientation(6))
        self.assertLikeOld(raw, "JPEG")

    def test_small_jpegs_are_exactly_the_old_result(self):
        for size in ((300, 200), (511, 700), (600, 800), (1023, 700), (2047, 1023)):
            with self.subTest(size=size):
                raw = encode(detailed(size), "JPEG", exif=orientation(6))
                self.assertEqual(account_settings.prepare_avatar(upload(raw, "JPEG")), old_avatar(raw))

    def test_grey_and_cmyk_jpegs(self):
        for mode, colour, expected in (("L", 90, (90, 90, 90)), ("CMYK", (0, 255, 255, 0), (255, 0, 0))):
            for size in ((300, 200), (4800, 3200)):
                with self.subTest(mode=mode, size=size):
                    result = self.made(encode(Image.new(mode, size, colour), "JPEG"), "JPEG")
                    self.assertEqual(result.size, (min(512, size[1]),) * 2)
                    self.assertColour(result, (10, 10), expected)

    def test_transparency_is_put_on_white(self):
        for fmt, image, options in transparent_cases():
            with self.subTest(fmt=fmt, mode=image.mode):
                result = self.made(encode(image, fmt, **options), fmt)
                self.assertEqual(result.size, (200, 200))
                self.assertColour(result, (10, 100), (255, 255, 255))
                self.assertColour(result, (190, 100), GREEN)
