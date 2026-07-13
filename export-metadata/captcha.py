# 导出元数据时，会弹出文字点选验证码

import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from random import uniform

import httpx
from loguru import logger
from playwright.sync_api import Download, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

CONFIG_PATH = Path("./config.toml")
BASE_URL = "http://api.jfbym.com/api/YmServer/customApi"
VERIFY_API_URL_PREFIX = "https://kns.cnki.net/verify-api/get"


class CaptchaRetryError(RuntimeError):
    """Raised when export captcha solving fails too many times."""


def get_token_from_config(config_path: Path | str) -> str:
    """Read the captcha service token from the project config file."""
    with open(config_path, "rb") as f:
        config = tomllib.load(f)
    return config["yunma_token"]


def solve_chinese_captcha(base64_img: str, target_chars: list[str]) -> dict[str, tuple[float, float]]:
    """用于识别知网批量导出时的文字点选验证码，使用 云码 平台提供的付费 API。

    Args:
        base64_img (str): 验证码图片的 base64 编码字符串
        target_chars (list[str]): 目标字符列表

    Returns:
        dict[str, tuple[float, float]]: 目标字符及其对应点选位置坐标
    """
    data = {
        "token": get_token_from_config(CONFIG_PATH),
        "type": "30100",
        "image": base64_img,
        "extra": ",".join(target_chars),
    }
    res_json = httpx.post(BASE_URL, json=data).json()

    if res_json.get("code") != 10000:  # 假设 10000 是成功状态码，请根据云码实际文档调整
        logger.error(f"打码平台报错: {res_json.get('msg')}")
        return {}

    positions = res_json["data"]["data"]

    result = {}
    for i, pos in enumerate(positions.split("|")):
        if i >= len(target_chars):
            break

        target_char = target_chars[i]
        x, y = pos.split(",")
        result[target_char] = (float(x), float(y))

    return result


def is_captcha_response(response) -> bool:
    """Check whether a response is the CNKI export captcha payload."""
    return (
        response.request.method == "POST"
        and response.status == 200
        and response.url.startswith(VERIFY_API_URL_PREFIX)
    )


def wait_for_download_or_captcha(
    export_page: Page, trigger: Callable[[], None] | None = None, timeout: int = 5000
):
    """等待导出下载，或等待验证码请求返回。"""

    result: dict[str, object | None] = {"type": None, "payload": None}

    def handle_download(download) -> None:
        """Store the first download event observed on the export page."""
        if result["type"] is None:
            result["type"] = "download"
            result["payload"] = download

    def handle_response(response) -> None:
        """Store the first captcha response observed on the export page."""
        if result["type"] is None and is_captcha_response(response):
            result["type"] = "captcha"
            result["payload"] = response

    export_page.on("download", handle_download)
    export_page.on("response", handle_response)

    try:
        if trigger is not None:
            trigger()

        deadline = time.monotonic() + timeout / 1000
        while time.monotonic() < deadline:
            if result["type"]:
                return result["type"], result["payload"]
            export_page.wait_for_timeout(200)

        raise PlaywrightTimeoutError("等待下载或验证码超时")
    finally:
        export_page.remove_listener("download", handle_download)
        export_page.remove_listener("response", handle_response)


def solve_export_captcha(export_page: Page, captcha_response, attempt: int) -> None:
    """处理一次知网导出验证码。"""

    captcha_json: dict = captcha_response.json()
    base64_img: str = captcha_json["data"]["originalImageBase64"]
    target_chars: list[str] = captcha_json["data"]["wordList"]

    logger.warning(f"检测到导出验证码，开始第 {attempt} 次自动识别。")

    image_panel = export_page.locator(".verify-img-panel").first
    image_panel.wait_for(state="visible", timeout=5000)
    box = image_panel.bounding_box()
    if not box:
        raise RuntimeError("未能定位验证码图片区域。")

    positions = solve_chinese_captcha(base64_img, target_chars)
    if len(positions) < len(target_chars):
        raise RuntimeError(f"验证码识别结果不完整：目标={target_chars}，识别={positions}")

    for target_char in target_chars:
        if target_char not in positions:
            raise RuntimeError(f"验证码识别结果缺少字符 {target_char} 的坐标。")

        x, y = positions[target_char]
        image_panel.click(position={"x": x, "y": y})
        export_page.wait_for_timeout(uniform(250, 450))

    export_page.wait_for_timeout(uniform(600, 900))


def download_export_with_captcha(
    export_page: Page,
    export_btn: Locator,
    max_attempts: int = 5,
) -> Download:
    """点击导出按钮并自动处理可能出现的文字点选验证码。"""

    result_type, payload = wait_for_download_or_captcha(
        export_page,
        trigger=lambda: export_btn.evaluate("node => node.click()"),
        timeout=5000,
    )

    if result_type == "download":
        return payload

    captcha_response = payload
    for attempt in range(1, max_attempts + 1):
        try:
            result_type, payload = wait_for_download_or_captcha(
                export_page,
                trigger=lambda current_response=captcha_response, current_attempt=attempt: (
                    solve_export_captcha(export_page, current_response, current_attempt)
                ),
                timeout=10000,
            )
        except Exception as e:
            logger.error(f"❌ 第 {attempt} 次验证码识别失败：{e}")
            if attempt == max_attempts:
                raise CaptchaRetryError(f"验证码连续 {max_attempts} 次识别失败。") from e
            continue

        if result_type == "download":
            return payload

        captcha_response = payload
        logger.warning(f"第 {attempt} 次验证码未通过，已收到新的验证码请求。")
        if attempt == max_attempts:
            raise CaptchaRetryError(f"验证码连续 {max_attempts} 次识别失败。")

    raise RuntimeError("验证码处理后仍未拿到下载任务。")
