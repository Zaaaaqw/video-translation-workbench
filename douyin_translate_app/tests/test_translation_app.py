from __future__ import annotations

import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from requests.exceptions import Timeout

from douyin_translate_app.app import (
    app,
    CAPTURE_JOBS,
    CaptureRequest,
    DUB_JOBS,
    DubRequest,
    INDEX_HTML,
    LANDING_HTML,
    PRIVACY_HTML,
    TERMS_HTML,
    TIKTOK_VERIFICATION_FILE,
    TikTokPublishRequest,
    TikTokStudioRequest,
    TRANSLATION_JOBS,
    _capture_job_public,
    _dub_job_public,
    _start_capture_job,
    _start_dub_job,
    _start_translation_job,
    _translation_job_public,
    _tiktok_media_signature,
)

from douyin_translate_app.bgm import _mix_command, score_bgm_track
from douyin_translate_app.us_music import _merge_ai_choices, _normalize_apple_song, search_us_hot_songs
from douyin_translate_app.content_store import (
    DouyinItem,
    delete_douyin_item,
    discover_douyin_items,
    save_translation,
    set_library_root,
)
from douyin_translate_app.speech_pipeline import prepare_timed_translation
from douyin_translate_app.douyin_capture import (
    _best_media_source,
    _browser_state_metadata,
    _download_validated_video,
    _probe_downloaded_video,
    extract_douyin_url,
    parse_capture_payload,
)
from douyin_translate_app.douyin_discovery import (
    extract_search_response_candidates,
    normalize_crawler_settings,
    rank_candidates,
    score_candidate,
)
from douyin_translate_app.translator import normalize_translation, parse_json_response
from douyin_translate_app.tiktok_client import (
    authorization_url,
    chunk_plan,
    exchange_code,
    generate_pkce_verifier,
    initialize_direct_post_from_url,
    pkce_challenge,
    upload_video,
    utf16_length,
)
from douyin_translate_app.tiktok_store import TikTokConfig
from douyin_translate_app.video_dubber_worker import (
    _atempo_filter,
    _normalize_srt_for_short_video,
    _original_audio_mix_filter,
    _quality_profile,
    _timed_segments_srt,
    _video_codec_args,
    _word_boundaries_srt,
)
from douyin_translate_app.video_dubber import _parse_worker_progress
from douyin_translate_app.video_dubber_worker import _ffmpeg_progress_seconds


