"""Picture limits for heritage uploads: a JPEG is opened already reduced; PNG and WebP, always
decoded at full size, get a lower pixel limit."""
import contextlib
import io
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image, ImageFile, ImageOps, JpegImagePlugin, MpoImagePlugin, PngImagePlugin, WebPImagePlugin

from apps.common.errors import ApiError
from apps.fraternity import heritage
from apps.fraternity.models import PHOTO

TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "MPO": "image/jpeg"}
# The limit is the last pair accepted; one more row of pixels is refused.
LIMITS = {"JPEG": (5000, 5000), "PNG": (4000, 2000), "WEBP": (4000, 2000)}
RED, BLUE, GREEN = (200, 30, 30), (30, 30, 200), (30, 160, 60)


def encode(image, fmt, **options):
    out = io.BytesIO()
    if fmt == "WEBP":
        options.setdefault("method", 0)
    image.save(out, fmt, **options)
    return out.getvalue()


def upload(raw, fmt):
    return SimpleUploadedFile("sample", raw, content_type=TYPES[fmt])


def halves(size):
    """Left half red, right half blue."""
    image = Image.new("RGB", size, RED)
    image.paste(BLUE, (size[0] // 2, 0, size[0], size[1]))
    return image


def orientation(value):
    exif = Image.Exif()
    exif[0x0112] = value
    return exif.tobytes()


@contextlib.contextmanager
def pixel_loads():
    """Records every decode of pixels. Each plugin class is watched: WebP decodes in its own load."""
    seen = []
    patches = []
    for cls in (ImageFile.ImageFile, JpegImagePlugin.JpegImageFile, MpoImagePlugin.MpoImageFile,
                PngImagePlugin.PngImageFile, WebPImagePlugin.WebPImageFile):

        def load(image, *args, _original=cls.load, **kwargs):
            seen.append(image.size)
            return _original(image, *args, **kwargs)

        patches.append(mock.patch.object(cls, "load", load))
    for patch in patches:
        patch.start()
    try:
        yield seen
    finally:
        for patch in reversed(patches):
            patch.stop()


class PictureTestCase(SimpleTestCase):
    def assertColour(self, image, at, colour, tolerance=12):
        got = image.convert("RGB").getpixel(at)
        self.assertTrue(all(abs(a - b) <= tolerance for a, b in zip(got, colour)), f"{at}: {got} != {colour}")


def transparent_cases():
    """(format, picture, save options): the left half is transparent, the right half green."""
    rgba = Image.new("RGBA", (300, 200), (*GREEN, 255))
    rgba.paste((0, 0, 0, 0), (0, 0, 150, 200))
    palette = Image.new("P", (300, 200), 1)
    palette.putpalette([0, 0, 0, *GREEN])
    palette.paste(0, (0, 0, 150, 200))
    return (("PNG", rgba, {}), ("PNG", palette, {"transparency": 0}), ("WEBP", rgba, {"lossless": True}))


class HeritagePictureLimitTests(PictureTestCase):
    def stored(self, raw, fmt):
        content, content_type = heritage.prepare(PHOTO, upload(raw, fmt))
        self.assertEqual(content_type, "image/jpeg")
        return Image.open(io.BytesIO(content))

    def test_each_type_just_under_its_limit_is_accepted(self):
        for fmt, size in LIMITS.items():
            with self.subTest(fmt):
                raw = encode(Image.new("L" if fmt == "JPEG" else "RGB", size, 90), fmt)
                with pixel_loads() as seen:
                    result = self.stored(raw, fmt)
                self.assertEqual(max(result.size), 2000)
                self.assertTrue(seen)  # the watch does see a decode

    def test_each_type_just_over_its_limit_is_refused_before_any_pixel_is_loaded(self):
        for fmt, (width, height) in LIMITS.items():
            with self.subTest(fmt):
                raw = encode(Image.new("L" if fmt == "JPEG" else "RGB", (width, height + 1), 90), fmt)
                with pixel_loads() as seen, self.assertRaises(ApiError) as refused:
                    heritage.prepare(PHOTO, upload(raw, fmt))
                self.assertEqual(refused.exception.code, "file_too_large")
                self.assertEqual(refused.exception.fields,
                                 {"file": ["This picture is too large. Use a smaller one."]})
                self.assertEqual(seen, [])

    def test_a_large_jpeg_is_opened_reduced_and_stored_upright(self):
        # 24 MP, stored lying on its side: orientation 6 turns the left half to the top.
        raw = encode(halves((6000, 4000)), "JPEG", exif=orientation(6))
        with mock.patch.object(ImageOps, "exif_transpose", wraps=ImageOps.exif_transpose) as transpose:
            result = self.stored(raw, "JPEG")
        self.assertEqual(transpose.call_args.args[0].size, (3000, 2000))
        self.assertEqual(result.size, (1333, 2000))
        self.assertColour(result, (666, 100), RED)
        self.assertColour(result, (666, 1900), BLUE)

    def test_a_jpeg_with_one_short_side_is_opened_reduced_too(self):
        # Neither has both sides at twice MAX_EDGE. (size, orientation, opened as, stored as)
        cases = (((6528, 3672), 1, (3264, 1836), (2000, 1125)),
                 ((3999, 6250), 1, (2000, 3125), (1280, 2000)),
                 ((6528, 3672), 6, (3264, 1836), (1125, 2000)),
                 ((1600, 900), 1, (1600, 900), (1600, 900)))  # already small: not reduced, not enlarged
        for size, turn, opened, stored in cases:
            with self.subTest(size=size, orientation=turn):
                raw = encode(halves(size), "JPEG", exif=orientation(turn))
                with mock.patch.object(ImageOps, "exif_transpose", wraps=ImageOps.exif_transpose) as transpose:
                    result = self.stored(raw, "JPEG")
                self.assertEqual(transpose.call_args.args[0].size, opened)
                self.assertEqual(result.size, stored)
                width, height = stored
                # Orientation 6 turns the left half to the top.
                red, blue = (((width // 2, 50), (width // 2, height - 50)) if turn == 6 else
                             ((50, height // 2), (width - 50, height // 2)))
                self.assertColour(result, red, RED)
                self.assertColour(result, blue, BLUE)

    def test_a_large_two_picture_jpeg_is_stored_upright(self):
        first = halves((4032, 3024))
        raw = encode(first, "MPO", save_all=True, append_images=[first.copy()], exif=orientation(6))
        result = self.stored(raw, "MPO")
        self.assertEqual(result.size, (1500, 2000))
        self.assertColour(result, (750, 100), RED)
        self.assertColour(result, (750, 1900), BLUE)

    def test_grey_and_cmyk_jpegs(self):
        for mode, colour, expected in (("L", 90, (90, 90, 90)), ("CMYK", (0, 255, 255, 0), (255, 0, 0))):
            for size in ((300, 200), (4800, 3200)):
                with self.subTest(mode=mode, size=size):
                    result = self.stored(encode(Image.new(mode, size, colour), "JPEG"), "JPEG")
                    self.assertEqual(max(result.size), min(2000, size[0]))
                    self.assertColour(result, (10, 10), expected)

    def test_transparency_is_put_on_white(self):
        for fmt, image, options in transparent_cases():
            with self.subTest(fmt=fmt, mode=image.mode):
                result = self.stored(encode(image, fmt, **options), fmt)
                self.assertEqual(result.size, (300, 200))
                self.assertColour(result, (20, 100), (255, 255, 255))
                self.assertColour(result, (280, 100), GREEN)
