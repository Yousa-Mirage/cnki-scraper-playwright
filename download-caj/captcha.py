# 下载 caj 文件时，会弹出滑块验证码

import base64
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from random import uniform
from typing import TypedDict

import httpx
from loguru import logger
from playwright.sync_api import Error, Page, Response

CONFIG_PATH = Path("./config.toml")
BASE_URL = "http://api.jfbym.com/api/YmServer/customApi"

# 验证码背景图原图宽度（像素），云码返回的距离以此为基准
CAPTCHA_BG_WIDTH = 672

# 拼图块在原图中的初始左边缘 X 坐标（init_pos[0]，腾讯动态拼图固定值）。
CAPTCHA_PIECE_INIT_X = 50

# 背景图请求 URL 特征（img_index=1 为含缺口的背景图）
CAPTCHA_BG_URL_MARK = "cap_union_new_getcapbysig"
CAPTCHA_BG_IMG_INDEX = "img_index=1"

# 拼图滑块元素选择器
SLIDER_SELECTOR = ".tencent-captcha-dy__slider-block"


class CaptchaBgCaptured(TypedDict):
    """背景图响应处理器所需的捕获状态（仅需背景图 base64 字段）。

    用 TypedDict 而非普通 dict，避免类型检查器将值类型窄化为 None。
    ``download_report`` 中的完整捕获状态可继承此类扩展。
    """

    bg_image_b64: str | None


def get_token_from_config(config_path: Path | str) -> str:
    """Read the captcha service token from the project config file."""
    with open(config_path, "rb") as f:
        config = tomllib.load(f)
    return config["yunma_token"]


def solve_slide_captcha(base64_img: str) -> int | None:
    """识别滑块拼图验证码中滑块到缺口的像素距离，使用云码平台 type=22222 接口。

    Args:
        base64_img (str): 背景图（含缺口）的 base64 编码字符串

    Returns:
        int | None: 滑块到缺口的像素距离（672px 原图像素）；识别失败返回 None
    """
    data = {
        "token": get_token_from_config(CONFIG_PATH),
        "type": "22222",
        "image": base64_img,
        "extra": "true",
    }
    res_json = httpx.post(BASE_URL, json=data).json()

    if res_json.get("code") != 10000:
        logger.error(f"打码平台报错: {res_json.get('msg')}")
        return None

    distance = int(res_json["data"]["data"])
    logger.info(f"滑块缺口距离识别结果：{distance}px")
    return distance


def create_captcha_bg_handler(captured: CaptchaBgCaptured) -> Callable[[Response], None]:
    """创建用于 ``context.on('response', ...)`` 的背景图响应处理器。

    将匹配到的背景图响应（二进制图片）转为 base64 存入 ``captured['bg_image_b64']``。
    需在点击下载按钮前注册到 context，以避免新标签页加载快、监听注册晚的竞态。

    Args:
        captured: 共享字典，处理器会将 base64 写入其 ``bg_image_b64`` 键

    Returns:
        response 处理器函数，可直接传给 ``context.on('response', ...)``
    """

    def on_captcha_bg(response: Response) -> None:
        """捕获拼图校验背景图响应（img_index=1 为含缺口的背景图）。

        背景图是二进制图片，需用 ``body()`` 取原始字节再 base64 编码，
        ``text()`` 会强制 UTF-8 解码导致 UnicodeDecodeError。
        """
        if (
            captured["bg_image_b64"] is None
            and CAPTCHA_BG_URL_MARK in response.url
            and CAPTCHA_BG_IMG_INDEX in response.url
        ):
            try:
                captured["bg_image_b64"] = base64.b64encode(response.body()).decode()
            except Error:
                pass

    return on_captcha_bg


def _get_captcha_frame(captcha_page: Page):
    """返回包含腾讯拼图滑块的 frame（主页面或 iframe），用于定位滑块元素。

    腾讯防水墙验证码通常在 iframe 内渲染，需遍历主页面与所有 frame 查找。
    """
    if captcha_page.locator(SLIDER_SELECTOR).count() > 0:
        return captcha_page
    for frame in captcha_page.frames:
        try:
            if frame.locator(SLIDER_SELECTOR).count() > 0:
                return frame
        except Error:
            continue
    return None


def _get_captcha_scale(frame) -> float:
    """获取验证码背景图的显示缩放比 = 实际显示宽度 / 672（原图宽）。

    云码返回的缺口距离基于 672px 原图像素，需按背景图实际渲染宽度缩放为屏幕拖动距离。
    """
    width = frame.evaluate(
        """() => {
            // 1. 优先定位含 img_index=1（含缺口背景图）的元素
            for (const el of document.querySelectorAll('*')) {
                const bi = getComputedStyle(el).backgroundImage || '';
                if (bi.includes('img_index=1')) return el.getBoundingClientRect().width;
            }
            for (const el of document.querySelectorAll('img')) {
                if (el.src && el.src.includes('img_index=1'))
                    return el.getBoundingClientRect().width;
            }
            // 2. 回退：验证码组件根容器宽度
            let best = 0;
            for (const el of document.querySelectorAll("[class*='tencent-captcha-dy']")) {
                const w = el.getBoundingClientRect().width;
                if (w > best) best = w;
            }
            return best || null;
        }"""
    )
    return (width / CAPTCHA_BG_WIDTH) if width else 1.0