class ContentStoreTests(unittest.TestCase):
    def test_public_pages_exist_and_expose_legal_links(self):
        self.assertTrue(LANDING_HTML.is_file())
        self.assertTrue(PRIVACY_HTML.is_file())
        self.assertTrue(TERMS_HTML.is_file())
        homepage = LANDING_HTML.read_text(encoding="utf-8")
        self.assertIn('href="/privacy"', homepage)
        self.assertIn('href="/terms"', homepage)
        self.assertIn('href="/studio"', homepage)

    def test_tiktok_verification_filename_is_strict(self):
        self.assertIsNotNone(TIKTOK_VERIFICATION_FILE.fullmatch("tiktokExample_123.txt"))
        self.assertIsNotNone(TIKTOK_VERIFICATION_FILE.fullmatch("tiktok9ByLHW3dA79.txt"))
        self.assertIsNone(TIKTOK_VERIFICATION_FILE.fullmatch("../settings.json"))
        self.assertIsNone(TIKTOK_VERIFICATION_FILE.fullmatch("verification.html"))

    def test_tiktok_publish_dialog_contains_required_disclosures(self):
        studio = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('id="commercialDisclosure"', studio)
        self.assertIn('id="commercialNotice"', studio)
        self.assertIn("Music Usage Confirmation", studio)
        self.assertIn("Branded Content Policy", studio)
        self.assertIn("brandContent", studio)
        self.assertIn("option.value === 'SELF_ONLY'", studio)
        self.assertNotIn('id="publishBgm"', studio)
        self.assertNotIn('id="previewBgm"', studio)
        self.assertNotIn('id="bgmDucking"', studio)
        self.assertNotIn('id="uploadBgm"', studio)
        self.assertIn('/api/tiktok/sandbox-auto-publish/', studio)
        self.assertIn('分步处理只把原画导入素材库', studio)
        self.assertIn('sandboxAccountValid', studio)
        self.assertIn('开启“私人账号”', studio)
        self.assertIn('id="captureStepByStep"', studio)
        self.assertIn('④ 选择音乐并发布到 TikTok', studio)
        self.assertNotIn("addEventListener('paste'", studio)
        self.assertIn('id="usMusicSelect"', studio)
        self.assertIn('id="recommendUsMusic"', studio)
        self.assertIn('id="studioWithUsMusic"', studio)
        self.assertIn('/api/music/us-hot/recommend/', studio)

    def test_studio_omits_automatic_collection(self):
        studio = INDEX_HTML.read_text(encoding="utf-8")
        self.assertNotIn('id="crawlerKeywords"', studio)
        self.assertNotIn('id="runCrawler"', studio)
        self.assertNotIn("/api/crawler", studio)
        route_paths = {route.path for route in app.routes}
        self.assertNotIn("/api/crawler", route_paths)
        self.assertNotIn("/api/crawler/run", route_paths)
        self.assertNotIn("/api/crawler/open-login", route_paths)

    def test_studio_uses_background_translation_jobs(self):
        studio = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("/api/translation-jobs", studio)
        self.assertIn("runTranslationJob", studio)
        self.assertIn("/api/capture-jobs", studio)
        self.assertIn("runCaptureJob", studio)
        self.assertIn("/api/dub-jobs", studio)
        self.assertIn("runDubJob", studio)

    def test_studio_exposes_high_quality_rendering_control(self):
        studio = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('id="videoQuality"', studio)
        self.assertIn('<option value="high" selected>', studio)
        self.assertEqual(DubRequest().quality, "high")
        self.assertIn('id="subtitleMode"', studio)
        self.assertIn('id="asrModel"', studio)
        self.assertIn('id="videoEncoder"', studio)
        self.assertEqual(DubRequest().subtitle_mode, "speech")
        self.assertEqual(DubRequest().asr_model, "auto")
        self.assertEqual(DubRequest().encoder, "auto")
        self.assertIn('id="preserveOriginalAudio"', studio)
        self.assertIn('id="originalAudioVolume"', studio)
        self.assertIn('id="duckOriginalAudio"', studio)
        self.assertTrue(DubRequest().preserve_original_audio)
        self.assertAlmostEqual(DubRequest().original_audio_volume, 0.28)
        self.assertTrue(DubRequest().duck_original_audio)

    def test_original_audio_mix_keeps_music_and_ducks_for_english_voice(self):
        chain = _atempo_filter(0.25)
        product = 1.0
        for part in chain.split(","):
            product *= float(part.split("=", 1)[1])
        self.assertAlmostEqual(product, 0.25, places=7)

        graph = _original_audio_mix_filter(0.75, 0.28, True)
        self.assertIn("[0:a:0]atempo=0.75000000", graph)
        self.assertIn("volume=0.2800", graph)
        self.assertIn("sidechaincompress", graph)
        self.assertIn("[aout]", graph)

        steady_graph = _original_audio_mix_filter(1.0, 0.4, False)
        self.assertIn("volume=0.4000", steady_graph)
        self.assertNotIn("sidechaincompress", steady_graph)

    @patch("douyin_translate_app.app._library_items", return_value=[])
    @patch("douyin_translate_app.app._translate_one")
    def test_translation_job_returns_before_slow_work_finishes(self, translate_one: Mock, library_items: Mock):
        def delayed(*args, **kwargs):
            time.sleep(0.12)
            return {"cached": False, "item": {}}

        translate_one.side_effect = delayed
        started = time.monotonic()
        job = _start_translation_job(
            ["video-a", "video-b"],
            force=False,
            workers=2,
        )
        self.assertLess(time.monotonic() - started, 0.1)
        deadline = time.monotonic() + 3
        state = job
        while state["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.03)
            state = _translation_job_public(job["job_id"])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["success_count"], 2)
        TRANSLATION_JOBS.pop(job["job_id"], None)

    @patch("douyin_translate_app.app._library_item")
    @patch("douyin_translate_app.app.capture_douyin_video")
    def test_capture_job_returns_before_slow_download_finishes(
        self,
        capture_video: Mock,
        library_item: Mock,
    ):
        result = Mock(video_id="video-c", cached=False)
        result.as_dict.return_value = {"video_id": "video-c", "cached": False}

        def delayed(*args, **kwargs):
            time.sleep(0.12)
            return result

        capture_video.side_effect = delayed
        item = Mock()
        item.public_dict.return_value = {"video_id": "video-c"}
        library_item.return_value = item
        started = time.monotonic()
        job = _start_capture_job(
            CaptureRequest(share_text="https://v.douyin.com/demo", strategy="balanced")
        )
        self.assertLess(time.monotonic() - started, 0.1)
        deadline = time.monotonic() + 3
        state = job
        while state["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.03)
            state = _capture_job_public(job["job_id"])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["result"]["capture"]["video_id"], "video-c")
        CAPTURE_JOBS.pop(job["job_id"], None)

    @patch("douyin_translate_app.app._library_items", return_value=[])
    @patch("douyin_translate_app.app._dub_one")
    def test_dub_job_returns_before_slow_render_finishes(self, dub_one: Mock, library_items: Mock):
        def delayed(video_id, request, **kwargs):
            kwargs["progress_callback"](55, "正在编码高清画面")
            time.sleep(0.12)
            return {"manifest": {"output_video": f"{video_id}.mp4"}, "item": {}}

        dub_one.side_effect = delayed
        request = DubRequest(quality="high")
        started = time.monotonic()
        job = _start_dub_job(["video-hd"], request)
        self.assertLess(time.monotonic() - started, 0.1)
        deadline = time.monotonic() + 3
        state = job
        while state["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.03)
            state = _dub_job_public(job["job_id"])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["success_count"], 1)
        self.assertEqual(state["quality"], "high")
        DUB_JOBS.pop(job["job_id"], None)

    def test_studio_assist_only_requires_caption_and_visibility(self):
        request = TikTokStudioRequest(caption="Hello", visibility="everyone")
        self.assertEqual(request.caption, "Hello")
        self.assertEqual(request.visibility, "everyone")
        self.assertEqual(request.music_query, "")

    def test_studio_assist_accepts_us_music_search(self):
        request = TikTokStudioRequest(
            caption="Hello", visibility="everyone",
            music_query="Song Artist", music_title="Song", music_artist="Artist",
        )
        self.assertEqual(request.music_query, "Song Artist")

    def test_us_hot_music_normalization_search_and_ai_merge(self):
        first = _normalize_apple_song({
            "id": "1", "name": "City Lights", "artistName": "Artist A",
            "genres": [{"name": "Pop"}], "url": "https://example.com/1",
        }, 1)
        second = _normalize_apple_song({
            "id": "2", "name": "Quiet River", "artistName": "Artist B",
            "genres": [{"name": "Ambient"}], "url": "https://example.com/2",
        }, 2)
        self.assertEqual(search_us_hot_songs([first, second], "city pop")[0]["id"], "1")
        matched = _merge_ai_choices(
            [first, second], [{"id": "2", "score": 94, "reason": "适合夜景"}], limit=2
        )
        self.assertEqual(matched[0]["id"], "2")
        self.assertEqual(matched[0]["match_score"], 94)

    def test_direct_post_keeps_music_confirmation_fields(self):
        request = TikTokPublishRequest(
            privacy_level="SELF_ONLY",
            ownership_confirmed=True,
            publish_consent=True,
            music_usage_confirmed=True,
        )
        self.assertTrue(request.music_usage_confirmed)
        self.assertEqual(request.bgm_mode, "none")
        self.assertAlmostEqual(request.bgm_volume, 0.12)
        self.assertTrue(request.bgm_ducking)

    def test_bgm_match_rewards_shanghai_night_keywords(self):
        city = {
            "track_id": "a" * 16,
            "title": "Shanghai City Pop",
            "moods": ["travel", "upbeat", "city"],
            "keywords": ["citywalk", "metro"],
            "energy": 0.78,
        }
        night = {
            "track_id": "b" * 16,
            "title": "Night Skyline",
            "moods": ["night", "cinematic", "city"],
            "keywords": ["外滩", "skyline", "日落"],
            "energy": 0.58,
        }
        caption = "Shanghai Bund night skyline after sunset 外滩夜景攻略"
        city_score, _ = score_bgm_track(city, caption)
        night_score, reasons = score_bgm_track(night, caption)
        self.assertGreater(night_score, city_score)
        self.assertTrue(any("关键词" in value for value in reasons))

    def test_bgm_mix_keeps_video_stream_and_ducks_under_voice(self):
        command = _mix_command(
            Path("ffmpeg.exe"),
            Path("video.mp4"),
            Path("bgm.m4a"),
            Path("output.mp4"),
            duration=42.0,
            volume=0.12,
            ducking=True,
            has_audio=True,
        )
        self.assertIn("copy", command)
        self.assertIn("sidechaincompress", " ".join(command))
        self.assertIn("volume=0.1200", " ".join(command))

    def test_library_root_setting_is_persisted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = root / "settings.json"
            selected_dir = root / "素材"
            selected_dir.mkdir()
            selected = set_library_root(f'"{selected_dir}"', settings_path=settings)
            self.assertEqual(selected, selected_dir.resolve())
            saved = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(saved["library_root"], str(selected_dir.resolve()))

    def test_extracts_douyin_link_from_full_share_text(self):
        value = "上海攻略 [https://v.douyin.com/ExampleShareId/](https://v.douyin.com/ExampleShareId/) 复制观看"
        self.assertEqual(extract_douyin_url(value), "https://v.douyin.com/ExampleShareId/")
        with self.assertRaises(ValueError):
            extract_douyin_url("https://douyin.com.example.invalid/video/123")

    def test_parses_public_capture_payload(self):
        parsed = parse_capture_payload(
            {
                "code": 200,
                "data": {
                    "aweme_id": "9000000000000000001",
                    "desc": "上海一日游\n第二行",
                    "author": {"nickname": "作者", "uid": "100"},
                    "video": {
                        "duration": 140667,
                        "width": 1080,
                        "height": 1920,
                        "play_addr": {
                            "url_list": ["https://v26-webf.douyinvod.com/path/video.mp4"]
                        },
                    },
                },
            }
        )
        self.assertEqual(parsed["video_id"], "9000000000000000001")
        self.assertEqual(parsed["title"], "上海一日游")
        self.assertEqual(parsed["duration_seconds"], 140.667)

    def test_capture_prefers_high_resolution_h264_source(self):
        selected = _best_media_source(
            {
                "width": 720,
                "height": 1280,
                "bit_rate": [
                    {
                        "bit_rate": 900_000,
                        "gear_name": "720p",
                        "play_addr": {
                            "width": 720,
                            "height": 1280,
                            "url_list": ["https://v26-web.douyinvod.com/720.mp4"],
                        },
                    },
                    {
                        "bit_rate": 3_200_000,
                        "gear_name": "1080p",
                        "is_h265": True,
                        "play_addr": {
                            "width": 1080,
                            "height": 1920,
                            "url_list": ["https://v26-web.douyinvod.com/1080-hevc.mp4"],
                        },
                        "play_addr_h264": {
                            "width": 1080,
                            "height": 1920,
                            "url_list": ["https://v26-web.douyinvod.com/1080-h264.mp4"],
                        },
                    },
                ],
            }
        )
        self.assertEqual(selected["url"], "https://v26-web.douyinvod.com/1080-h264.mp4")
        self.assertEqual((selected["width"], selected["height"]), (1080, 1920))
        self.assertEqual(selected["bitrate"], 3_200_000)

    def test_capture_prefers_higher_bitrate_before_codec_compatibility(self):
        selected = _best_media_source(
            {
                "width": 1080,
                "height": 1920,
                "bit_rate": [
                    {
                        "bit_rate": 3_000_000,
                        "gear_name": "1080p-avc",
                        "play_addr_h264": {
                            "width": 1080,
                            "height": 1920,
                            "url_list": ["https://v26-web.douyinvod.com/avc.mp4"],
                        },
                    },
                    {
                        "bit_rate": 5_000_000,
                        "gear_name": "1080p-hevc",
                        "is_h265": True,
                        "play_addr_bytevc1": {
                            "width": 1080,
                            "height": 1920,
                            "data_size": 50_000_000,
                            "url_list": ["https://v26-web.douyinvod.com/hevc.mp4"],
                        },
                    },
                ],
            }
        )
        self.assertEqual(selected["url"], "https://v26-web.douyinvod.com/hevc.mp4")
        self.assertEqual(selected["codec"], "h265")

    def test_capture_discovers_original_top_level_address(self):
        selected = _best_media_source(
            {
                "width": 1080,
                "height": 1920,
                "original_play_addr": {
                    "data_size": 80_000_000,
                    "url_list": ["https://douyinvod.com/original.mp4"],
                },
                "download_addr": {
                    "data_size": 20_000_000,
                    "url_list": ["https://douyinvod.com/download.mp4"],
                },
            }
        )
        self.assertEqual(selected["url"], "https://douyinvod.com/original.mp4")
        self.assertEqual(selected["data_size"], 80_000_000)

    def test_render_quality_profiles_reduce_recompression_loss(self):
        self.assertEqual(_quality_profile("standard")["crf"], "21")
        self.assertEqual(_quality_profile("high")["crf"], "14")
        self.assertEqual(_quality_profile("ultra")["crf"], "12")
        self.assertEqual(_quality_profile("ultra")["audio_bitrate"], "320k")

    def test_timed_subtitles_follow_source_speech_timeline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "timed.srt"
            _timed_segments_srt(
                [
                    {"start": 1.0, "end": 2.5, "text_en": "Welcome to Shanghai."},
                    {"start": 3.0, "end": 4.0, "text_en": "Take Metro Line 2."},
                ],
                1.5,
                10.0,
                output,
            )
            rendered = output.read_text(encoding="utf-8")
            self.assertIn("00:00:01,500 --> 00:00:03,750", rendered)
            self.assertIn("Welcome to Shanghai.", rendered)

    def test_gpu_encoder_profile_uses_quality_mode(self):
        profile = _quality_profile("high")
        self.assertIn("h264_nvenc", _video_codec_args("h264_nvenc", profile))
        self.assertIn("15", _video_codec_args("h264_nvenc", profile))
        self.assertIn("libx264", _video_codec_args("libx264", profile))

    def test_tts_word_boundaries_make_voice_aligned_subtitles(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "voice.srt"
            _word_boundaries_srt(
                [
                    {"offset": 0, "duration": 4_000_000, "text": "Welcome"},
                    {"offset": 5_000_000, "duration": 3_000_000, "text": "to"},
                    {"offset": 9_000_000, "duration": 7_000_000, "text": "Shanghai."},
                    {"offset": 20_000_000, "duration": 5_000_000, "text": "Explore"},
                ],
                output,
            )
            rendered = output.read_text(encoding="utf-8")
            self.assertIn("Welcome to Shanghai.", rendered)
            self.assertIn("00:00:00,000 --> 00:00:01,600", rendered)
            self.assertIn("Explore", rendered)

    @patch("douyin_translate_app.speech_pipeline.speech_pipeline_health", return_value={"configured": True})
    def test_empty_speech_cache_does_not_substitute_caption(self, _health: Mock):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            item = DouyinItem(
                video_id="silent-video",
                video_path=str(output_dir / "silent.mp4"),
                source_fingerprint="silent-fingerprint",
            )
            (output_dir / "asr_segments_zh.json").write_text(
                json.dumps(
                    {
                        "source_fingerprint": item.source_fingerprint,
                        "requested_model": "auto",
                        "model": "small",
                        "device": "cpu",
                        "speech_detected": False,
                        "segments": [],
                    }
                ),
                encoding="utf-8",
            )
            result = prepare_timed_translation(
                item,
                output_dir=output_dir,
                model="auto",
                voice_rate=1.12,
            )
            self.assertFalse(result["fallback_to_caption"])
            self.assertFalse(result["speech_detected"])
            self.assertEqual(result["segments"], [])

    @patch("douyin_translate_app.speech_pipeline._media_has_audio", return_value=False)
    @patch("douyin_translate_app.speech_pipeline.speech_pipeline_health", return_value={"configured": True})
    @patch("douyin_translate_app.speech_pipeline._run_stage")
    def test_video_without_audio_skips_whisper(self, run_stage: Mock, _health: Mock, _has_audio: Mock):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            source = output_dir / "video-only.mp4"
            source.write_bytes(b"fixture")
            item = DouyinItem(
                video_id="9000000000000000002",
                video_path=str(source),
                source_fingerprint="video-only-fingerprint",
            )
            result = prepare_timed_translation(item, output_dir=output_dir)
            self.assertFalse(result["speech_detected"])
            self.assertEqual(result["segments"], [])
            payload = json.loads((output_dir / "asr_segments_zh.json").read_text(encoding="utf-8"))
            self.assertTrue(payload["no_audio_stream"])
            run_stage.assert_not_called()

    def test_dub_worker_progress_protocol_and_ffmpeg_time(self):
        parsed = _parse_worker_progress(
            'DUB_PROGRESS={"progress":55,"message":"正在编码高清画面"}'
        )
        self.assertEqual(parsed, (55, "正在编码高清画面"))
        self.assertAlmostEqual(_ffmpeg_progress_seconds("out_time_us=12500000"), 12.5)
        self.assertAlmostEqual(_ffmpeg_progress_seconds("out_time=00:00:09.250000"), 9.25)

    def test_normalizes_edge_browser_capture_state(self):
        parsed = _browser_state_metadata(
            "9000000000000000003",
            {
                "title": "暑假一定要来上海 #上海旅游 - 抖音",
                "description": "暑假一定要来上海 - 卡老师于20260712发布在抖音",
                "videoCurrentSrc": "https://v26-web.douyinvod.com/path/video.mp4",
                "duration": 42.125,
                "videoWidth": 1080,
                "videoHeight": 1920,
            },
        )
        self.assertEqual(parsed["video_id"], "9000000000000000003")
        self.assertEqual(parsed["title"], "暑假一定要来上海 #上海旅游")
        self.assertEqual(parsed["author_name"], "卡老师")
        self.assertEqual(parsed["duration_seconds"], 42.125)
        self.assertEqual(parsed["media_urls"], ["https://v26-web.douyinvod.com/path/video.mp4"])

    @patch("douyin_translate_app.douyin_capture.subprocess.run")
    def test_download_probe_rejects_audio_only_mp4(self, run: Mock):
        run.return_value = Mock(
            stderr=(
                "Duration: 00:00:42.00, start: 0.000000, bitrate: 64 kb/s\n"
                "Stream #0:0: Audio: aac, 44100 Hz, stereo, fltp"
            ),
            stdout="",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir) / "audio-only.mp4"
            media.write_bytes(b"x" * 2048)
            probe = _probe_downloaded_video(media, ffmpeg="ffmpeg")
        self.assertFalse(probe["has_video"])
        self.assertTrue(probe["has_audio"])

    @patch("douyin_translate_app.douyin_capture._probe_downloaded_video")
    @patch("douyin_translate_app.douyin_capture._download_video")
    def test_validated_download_promotes_only_video_candidate(self, download: Mock, probe: Mock):
        def write_candidate(_session, _url, destination, *, workers):
            destination.write_bytes(b"video" * 1024)
            return destination.stat().st_size

        download.side_effect = write_candidate
        probe.return_value = {"has_video": True, "has_audio": True, "width": 1080, "height": 1920, "duration": 42.0}
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "final.mp4"
            downloaded, media, selected = _download_validated_video(
                Mock(), ["https://v.example.test/video.mp4"], destination, workers=4
            )
            self.assertTrue(destination.exists())
        self.assertGreater(downloaded, 1024)
        self.assertTrue(media["has_video"])
        self.assertEqual(selected, "https://v.example.test/video.mp4")

    @patch("douyin_translate_app.douyin_capture.subprocess.run")
    def test_download_probe_accepts_real_video_stream(self, run: Mock):
        run.return_value = Mock(
            stderr=(
                "Duration: 00:00:42.00, start: 0.000000, bitrate: 2800 kb/s\n"
                "Stream #0:0: Video: h264, yuv420p, 1080x1920, 30 fps\n"
                "Stream #0:1: Audio: aac, 44100 Hz, stereo, fltp"
            ),
            stdout="",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir) / "video.mp4"
            media.write_bytes(b"x" * 2048)
            probe = _probe_downloaded_video(media, ffmpeg="ffmpeg")
        self.assertTrue(probe["has_video"])
        self.assertTrue(probe["has_audio"])
        self.assertEqual((probe["width"], probe["height"]), (1080, 1920))

    def test_discovers_legacy_agent_reach_artifacts_and_persists_translation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video_id = "9000000000000000004"
            (root / f"script_{video_id}.md").write_text(
                "# 中文标题\n\n- 原链接：https://v.douyin.com/demo/\n\n"
                "## 整理稿\n\n校正后的中文口播。\n\n"
                "## 原始转写\n\n原始中文口播。\n",
                encoding="utf-8",
            )
            (root / f"douyin_video_{video_id}.mp4").write_bytes(b"demo")

            items = discover_douyin_items(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].caption_zh, "中文标题")
            self.assertEqual(items[0].transcript_zh, "校正后的中文口播。")
            self.assertTrue(items[0].video_path.endswith(".mp4"))

            save_translation(
                items[0],
                {
                    "caption_en": "English title",
                    "transcript_en": "English narration.",
                    "hashtags": ["Education", "#School"],
                },
                root=root,
            )
            refreshed = discover_douyin_items(root)[0]
            self.assertTrue(refreshed.translated)
            self.assertEqual(refreshed.translation["hashtags"], ["#Education", "#School"])

            output_video = root / "translations" / video_id / "video_en_dubbed.mp4"
            output_video.write_bytes(b"rendered-video")
            manifest = {
                "status": "complete",
                "video_id": video_id,
                "source_fingerprint": refreshed.source_fingerprint,
                "output_video": str(output_video),
                "voice_name": "en-US-AriaNeural-Female",
                "voice_rate": 1.12,
            }
            (output_video.parent / "dub_manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            dubbed = discover_douyin_items(root)[0]
            self.assertTrue(dubbed.dubbed)
            self.assertEqual(dubbed.dubbed_video_path, str(output_video.resolve()))

    def test_discovers_canonical_info_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            artifact = root / "douyin" / "9000000000000000005"
            artifact.mkdir(parents=True)
            (artifact / "info.json").write_text(
                json.dumps(
                    {
                        "platform": "douyin",
                        "post_id": "9000000000000000005",
                        "title": "作品标题",
                        "source_url": "https://v.douyin.com/demo/",
                        "transcript": {"text": "识别文本"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            item = discover_douyin_items(root)[0]
            self.assertEqual(item.caption_zh, "作品标题")
            self.assertEqual(item.transcript_zh, "识别文本")

    def test_deletes_captured_video_and_generated_artifacts_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video_id = "9000000000000000006"
            other_id = "9000000000000000004"
            capture = root / "captures" / video_id
            capture.mkdir(parents=True)
            video = root / f"douyin_video_{video_id}.mp4"
            video.write_bytes(b"source-video")
            (capture / "info.json").write_text(
                json.dumps(
                    {
                        "platform": "douyin",
                        "post_id": video_id,
                        "title": "待删除视频",
                        "media": {"local_video_path": str(video)},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (capture / "script.md").write_text("# 待删除视频", encoding="utf-8")
            (capture / "cover.jpg").write_bytes(b"cover")
            (root / f"douyin_video_{video_id}_contact.jpg").write_bytes(b"contact")
            translation = root / "translations" / video_id
            translation.mkdir(parents=True)
            (translation / "translation.json").write_text("{}", encoding="utf-8")
            (translation / "video_en_dubbed.mp4").write_bytes(b"dubbed")
            other = root / f"douyin_video_{other_id}.mp4"
            other.write_bytes(b"keep-me")

            result = delete_douyin_item(video_id, root=root)

            self.assertIsNotNone(result)
            self.assertGreaterEqual(result["deleted_files"], 6)
            self.assertGreater(result["freed_bytes"], 0)
            self.assertFalse(capture.exists())
            self.assertFalse(video.exists())
            self.assertFalse(translation.exists())
            self.assertFalse((root / f"douyin_video_{video_id}_contact.jpg").exists())
            self.assertTrue(other.exists())
            self.assertIsNone(delete_douyin_item(video_id, root=root))

    def test_delete_never_removes_media_outside_library(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            root = base / "library"
            video_id = "9000000000000000006"
            capture = root / "captures" / video_id
            capture.mkdir(parents=True)
            external_video = base / f"douyin_video_{video_id}.mp4"
            external_video.write_bytes(b"outside-library")
            (capture / "info.json").write_text(
                json.dumps(
                    {
                        "platform": "douyin",
                        "post_id": video_id,
                        "title": "外部路径测试",
                        "media": {"local_video_path": str(external_video)},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            result = delete_douyin_item(video_id, root=root)

            self.assertIsNotNone(result)
            self.assertFalse(capture.exists())
            self.assertTrue(external_video.exists())


class TranslationParsingTests(unittest.TestCase):
    def test_parses_fenced_json(self):
        parsed = parse_json_response(
            '```json\n{"caption_en":"Hello","transcript_en":"World","hashtags":["#Demo"]}\n```'
        )
        self.assertEqual(parsed["caption_en"], "Hello")

    def test_normalizes_xiaoshan_and_moves_inline_hashtags(self):
        caption, transcript, hashtags = normalize_translation(
            caption_en="Shaoxing's top high schools are getting ready #BackToSchool",
            transcript_en="Families in Shaoxing are shopping, not Shanghai.",
            hashtags=["#ShaoxingParents", "#ShanghaiEducation", "#School"],
            source_zh="萧山家长正在准备开学。",
        )
        self.assertEqual(caption, "Xiaoshan's high schools are getting ready")
        self.assertEqual(transcript, "Families in Xiaoshan are shopping, not Hangzhou.")
        self.assertEqual(
            hashtags,
            ["#BackToSchool", "#XiaoshanParents", "#HangzhouEducation", "#School"],
        )

    def test_srt_normalizer_merges_number_abbreviation_and_splits_long_cue(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "demo.srt"
            path.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nAt Xiaoshan No.\n\n"
                "2\n00:00:01,000 --> 00:00:05,000\n2 High School classes 11–12 one two three four five six seven eight nine ten.\n",
                encoding="utf-8",
            )
            _normalize_srt_for_short_video(path, max_words=6)
            output = path.read_text(encoding="utf-8")
            self.assertIn("At Xiaoshan No. 2 High School", output)
            self.assertNotIn("At Xiaoshan No.\n\n", output)
            self.assertIn("11‑12", output)
        self.assertGreaterEqual(output.count("-->"), 3)


class DouyinDiscoveryTests(unittest.TestCase):
    def test_extracts_candidates_from_nested_search_json(self):
        candidates = extract_search_response_candidates(
            {
                "data": [
                    {
                        "aweme_info": {
                            "aweme_id": "9000000000000000004",
                            "desc": "上海旅游外滩路线",
                            "statistics": {"digg_count": 128000, "collect_count": 3900},
                        }
                    },
                    {"item_id": "9000000000000000004", "title": "重复作品"},
                ]
            },
            keyword="上海旅游",
            start_order=20,
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["source_order"], 20)
        self.assertIn("128000", candidates[0]["text"])
        self.assertTrue(candidates[0]["url"].endswith("9000000000000000004"))

    def test_crawler_settings_are_deduplicated_and_bounded(self):
        settings = normalize_crawler_settings(
            {
                "enabled": True,
                "keywords": "#上海旅游，上海旅游\n上海Citywalk",
                "interval_minutes": 1,
                "max_items_per_run": 999,
                "capture_workers": 99,
                "translate_workers": 0,
                "ranking": "unknown",
            }
        )
        self.assertEqual(settings.keywords, ("上海旅游", "上海Citywalk"))
        self.assertEqual(settings.interval_minutes, 1)
        self.assertEqual(settings.max_items_per_run, 30)
        self.assertEqual(settings.capture_workers, 3)
        self.assertEqual(settings.translate_workers, 1)
        self.assertEqual(settings.ranking, "balanced")

    def test_candidate_ranking_deduplicates_and_excludes_existing_ids(self):
        candidates = rank_candidates(
            [
                {
                    "url": "https://www.douyin.com/video/9000000000000000006",
                    "keyword": "上海旅游",
                    "text": "上海旅游攻略 外滩 陆家嘴 12.8万",
                    "source_order": 4,
                },
                {
                    "url": "https://www.douyin.com/video/9000000000000000006?from=search",
                    "keyword": "上海旅游",
                    "text": "上海旅游",
                    "source_order": 9,
                },
                {
                    "url": "https://www.douyin.com/video/9000000000000000004",
                    "keyword": "上海Citywalk",
                    "text": "上海 Citywalk 南京路 2300",
                    "source_order": 1,
                },
            ],
            ranking="balanced",
            excluded_ids={"9000000000000000004"},
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].video_id, "9000000000000000006")
        self.assertGreater(candidates[0].popularity, 100_000)

    def test_popular_strategy_rewards_engagement(self):
        low, _ = score_candidate(
            keyword="上海旅游", text="上海旅游攻略 20", source_order=0, ranking="popular"
        )
        high, _ = score_candidate(
            keyword="上海旅游", text="上海旅游攻略 18.6万", source_order=20, ranking="popular"
        )
        self.assertGreater(high, low)


class TikTokClientTests(unittest.TestCase):
    def test_desktop_oauth_uses_tiktok_hex_pkce(self):
        config = TikTokConfig(
            client_key="client-key",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8765/api/tiktok/oauth/callback",
            scopes="user.info.basic,video.publish",
            oauth_mode="DESKTOP",
        )
        verifier = generate_pkce_verifier()
        self.assertRegex(verifier, re.compile(r"^[A-Za-z0-9._~-]{43,128}$"))
        url = authorization_url(config, "csrf-state", code_verifier=verifier)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn(f"code_challenge={pkce_challenge(verifier)}", url)

    @patch("douyin_translate_app.tiktok_client.save_tokens")
    @patch("douyin_translate_app.tiktok_client.requests.post")
    def test_desktop_token_exchange_sends_pkce_verifier(self, post: Mock, save: Mock):
        config = TikTokConfig(
            client_key="client-key",
            client_secret="client-secret",
            redirect_uri="http://127.0.0.1:8765/api/tiktok/oauth/callback",
            scopes="user.info.basic,video.publish",
            oauth_mode="DESKTOP",
        )
        response = Mock(status_code=200)
        response.json.return_value = {
            "access_token": "token",
            "refresh_token": "refresh",
            "expires_in": 86400,
            "refresh_expires_in": 31536000,
        }
        post.return_value = response
        exchange_code(config, "auth-code", code_verifier="v" * 64)
        self.assertEqual(post.call_args.kwargs["data"]["code_verifier"], "v" * 64)
        save.assert_called_once()

    def test_chunk_plan_uses_whole_upload_for_small_files(self):
        self.assertEqual(chunk_plan(4_194_304), (4_194_304, 1))
        self.assertEqual(chunk_plan(15_000_000), (15_000_000, 1))

    def test_chunk_plan_splits_medium_files_for_reliable_upload(self):
        self.assertEqual(chunk_plan(44_296_875), (10_000_000, 4))
        self.assertEqual(chunk_plan(50_000_123), (10_000_000, 5))

    def test_chunk_plan_merges_trailing_bytes_into_last_chunk(self):
        self.assertEqual(chunk_plan(65_000_001), (10_000_000, 6))

    @patch("douyin_translate_app.tiktok_client.time.sleep")
    @patch("douyin_translate_app.tiktok_client.requests.put")
    def test_upload_retries_a_temporary_network_timeout(self, put: Mock, sleep: Mock):
        success = Mock(status_code=201)
        put.side_effect = [Timeout("write timed out"), success]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "video.mp4"
            path.write_bytes(b"demo")
            upload_video("https://upload.example/video", path, chunk_size=4, total_chunk_count=1)
        self.assertEqual(put.call_count, 2)
        sleep.assert_called_once()

    def test_utf16_caption_length_counts_emoji_as_two_units(self):
        self.assertEqual(utf16_length("A😀B"), 4)

    def test_signed_media_signature_is_stable_and_expiry_bound(self):
        first = _tiktok_media_signature("video-123", 2_000_000_000, "secret")
        second = _tiktok_media_signature("video-123", 2_000_000_000, "secret")
        changed = _tiktok_media_signature("video-123", 2_000_000_001, "secret")
        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)
        variant = _tiktok_media_signature("video-123", 2_000_000_000, "secret", "tiktok_bgm_a.mp4")
        self.assertNotEqual(first, variant)
        self.assertEqual(len(first), 64)

    @patch("douyin_translate_app.tiktok_client.requests.post")
    def test_pull_from_url_initialization_uses_server_media_url(self, post: Mock):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "data": {"publish_id": "v_pub_url~123"},
            "error": {"code": "ok", "message": "", "log_id": "log"},
        }
        post.return_value = response

        result = initialize_direct_post_from_url(
            "access-token",
            video_url="https://example.com/tiktok-media/video.mp4?signature=abc",
            title="Original creator video",
            privacy_level="SELF_ONLY",
            disable_comment=True,
            disable_duet=True,
            disable_stitch=True,
            brand_content_toggle=False,
            brand_organic_toggle=False,
            is_aigc=True,
        )

        self.assertEqual(result["publish_id"], "v_pub_url~123")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["source_info"]["source"], "PULL_FROM_URL")
        self.assertTrue(payload["source_info"]["video_url"].startswith("https://"))
        self.assertEqual(payload["post_info"]["privacy_level"], "SELF_ONLY")


if __name__ == "__main__":
    unittest.main()
