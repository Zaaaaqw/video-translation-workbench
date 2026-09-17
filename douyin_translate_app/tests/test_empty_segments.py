import unittest
from unittest.mock import patch
from douyin_translate_app.translate_asr_segments import _valid_segments, _translate_batch_validated

class EmptySegmentTests(unittest.TestCase):
    def test_invalid_payloads(self):
        for value in (None, [], {"segments":None}, {"segments":{}}):
            self.assertEqual(_valid_segments(value,{0}),{})

    def test_empty_and_wrong_type_english(self):
        for value in (None, "", "  ", [], {}, "null", "中文", "..."):
            self.assertEqual(_valid_segments({"segments":[{"index":0,"text_en":value}]},{0}),{})

    def test_duplicate_and_foreign_indexes(self):
        result=_valid_segments({"segments":[{"index":0,"text_en":"One"},{"index":0,"text_en":"Two"},{"index":9,"text_en":"Other"},{"index":"1","text_en":" Yes "}]},{0,1})
        self.assertEqual(result,{1:{"index":"1","text_en":"Yes"}})

    @patch('douyin_translate_app.translate_asr_segments.time.sleep')
    def test_only_failed_segment_retried(self,sleep):
        batch=[{"index":0},{"index":1}]
        responses=[{"segments":[{"index":0,"text_en":"Keep me"},{"index":1,"text_en":""}]},{"segments":[{"index":1,"text_en":"Repaired"}]}]
        with patch('douyin_translate_app.translate_asr_segments._request_batch',side_effect=responses) as request:
            result=_translate_batch_validated(None,'',batch)
        self.assertEqual(result[0]['text_en'],'Keep me')
        self.assertEqual(result[1]['text_en'],'Repaired')
        self.assertEqual(request.call_args_list[1].args[2],[{"index":1}])

    @patch('douyin_translate_app.translate_asr_segments.time.sleep')
    def test_persistent_empty_fails_clearly_and_bounded(self,sleep):
        with patch('douyin_translate_app.translate_asr_segments._request_batch',return_value={}) as request:
            with self.assertRaisesRegex(RuntimeError,'中文口播识别缓存已保留'):
                _translate_batch_validated(None,'',[{"index":0}])
        self.assertEqual(request.call_count,3)

    @patch('douyin_translate_app.translate_asr_segments.time.sleep')
    def test_transport_failure_retries(self,sleep):
        with patch('douyin_translate_app.translate_asr_segments._request_batch',side_effect=[RuntimeError('network'),{"segments":[{"index":0,"text_en":"Recovered"}]}]):
            result=_translate_batch_validated(None,'',[{"index":0}])
        self.assertEqual(result[0]['text_en'],'Recovered')
