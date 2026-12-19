"""超时降级返回 MinerU 结果的回归测试。

运行：python tests/test_timeout_fallback.py -v
"""
import asyncio
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from interface import interface1, interface2
from utils.jsonchangefunction import convert_json_format

MINERU_JSON = {
    "output": [
        {
            "type": "text",
            "page_idx": 0,
            "lines": [{"spans": [{"type": "text", "content": "hello"}]}],
        }
    ]
}


class DummyClient:
    def close(self):
        pass


class DummyAsyncClient:
    async def close(self):
        pass


def make_cfg(timeout):
    return {
        "output_path": "/tmp/timeout_fallback/out",
        "output_path_temp": "/tmp/timeout_fallback/temp",
        "image_process_nums": 1,
        "table_process_nums": 1,
        "task_timeout_seconds": timeout,
        "title_process": {"extract_mode": "json_only", "precision_profile": "balanced"},
        "title_model": {},
        "image_model": {},
        "table_model": {},
        "red_title_model": {},
        "MinIO": {"IP": "", "ACCESS_KEY": "", "SECRET_KEY": "", "BUCKET_NAME": ""},
    }


def patch_pipeline(stack, module, mineru_mock, title_mock, image_mock):
    patches = [
        patch.object(module, "mineru_layout", mineru_mock),
        patch.object(module, "create_client", lambda *a, **k: DummyClient()),
        patch.object(module, "create_async_client", lambda *a, **k: DummyAsyncClient()),
        patch.object(module, "get_model_name", lambda *a, **k: "m"),
        patch.object(module, "title_process", title_mock),
        patch.object(module, "add_image_info", image_mock),
        patch.object(module, "add_table_info", AsyncMock(return_value=(MINERU_JSON, "", 0))),
        patch.object(module, "store_images", lambda *a, **k: None),
        patch.object(module, "changeImagesPath", lambda data, *a, **k: data),
    ]
    for p in patches:
        stack.enter_context(p)


class TimeoutFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def call_interface1(self, timeout, mineru_delay, image_delay):
        async def fake_mineru(*args, **kwargs):
            await asyncio.sleep(mineru_delay)
            return MINERU_JSON

        async def image(*args, **kwargs):
            await asyncio.sleep(image_delay)
            return MINERU_JSON, "", 0

        title_mock = Mock(return_value=(MINERU_JSON, ""))
        with ExitStack() as stack:
            patch_pipeline(stack, interface1, fake_mineru, title_mock, image)
            result, _ = await interface1.interface1_json(
                "/tmp/timeout_fallback.pdf", True, False,
                False, False, False, False, False, False,
                make_cfg(timeout), "req",
            )
        return result, title_mock

    async def test_mineru_over_timeout_skips_all_llm_stages(self):
        result, title_mock = await self.call_interface1(timeout=0.05, mineru_delay=0.15, image_delay=0)

        self.assertEqual(title_mock.call_count, 0)
        self.assertEqual(result["partitions"], convert_json_format(MINERU_JSON))
        self.assertEqual(result["status_message"], "PARTIAL_SUCCESS: 处理超时，返回 MinerU 解析结果")

    async def test_post_mineru_timeout_returns_snapshot(self):
        result, title_mock = await self.call_interface1(timeout=0.2, mineru_delay=0, image_delay=10)

        self.assertGreaterEqual(title_mock.call_count, 1)
        self.assertEqual(result["partitions"], convert_json_format(MINERU_JSON))
        self.assertEqual(result["status_message"], "PARTIAL_SUCCESS: 文件图表过多，返回 MinerU 解析结果")

    async def test_title_stage_timeout_reports_file_too_large(self):
        async def fake_mineru(*args, **kwargs):
            return MINERU_JSON

        def slow_title(*args, **kwargs):
            time.sleep(0.5)
            return MINERU_JSON, ""

        async def fast_image(*args, **kwargs):
            return MINERU_JSON, "", 0

        with ExitStack() as stack:
            patch_pipeline(stack, interface1, fake_mineru, slow_title, fast_image)
            result, _ = await interface1.interface1_json(
                "/tmp/timeout_fallback.pdf", True, False,
                False, False, False, False, False, False,
                make_cfg(0.1), "req",
            )

        self.assertEqual(result["status_message"], "PARTIAL_SUCCESS: 文件太大，返回 MinerU 解析结果")

    async def test_llm_error_is_reported(self):
        async def fake_mineru(*args, **kwargs):
            return MINERU_JSON

        async def fast_image(*args, **kwargs):
            return MINERU_JSON, "", 0

        title_mock = Mock(side_effect=RuntimeError("model down"))
        with ExitStack() as stack:
            patch_pipeline(stack, interface1, fake_mineru, title_mock, fast_image)
            result, _ = await interface1.interface1_json(
                "/tmp/timeout_fallback.pdf", True, False,
                False, False, False, False, False, False,
                make_cfg(5), "req",
            )

        self.assertEqual(
            result["status_message"],
            "PARTIAL_SUCCESS: 大模型调用失败，结果已按原格式返回: 标题层级分析异常: model down",
        )

    async def test_normal_path_returns_llm_result(self):
        async def fake_mineru(*args, **kwargs):
            return MINERU_JSON

        async def fast_image(*args, **kwargs):
            return MINERU_JSON, "", 0

        title_mock = Mock(return_value=(MINERU_JSON, ""))
        with ExitStack() as stack:
            patch_pipeline(stack, interface1, fake_mineru, title_mock, fast_image)
            result, _ = await interface1.interface1_json(
                "/tmp/timeout_fallback.pdf", True, False,
                False, False, False, False, False, False,
                make_cfg(5), "req",
            )

        self.assertEqual(title_mock.call_count, 1)
        self.assertFalse(result["status_message"].startswith("PARTIAL_SUCCESS"))
        self.assertEqual(result["partitions"], convert_json_format(MINERU_JSON))

    async def test_interface2_returns_raw_mineru_json_when_over_timeout(self):
        async def fake_mineru(*args, **kwargs):
            await asyncio.sleep(0.15)
            return MINERU_JSON

        async def slow_image(*args, **kwargs):
            await asyncio.sleep(10)
            return MINERU_JSON, "", 0

        title_mock = Mock(return_value=(MINERU_JSON, ""))
        with ExitStack() as stack:
            patch_pipeline(stack, interface2, fake_mineru, title_mock, slow_image)
            result, _ = await interface2.interface2_json(
                "/tmp/timeout_fallback.pdf", True, False,
                False, False, False, False, False, False,
                make_cfg(0.05), "req",
            )

        self.assertEqual(title_mock.call_count, 0)
        self.assertEqual(result["partitions"], MINERU_JSON)
        self.assertEqual(result["status_message"], "PARTIAL_SUCCESS: 处理超时，返回 MinerU 解析结果")


if __name__ == "__main__":
    unittest.main()