def drag_slider(captcha_page: Page, distance: int) -> None:
    """在拼图校验页面拖动滑块对准缺口。

    Args:
        captcha_page: 验证码所在的新标签页
        distance: 云码返回的缺口左边缘在原图中的绝对 X 坐标（672px 原图像素）

    云码返回的是缺口绝对位置，需减去拼图块初始位置 ``CAPTCHA_PIECE_INIT_X`` 得到
    实际位移，再乘以缩放比转为屏幕像素。滑块与拼图块 1:1 联动，拖动该位移即可对准。
    """
    frame = _get_captcha_frame(captcha_page)
    if frame is None:
        raise RuntimeError("未找到拼图滑块元素")

    slider = frame.locator(SLIDER_SELECTOR).first
    slider.wait_for(state="visible", timeout=5000)
    slider_box = slider.bounding_box()
    if not slider_box:
        raise RuntimeError("未能定位滑块元素")

    scale = _get_captcha_scale(frame)
    offset = distance - CAPTCHA_PIECE_INIT_X
    drag_distance = round(offset * scale)
    logger.info(
        f"拖动滑块：原图缺口 {distance}px - 初始 {CAPTCHA_PIECE_INIT_X}px = {offset}px "
        f"× 缩放 {scale:.4f} = {drag_distance}px"
    )

    sx = slider_box["x"] + slider_box["width"] / 2
    sy = slider_box["y"] + slider_box["height"] / 2

    # mouse.move 由 cloakbrowser 自动拟人化（Bézier 曲线 + wobble + 可能过冲）
    captcha_page.mouse.move(sx, sy)
    captcha_page.mouse.down()
    captcha_page.wait_for_timeout(uniform(100, 200))
    captcha_page.mouse.move(sx + drag_distance, sy)
    captcha_page.wait_for_timeout(uniform(50, 150))
    captcha_page.mouse.up()


def handle_slide_captcha(
    captcha_page: Page,
    wait_page: Page,
    captured: CaptchaBgCaptured,
    item_title: str,
    max_attempts: int = 3,
) -> str:
    """自动处理拼图验证码，最多重试 ``max_attempts`` 次。

    每次尝试：等待背景图 → 识别缺口 → 拖动滑块 → 检测验证结果。
    拖动后通过"关闭窗口"出现或页面关闭判断验证码已通过；未通过则验证码会
    刷新新图，重置 ``bg_image_b64`` 后自动重试。

    Args:
        captcha_page: 验证码所在的新标签页
        wait_page: 用于 ``wait_for_timeout`` 的稳定页面（检索页，不会关闭）
        captured: 共享捕获状态，读取 ``bg_image_b64`` 并在重试时重置为 None
        item_title: 条目题名，用于日志
        max_attempts: 最大重试次数

    Returns:
        ``"passed"`` — 验证码已通过（关闭窗口出现或页面关闭）；
        ``"failed"`` — 重试耗尽或未捕获背景图，需手动处理
    """
    close_window = captcha_page.locator("text=关闭窗口")

    for attempt in range(1, max_attempts + 1):
        # 等待背景图（首次已由监听器捕获，重试时等待刷新后的新图）
        deadline = time.monotonic() + 15
        while captured["bg_image_b64"] is None and time.monotonic() < deadline:
            if captcha_page.is_closed():
                return "passed"
            wait_page.wait_for_timeout(200)

        if captured["bg_image_b64"] is None:
            logger.warning(f"未捕获背景图，请手动完成拼图校验：{item_title}")
            return "failed"

        slide_distance = solve_slide_captcha(captured["bg_image_b64"])
        if slide_distance is None:
            logger.warning(f"第 {attempt}/{max_attempts} 次滑块距离识别失败")
            captured["bg_image_b64"] = None
            continue

        drag_slider(captcha_page, slide_distance)

        # 等待验证结果：关闭窗口出现 / 页面关闭 / 超时（未通过则刷新重试）
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if captcha_page.is_closed():
                return "passed"
            try:
                if close_window.is_visible(timeout=0):
                    return "passed"
            except Error:
                # 页面已关闭（下载已开始）
                return "passed"
            wait_page.wait_for_timeout(200)

        # 未通过，验证码将刷新新图，重置 bg 以捕获新图
        captured["bg_image_b64"] = None
        logger.warning(f"第 {attempt}/{max_attempts} 次拖动未通过，重试...")

    logger.warning(f"验证码连续 {max_attempts} 次未通过，请手动完成：{item_title}")
    return "failed"
