import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from douyin_translate_app.content_store import DouyinItem, save_translation, _file_version
from douyin_translate_app.spoken_translation import translate_spoken_item, spoken_cache_current
from douyin_translate_app.douyin_capture import _ranked_media_sources, _download_validated_video
from douyin_translate_app.speech_pipeline import _cache_matches
import json

class FocusedWorkflowTests(unittest.TestCase):
    def test_spoken_content_is_not_share_caption(self):
        item=DouyinItem(video_id="123", video_path="movie.mp4", caption_zh="分享副标题", transcript_zh="旧分享文字", translation={"caption_en":"Keep this subtitle", "transcript_en":"Old incorrect text"})
        with patch('douyin_translate_app.spoken_translation.prepare_timed_translation',return_value={"segments":[{"text_zh":"视频中说的话", "text_en":"Words actually spoken"}]}), patch('douyin_translate_app.spoken_translation.translate_item') as caption:
            result=translate_spoken_item(item)
        self.assertEqual(result['transcript_en'],'Words actually spoken')
        self.assertEqual(result['caption_en'],'Keep this subtitle')
        self.assertEqual(result['transcript_source'],'video_speech')
        caption.assert_not_called()

    def test_no_speech_never_uses_share_caption(self):
        item=DouyinItem(video_id="123", video_path="silent.mp4", caption_zh="别用这个冒充口播")
        with patch('douyin_translate_app.spoken_translation.prepare_timed_translation',return_value={"segments":[]}), patch('douyin_translate_app.spoken_translation.translate_item') as caption:
            with self.assertRaisesRegex(ValueError,"未检测到清晰口播"):
                translate_spoken_item(item)
        caption.assert_not_called()

    def test_source_type_survives_save(self):
        with TemporaryDirectory() as root:
            item=DouyinItem(video_id="123",caption_zh="副标题")
            path=save_translation(item,{"caption_en":"Caption","transcript_en":"Speech", "transcript_source":"video_speech", "speech_media_version":"v2"},root=Path(root))
            payload=json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(payload['transcript_source'],'video_speech')
            self.assertEqual(payload['speech_media_version'],'v2')

    def test_ranking_uses_each_stream_dimensions_and_keeps_backups(self):
        video={"width":1080,"height":1920,"bit_rate":[
            {"width":576,"height":1024,"bit_rate":8000000,"play_addr":{"url_list":["https://v1.douyinvod.com/low.mp4"]}},
            {"width":1080,"height":1920,"bit_rate":2800000,"play_addr":{"url_list":["https://v1.douyinvod.com/high.mp4","https://v2.douyinvod.com/high.mp4"]}}]}
        ranked=_ranked_media_sources(video)
        self.assertEqual(len(ranked),3)
        self.assertIn('high.mp4',ranked[0]['url'])
        self.assertEqual(ranked[-1]['width'],576)

    def test_low_resolution_does_not_overwrite_better_local_video(self):
        with TemporaryDirectory() as root:
            dest=Path(root)/'video.mp4';dest.write_bytes(b'old high quality')
            def download(session,url,path,workers):path.write_bytes(b'low quality');return 11
            def probe(path):return {'has_video':True,'width':1080 if path==dest else 576,'height':1920 if path==dest else 1024}
            with patch('douyin_translate_app.douyin_capture._download_video',side_effect=download),patch('douyin_translate_app.douyin_capture._probe_downloaded_video',side_effect=probe):
                _,info,_=_download_validated_video(Mock(),['url'],dest,workers=1)
            self.assertEqual(dest.read_bytes(),b'old high quality')
            self.assertTrue(info['kept_existing'])

    def test_changed_source_invalidates_speech_cache(self):
        with TemporaryDirectory() as root:
            p=Path(root)/'video.mp4';p.write_bytes(b'a')
            item=DouyinItem(video_id='123',video_path=str(p),source_fingerprint='caption')
            cache={'source_fingerprint':'caption','asr_model_requested':'auto','voice_rate':1.12,'segments':[{}],'source_media_version':_file_version(str(p))}
            self.assertTrue(_cache_matches(cache,item,'auto',1.12))
            p.write_bytes(b'changed video')
            self.assertFalse(_cache_matches(cache,item,'auto',1.12))

    def test_settings_folded_and_caption_retained(self):
        html=(Path(__file__).parents[1]/'templates'/'index.html').read_text(encoding='utf-8')
        self.assertEqual(html.count('<details class="settings-group">'),3)
        self.assertIn('视频内口播 · 中文',html)
        self.assertIn('发布副标题与话题',html)
        self.assertIn('v.videoWidth',html)

    def test_selected_model_and_retranslation_reach_pipeline(self):
        item=DouyinItem(video_id="123",video_path="movie.mp4",translation={"caption_en":"Caption"})
        with patch('douyin_translate_app.spoken_translation.prepare_timed_translation',return_value={"segments":[{"text_zh":"原话","text_en":"Spoken words"}]}) as pipeline:
            result=translate_spoken_item(item,model="medium",force=True)
        self.assertEqual(pipeline.call_args.kwargs['model'],'medium')
        self.assertTrue(pipeline.call_args.kwargs['refresh_translation'])
        self.assertFalse(pipeline.call_args.kwargs['force'])
        self.assertEqual(result['asr_model_requested'],'medium')

    def test_spoken_cache_does_not_ignore_model_change(self):
        item=DouyinItem(video_id="123",video_path="missing.mp4",translation={"transcript_source":"video_speech","speech_media_version":"","speech_transcript_en":"Speech","asr_model_requested":"small"})
        self.assertTrue(spoken_cache_current(item,'small'))
        self.assertFalse(spoken_cache_current(item,'medium'))

    def test_model_selection_reaches_background_job(self):
        from douyin_translate_app.app import BatchTranslateRequest, create_translation_job
        with patch('douyin_translate_app.app._start_translation_job',return_value={"job_id":"test"}) as start:
            create_translation_job(BatchTranslateRequest(video_ids=['123'],asr_model='medium'))
        self.assertEqual(start.call_args.kwargs['asr_model'],'medium')

    def test_invalid_model_is_rejected(self):
        from pydantic import ValidationError
        from douyin_translate_app.app import TranslateRequest
        with self.assertRaises(ValidationError):
            TranslateRequest(asr_model='unknown')
