import os
import tempfile
import unittest

from PIL import Image, ImageDraw

if not __package__:
    import _bootstrap  # noqa: F401

from astrbot_plugin_collectimage.database import Database
from astrbot_plugin_collectimage.main import CollectImagePlugin


def _make_art(path, seed=0, size=(640, 640), format="PNG", **save_kwargs):
    """Generate a structured (gradient + shapes) image so dHash is stable."""
    img = Image.new("RGB", size)
    px = img.load()
    w, h = size
    for y in range(h):
        for x in range(w):
            r = (x * 255 // w + seed * 40) % 256
            g = (y * 255 // h + seed * 80) % 256
            b = ((x + y) * 255 // (w + h) + seed * 120) % 256
            px[x, y] = (r, g, b)
    draw = ImageDraw.Draw(img)
    for i in range(5 + seed):
        cx = (w // 6) * (i + 1) % w
        cy = (h // 5) * (i + 1) % h
        rr = 30 + (i * 17 + seed * 23) % 90
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                     fill=((i * 55 + seed * 30) % 256, (i * 90) % 256, (i * 33) % 256))
    img.save(path, format=format, **save_kwargs)
    return path


def _hamming(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


class PhashDedupTests(unittest.TestCase):
    def setUp(self):
        self.plugin = object.__new__(CollectImagePlugin)

    def test_phash_signature_format(self):
        with tempfile.TemporaryDirectory() as d:
            p = _make_art(os.path.join(d, "a.png"), seed=1)
            sig = self.plugin._calculate_phash(p)
            self.assertEqual(len(sig), 80)
            int(sig, 16)  # 合法 hex
            self.assertIsNotNone(Database._split_phash(sig))

    def test_recompressed_and_resized_is_near_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            base = _make_art(os.path.join(d, "base.png"), seed=2)
            jpg = os.path.join(d, "recompressed.jpg")
            Image.open(base).convert("RGB").save(jpg, format="JPEG", quality=55)
            small = os.path.join(d, "small.png")
            im = Image.open(base).convert("RGB")
            im.resize((im.width // 2, im.height // 2)).save(small, format="PNG")

            sig_base = self.plugin._calculate_phash(base)
            sig_jpg = self.plugin._calculate_phash(jpg)
            sig_small = self.plugin._calculate_phash(small)

            self.assertLessEqual(_hamming(sig_base[16:], sig_jpg[16:]), 24)
            self.assertLessEqual(_hamming(sig_base[16:], sig_small[16:]), 24)

    def test_different_images_are_not_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            a = _make_art(os.path.join(d, "a.png"), seed=3)
            b = _make_art(os.path.join(d, "b.png"), seed=11)
            sig_a = self.plugin._calculate_phash(a)
            sig_b = self.plugin._calculate_phash(b)
            self.assertGreater(_hamming(sig_a, sig_b), 24)

    def test_database_find_similar_phash(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(d)
            try:
                sig = self.plugin._calculate_phash(_make_art(os.path.join(d, "x.png"), seed=5))
                self.assertTrue(db.insert_image(
                    file_hash="h1", file_path=os.path.join(d, "x.png"),
                    file_name="x.png", group_id="g", sender_id="s",
                    timestamp=1, phash=sig,
                ))
                hit = db.find_similar_phash(sig, threshold=24)
                self.assertIsNotNone(hit)
                self.assertEqual(hit["file_hash"], "h1")

                other = self.plugin._calculate_phash(_make_art(os.path.join(d, "y.png"), seed=17))
                self.assertIsNone(db.find_similar_phash(other, threshold=24))
            finally:
                db.close()

    def test_duplicate_groups_cluster(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(d)
            try:
                base = _make_art(os.path.join(d, "b0.png"), seed=7)
                sig0 = self.plugin._calculate_phash(base)
                jpg = os.path.join(d, "b0.jpg")
                Image.open(base).convert("RGB").save(jpg, format="JPEG", quality=50)
                sig1 = self.plugin._calculate_phash(jpg)
                db.insert_image("h0", base, "b0.png", "g", "s", 1, phash=sig0)
                db.insert_image("h1", jpg, "b0.jpg", "g", "s", 2, phash=sig1)

                groups = db.find_duplicate_groups(threshold=24)
                self.assertEqual(len(groups), 1)
                self.assertEqual(len(groups[0]), 2)
            finally:
                db.close()

    def test_legacy_short_phash_is_recomputed(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(d)
            try:
                db.insert_image("h0", "/nope.png", "n.png", "g", "s", 1, phash="0123456789abcdef")
                self.assertEqual(db.count_images_without_valid_phash(), 1)
            finally:
                db.close()

    def test_mih_duplicate_groups_exactness_and_scale(self):
        import random
        import time
        rng = random.Random(42)
        with tempfile.TemporaryDirectory() as d:
            db = Database(d)
            try:
                base64 = rng.getrandbits(64)
                base256 = rng.getrandbits(256)
                # Flip exactly 8 bits in d64 and 24 bits in d256 (boundary case!)
                near64 = base64 ^ sum(1 << (i * 7) for i in range(8))
                near256 = base256 ^ sum(1 << (i * 10) for i in range(24))
                rows = [
                    ("near_a", f"{base64:016x}{base256:064x}"),
                    ("near_b", f"{near64:016x}{near256:064x}"),
                ]
                for i in range(5000):
                    rows.append((f"r_{i}", f"{rng.getrandbits(64):016x}{rng.getrandbits(256):064x}"))
                conn = db._get_connection()
                with conn:
                    conn.executemany(
                        "INSERT INTO images(file_hash,file_path,file_name,group_id,sender_id,timestamp,phash) "
                        "VALUES (?,'/p','p','g','s',1,?)",
                        rows,
                    )
                t0 = time.perf_counter()
                groups = db.find_duplicate_groups(threshold=24, d64_threshold=8)
                elapsed = time.perf_counter() - t0
                self.assertLess(elapsed, 1.0)
                matched_pair = any({r["id"] for r in g} >= {1, 2} for g in groups)
                self.assertTrue(matched_pair)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
