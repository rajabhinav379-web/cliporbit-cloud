import shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from engine.render_candidates import render, probe

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg and FFprobe are required")
class SyntheticMediaRenderTests(unittest.TestCase):
    def test_captioned_portrait_video_tracks_and_poster(self):
        with tempfile.TemporaryDirectory(prefix="cliporbit-test-") as td:
            root=Path(td); source=root/"source.mp4"
            subprocess.run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y",
                "-f","lavfi","-i","color=c=0x223344:s=1280x720:r=24:d=33",
                "-f","lavfi","-i","sine=frequency=440:duration=33","-shortest",
                "-c:v","libx264","-preset","ultrafast","-pix_fmt","yuv420p","-c:a","aac",str(source)],check=True)
            words=[]; t=.3
            for i in range(100):
                words.append({"text":f"word{i}." if i%10==9 else f"word{i}","start":t,"end":t+.18})
                t+=.3
            result=render(source,{"candidate_id":"CO-FIRST-PRESS-001","rank":1,"start_seconds":0,"end_seconds":32},
                          words,root/"package",33,1080,1920,30)
            mp4=root/"package"/result["video_path"]
            self.assertTrue(mp4.is_file() and mp4.stat().st_size>50000)
            self.assertTrue((root/"package"/result["subtitle_path"]).is_file())
            self.assertTrue((root/"package"/result["webvtt_path"]).read_text().startswith("WEBVTT"))
            ass_text=(root/"package"/result["ass_subtitle_path"]).read_text()
            self.assertIn("PlayResX: 1080",ass_text)
            self.assertIn("PlayResY: 1920",ass_text)
            self.assertIn("Default,DejaVu Sans,34",ass_text)
            self.assertIn(",2,70,70,780,1",ass_text)
            self.assertTrue((root/"package"/result["poster_path"]).is_file())
            meta=probe(mp4)
            video=next(x for x in meta["streams"] if x["codec_type"]=="video")
            audio=next(x for x in meta["streams"] if x["codec_type"]=="audio")
            self.assertEqual((video["width"],video["height"]),(1080,1920))
            self.assertTrue(audio)
            self.assertGreaterEqual(float(meta["format"]["duration"]),30)
            self.assertLessEqual(float(meta["format"]["duration"]),60)

if __name__=="__main__": unittest.main()
