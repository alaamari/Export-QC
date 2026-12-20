"""Synthetic regression tests for Export QC. Requires system ffmpeg and ffprobe."""
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

import app


class DetectorRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="exportqc-regression-")
        cls.folder = Path(cls.temp.name)
        cls.clips = {
            "moving": cls.encode("moving", ["-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=4"]),
            "still": cls.encode("still", ["-f", "lavfi", "-i", "color=c=gray:s=192x108:r=24:d=4"]),
            "blackgap": cls.encode("blackgap", [
                "-f", "lavfi", "-i", "color=c=gray:s=192x108:r=24:d=1.5",
                "-f", "lavfi", "-i", "color=c=black:s=192x108:r=24:d=0.5",
                "-f", "lavfi", "-i", "color=c=gray:s=192x108:r=24:d=1.5",
            ], graph="[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]"),
            "whiteflash": cls.encode("whiteflash", [
                "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=2",
                "-f", "lavfi", "-i", "color=c=white:s=192x108:r=24:d=0.041667",
                "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=2",
            ], graph="[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]"),
            "short_repeat": cls.encode("short_repeat", ["-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=4"], vf="loop=loop=2:size=1:start=48"),
            "freeze_middle": cls.encode("freeze_middle", ["-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=5"], graph=
                "[0:v]split=2[m][r0];[r0]select='eq(n,47)',setpts=PTS-STARTPTS,loop=loop=-1:size=1:start=0[r];[m][r]freezeframes=first=48:last=95:replace=0[v]"),
        }
        for name, grain in (("fresh_noise", "changing"), ("repeated_noise", "held"), ("clean_car_stop", "none")):
            cls.clips[name] = cls.car_hold(name, grain)
        cls.clips["static_cutaway"] = cls.car_hold("static_cutaway", "held", cutaway=True)
        for name, luma, chroma in (
            ("legal_black_10bit", "64", "512"),
            ("near_black_10bit", "65", "512"),
            ("black_with_dim_pixel", "64+eq(X,97)*eq(Y,53)", "512"),
            ("near_black_with_color", "64", "516"),
        ):
            cls.clips[name] = cls.lossless_clip(name, [
                "-f", "lavfi", "-i",
                f"nullsrc=s=192x108:r=24:d=0.25,format=yuv444p10le,geq=lum='{luma}':cb={chroma}:cr=512",
            ])

    @classmethod
    def lossless_clip(cls, name, inputs):
        output = cls.folder / f"{name}.mkv"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-c:v", "ffv1", str(output)],
            check=True, capture_output=True,
        )
        return output

    @classmethod
    def car_hold(cls, name, grain, *, cutaway=False):
        width, height = 192, 108
        rng = random.Random(721)
        raw = cls.folder / f"{name}.gray"

        def picture(car_x, different_shot=False):
            frame = bytearray(width * height)
            for y in range(height):
                for x in range(width):
                    level = 85 + (x // 8 * 13 + y // 8 * 17) % 85
                    if different_shot:
                        level = 254 - level
                    if car_x <= x < car_x + 32 and 68 <= y < 96:
                        level = 205 if 73 <= y < 89 else 39
                    frame[y * width + x] = level
            return frame

        def with_grain(base):
            frame = bytearray(base)
            # Each 2x2 block keeps its original average when the grain changes.
            for y in range(0, height, 2):
                for x in range(0, width, 2):
                    offsets = [-2, -2, 2, 2]
                    rng.shuffle(offsets)
                    i = y * width + x
                    for j, offset in zip((i, i + 1, i + width, i + width + 1), offsets):
                        frame[j] += offset
            return frame

        held_picture = picture(77, different_shot=cutaway)
        held_frame = with_grain(held_picture) if grain == "held" else held_picture
        with raw.open("wb") as out:
            for x in range(8, 80, 3):
                out.write(picture(x))
            for _ in range(48):
                out.write(with_grain(held_picture) if grain == "changing" else held_frame)
            for x in range(80, 152, 3):
                out.write(picture(x))
        return cls.lossless_clip(name, [
            "-f", "rawvideo", "-pixel_format", "gray", "-video_size", f"{width}x{height}", "-framerate", "24", "-i", str(raw),
        ])

    @classmethod
    def encode(cls, name, inputs, graph=None, vf=None):
        output = cls.folder / f"{name}.mp4"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs]
        if graph:
            cmd += ["-filter_complex", graph, "-map", "[v]"]
        if vf:
            cmd += ["-vf", vf]
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(output)]
        subprocess.run(cmd, check=True, capture_output=True)
        return output

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def scan(self, key):
        job_id = f"test-{key}"
        app.jobs[job_id] = {"id": job_id}
        return app.scan_file(str(self.clips[key]), job_id)

    def kinds(self, key):
        return {item["kind"] for item in self.scan(key)["events"]}

    def test_normal_motion_has_no_findings(self):
        self.assertEqual(self.kinds("moving"), set())

    def test_static_card_is_not_mislabeled_as_freeze_or_duplicates(self):
        self.assertEqual(self.kinds("still"), set())

    def test_black_gap_is_found_without_static_scene_repeat_false_positives(self):
        kinds = self.kinds("blackgap")
        self.assertIn("black_gap", kinds)
        self.assertNotIn("duplicate", kinds)
        self.assertNotIn("freeze", kinds)

    def test_single_white_flash_is_found(self):
        self.assertIn("white", self.kinds("whiteflash"))

    def test_short_duplicate_between_motion_is_found(self):
        self.assertIn("duplicate", self.kinds("short_repeat"))

    def test_long_freeze_between_motion_is_found(self):
        self.assertIn("freeze", self.kinds("freeze_middle"))

    def test_repeated_noise_supports_a_freeze(self):
        self.assertEqual(self.kinds("repeated_noise"), {"freeze"})

    def test_changing_noise_rules_out_a_freeze_even_when_the_picture_looks_identical(self):
        self.assertEqual(self.kinds("fresh_noise"), set())

    def test_static_cutaway_with_fixed_texture_is_not_a_freeze(self):
        self.assertEqual(self.kinds("static_cutaway"), set())

    def test_car_stopping_and_moving_again_with_no_grain_is_not_a_freeze(self):
        self.assertEqual(self.kinds("clean_car_stop"), set())

    def test_legal_10bit_black_is_detected(self):
        self.assertEqual(self.kinds("legal_black_10bit"), {"black_gap"})

    def test_nearly_black_frames_are_left_alone(self):
        for clip in ("near_black_10bit", "black_with_dim_pixel", "near_black_with_color"):
            with self.subTest(clip=clip):
                self.assertEqual(self.kinds(clip), set())


if __name__ == "__main__":
    unittest.main()
