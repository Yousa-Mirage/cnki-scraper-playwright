# 当时用来下载年鉴-政府工作报告，根据实际需求进行调整

import re
import sys
import time
from pathlib import Path
from random import uniform
from typing import TypedDict

import polars as pl
from bs4 import BeautifulSoup
from captcha import (
    CaptchaBgCaptured,
    create_captcha_bg_handler,
    handle_slide_captcha,
)
from cloakbrowser import launch_persistent_context
from loguru import logger
from playwright.sync_api import BrowserContext, Download, Error, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

CNKI_URL = "https://kns.cnki.net/kns8s/AdvSearch"

OUTPUT_DIR = Path("./data")
BROWSER_PROFILE_DIR = Path("browser_profile")
OUTPUT_DIR.mkdir(exist_ok=True, parents=True)
BROWSER_PROFILE_DIR.mkdir(exist_ok=True, parents=True)

YEAR_LIST = [year for year in range(1979, 2021)]
_FILENAME_INVALID_CHARS = re.compile(r'[\\/:*?"<>|]')
HEADLESS = True

logger.remove()
clean_format = (
    "<green>{time:MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <level>{message}</level>"
)
logger.add(sys.stderr, format=clean_format)

logger.info(f"Output directory: {OUTPUT_DIR.resolve()}")


class GovWorkReport(TypedDict):
    """年鉴搜索结果中每个条目的数据结构。"""

    seq: int
    year: str
    yearbook_name: str
    column: str
    title: str
    downloads: int
    filename: str


def ensure_institution_login(page: Page) -> None:
    """确保已完成机构登录。"""

    unit_name = page.locator("div.ecp_header_unitName").first
    unit_text = (unit_name.text_content() or "").strip() if unit_name.count() > 0 else ""

    if unit_text:
        logger.info(f"当前机构登录状态：{unit_text}")
        return

    logger.warning("未检测到机构登录信息，请手动完成机构登录后继续...")
    page.wait_for_function(
        """
        () => {
            const node = document.querySelector('div.ecp_header_unitName');
            return !!node && node.textContent && node.textContent.trim().length > 0;
        }
        """,
        timeout=0,
    )

    unit_text = (unit_name.text_content() or "").strip()
    logger.info(f"机构登录已完成：{unit_text}")


def search_gov_work_report(page: Page, year: int) -> None:
    """切换到年鉴库，在"题名"检索框中输入"政府工作报告"并限定年份后回车检索。"""

    # 点击"年鉴"分类按钮，切换到年鉴检索界面
    yearbook_tab = page.locator('a[name="classify"][resource="ALMANAC"]')
    yearbook_tab.click()
    logger.info('已点击"年鉴"分类按钮。')

    # 等待"题名"检索框出现（年鉴库中 data-tipid="gradetxt-2" 即题名输入框）
    search_input = page.locator("input[data-tipid='gradetxt-2']")
    search_input.wait_for(state="visible", timeout=10000)

    # 输入检索词并回车
    search_input.fill("政府工作报告")
    page.wait_for_timeout(300)

    # 限定年份：将起始年与结束年均设为传入的 year，从而限定到单一年份
    year_box = page.locator(".tit-startend-yearbox")
    start_input = year_box.locator(".sort.start input[type='text']")
    end_input = year_box.locator(".sort.end input[type='text']")
    start_input.fill(str(year))
    end_input.fill(str(year))
    logger.info(f"已将年鉴年份限定为 {year} 年。")
    page.wait_for_timeout(300)

    search_input.press("Enter")


def get_available_years(year_dl: Locator) -> list[int]:
    """获取可用的年份列表。"""

    values = year_dl.locator('input[type="checkbox"][title$="年"]').evaluate_all(
        "nodes => nodes.map(node => node.value)"
    )
    years = {int(value) for value in values if value.isdigit()}
    return sorted(years)


def get_result_summary(page: Page) -> tuple[int, int]:
    """从结果页顶部统计栏 #countPageDiv 解析总文章数与总页数。

    HTML 结构：
        <div id="countPageDiv">
          <span class="pagerTitleCell">共找到 <em>649</em> 条结果</span>
          <span class="countPageMark" data-pagenum="13">1/13</span>
        </div>

    Returns:
        tuple[int, int]: (文章总数, 总页数)
    """
    count_div = page.locator("#countPageDiv")
    count_div.wait_for(state="visible", timeout=10000)

    total_count = int(count_div.locator(".pagerTitleCell em").inner_text().strip().replace(",", ""))

    page_mark = count_div.locator(".countPageMark")
    total_pages = int(page_mark.get_attribute("data-pagenum") or "1") if page_mark.count() else 1

    return total_count, total_pages


def parse_page_list(page: Page) -> list[GovWorkReport]:
    """解析当前页面年鉴搜索结果列表中的所有条目。

    定位页面中的 ``table.result-table-list``，逐行解析 ``tbody tr``，
    每行对应一条年鉴条目（如“政府工作报告”）。返回值字段类型见 :class:`GovWorkReport`。
    """
    raw_html = page.content()
    soup = BeautifulSoup(raw_html, "html.parser")
    rows = soup.select("table.result-table-list tbody tr")
    results: list[GovWorkReport] = []

    for row in rows:
        # 1. 序号
        seq_tag = row.select_one("td.seq")
        seq = int(seq_tag.get_text(strip=True)) if seq_tag else 0

        # 2. 年鉴年份（可能为 "2023" 或 "19xx-2019" 等区间形式）
        year_tag = row.select_one("td.yearbook-year a")
        year = year_tag.get_text(strip=True) if year_tag else ""

        # 3. 年鉴名称
        yearbook_name_tag = row.select_one("td.yearbook-chname a")
        yearbook_name = yearbook_name_tag.get_text(strip=True) if yearbook_name_tag else ""

        # 4. 栏目
        column_tag = row.select_one("td.yearbook-column span")
        column = column_tag.get_text(strip=True) if column_tag else ""

        # 5. 题名
        title_tag = row.select_one("td.yearbook-title a.fz14")
        title = title_tag.get_text(strip=True) if title_tag else ""

        # 6. 下载次数
        download_cnt_tag = row.select_one("td.download a.downloadCnt")
        downloads = (
            int(download_cnt_tag.get_text(strip=True))
            if download_cnt_tag and download_cnt_tag.get_text(strip=True)
            else 0
        )

        filename = "_".join([str(seq), year, yearbook_name, title])
        filename = _FILENAME_INVALID_CHARS.sub("_", filename).strip()

        results.append(
            {
                "seq": seq,
                "year": year,
                "yearbook_name": yearbook_name,
                "column": column,
                "title": title,
                "downloads": downloads,
                "filename": f"{filename}.caj",
            }
        )

    return results


class _DownloadCaptured(CaptchaBgCaptured):
    """``download_report`` 中跨回调共享的捕获状态。

    继承 :class:`CaptchaBgCaptured`（含 ``bg_image_b64``）并新增 ``download`` 字段，
    使其可直接传给 :func:`create_captcha_bg_handler`。用 TypedDict 而非普通 dict，
    避免类型检查器将值类型窄化为 None 而误判 ``if captured[...]`` 分支不可达。
    """

    download: Download | None


def download_report(page: Page, download_btn: Locator, item: GovWorkReport, output_dir: Path) -> None:
    """下载单篇年鉴条目并保存到 ``output_dir``。

    点击下载后有两种情况：

    1. 直接下载：新标签页弹出后立即下载并自动关闭
    2. 拼图校验：新标签页等待验证，验证成功后下载并自动关闭

    验证码自动识别最多重试 3 次（见 :func:`handle_slide_captcha`）；若验证码通过
    但未触发下载（页面显示"关闭窗口"假成功），则关闭页面并重新下载，最多 3 次。
    """
    MAX_DOWNLOAD_ATTEMPTS = 3

    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        context = page.context
        captured: _DownloadCaptured = {"download": None, "bg_image_b64": None}

        def on_download(download: Download, captured: _DownloadCaptured = captured) -> None:
            if captured["download"] is None:
                captured["download"] = download

        on_captcha_bg = create_captcha_bg_handler(captured)

        context.on("download", on_download)
        context.on("response", on_captcha_bg)
        download_page = None
        try:
            # 点击下载按钮，捕获新标签页
            with context.expect_page(timeout=10000) as new_page_info:
                download_btn.click()
            download_page = new_page_info.value

            # 标签页未立即关闭 → 出现拼图校验，自动处理（最多重试 3 次）
            page.wait_for_timeout(1000)
            captcha_passed = True
            if download_page is not None and not download_page.is_closed():
                result = handle_slide_captcha(download_page, page, captured, item["title"])
                captcha_passed = result == "passed"

            # 等待下载：验证码通过后较快，失败（手动）则给较长超时
            timeout = 30 if captcha_passed else 120
            deadline = time.monotonic() + timeout
            while captured["download"] is None and time.monotonic() < deadline:
                page.wait_for_timeout(200)

            if captured["download"] is not None:
                target_file = output_dir / item["filename"]
                captured["download"].save_as(target_file)
                logger.info(f"✅ 已下载：{target_file.name}")
                return

            # 未收到下载：若"关闭窗口"可见且未达上限则为假成功，重试整个下载
            if (
                download_page is not None
                and not download_page.is_closed()
                and download_page.locator("text=关闭窗口").is_visible(timeout=0)
                and attempt < MAX_DOWNLOAD_ATTEMPTS
            ):
                logger.warning(
                    f"验证码通过但未触发下载（关闭窗口），"
                    f"第 {attempt}/{MAX_DOWNLOAD_ATTEMPTS} 次，重试下载..."
                )
                continue
            raise PlaywrightTimeoutError("等待下载超时")
        finally:
            context.remove_listener("download", on_download)
            context.remove_listener("response", on_captcha_bg)
            if download_page is not None and not download_page.is_closed():
                download_page.close()


def _current_page_number(page: Page) -> int | None:
    """读取结果页顶部 ``.countPageMark`` 的当前页码（形如 "9/17" → 9）。"""
    try:
        return page.evaluate(
            r"""() => {
                const el = document.querySelector('.countPageMark');
                if (!el) return null;
                const m = (el.textContent || '').match(/(\d+)\s*\/\s*\d+/);
                return m ? Number(m[1]) : null;
            }"""
        )
    except Error:
        return None


def goto_next_page(page: Page, current_page: int, max_attempts: int = 3) -> bool:
    """点击"下一页"并确认已翻到 ``current_page + 1``。

    优先用 ``expect_response`` 等待 grid 响应（快路径）；无论其是否超时，
    均以页码标记 ``.countPageMark`` 文本作为 ground truth 确认翻页成功。这样
    即便 grid 响应状态非 200 或 URL 特征不匹配，只要页面实际翻动即可继续，
    避免偶发响应异常导致整年爬取中断。

    Returns:
        True — 已确认翻到 ``current_page + 1``；False — 重试耗尽仍未翻页
    """
    target_page = current_page + 1
    next_btn = page.locator("#PageNext")

    for attempt in range(1, max_attempts + 1):
        if next_btn.count() == 0 or not next_btn.first.is_visible():
            # 下一页按钮消失：已到末页，无下一页可翻
            return False

        # 快路径：等待 grid 响应（超时仅作降级信号，不再致命）
        try:
            with page.expect_response(lambda r: "grid" in r.url and r.status == 200, timeout=10000):
                next_btn.click(force=True)
        except PlaywrightTimeoutError:
            logger.warning(
                f"翻页 {current_page}→{target_page} grid 响应超时"
                f"（第 {attempt}/{max_attempts} 次），改用页码确认"
            )
        except Error as e:
            logger.warning(
                f"翻页 {current_page}→{target_page} 点击异常（第 {attempt}/{max_attempts} 次）：{e}"
            )

        # ground truth：等待页码标记变为 target_page
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if _current_page_number(page) == target_page:
                return True
            page.wait_for_timeout(200)

        # 未到目标页：仍停在当前页则安全重试；状态错乱则直接放弃
        cur = _current_page_number(page)
        if cur == current_page:
            logger.warning(
                f"翻页未生效，仍停在第 {current_page} 页，重试（第 {attempt}/{max_attempts} 次）"
            )
            page.wait_for_timeout(uniform(500, 1000))
            continue
        logger.error(f"翻页后页码异常：当前 {cur}，目标 {target_page}，停止重试")
        return False

    return False


def process_year(year: int, year_output_dir: Path) -> bool:
    """处理指定年份的政府工作报告下载逻辑。

    Returns:
        True — 当年全部翻页完成并已写 parquet；False — 翻页重试耗尽，已放弃
        该年（不写 parquet，已下载的 caj 仍在盘上，下次运行会跳过已有文件续爬）。
    """
    # 启动浏览器并打开检索页面
    context: BrowserContext = launch_persistent_context(
        BROWSER_PROFILE_DIR,
        headless=HEADLESS,
        humanize=True,
        viewport={"width": 1280, "height": 720},
    )
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(CNKI_URL)

        # 检测是否需要完成验证码验证
        if page.locator("text=请完成安全验证").is_visible(timeout=3000):
            logger.warning("检测到验证码，请手动完成验证后继续...")
            page.wait_for_selector("input[data-tipid='gradetxt-3']", timeout=0)

        page.wait_for_selector("input[data-tipid='gradetxt-3']")
        page.wait_for_timeout(uniform(200, 400))

        # 确保已完成机构登录
        ensure_institution_login(page)

        # 搜索"政府工作报告"并限定年份
        search_gov_work_report(page, year)
        page.wait_for_timeout(uniform(1000, 2000))

        # 设置每页 50 条
        page.locator("#perPageDiv").click()
        page.locator("li[data-val='50']").click()
        page.wait_for_timeout(1000)

        # 确认设置年鉴年份排序
        if not page.query_selector('li#YE[class="DESC cur"]'):
            page.locator("#YE").first.click()
            page.wait_for_timeout(1000)

        # 得到当前年份的文章数和页数
        total_count, total_pages = get_result_summary(page)
        logger.info(f"{year} 年共找到 {total_count} 条结果，共 {total_pages} 页。")

        # 当年所有的文章条目列表
        all_papers: list[GovWorkReport] = []

        page_num = 1
        while True:
            # 解析并下载当前页的条目
            papers = parse_page_list(page)
            all_papers.extend(papers)
            logger.info(f"正在处理 {year} 年第 {page_num}/{total_pages} 页，当前页 {len(papers)} 条。")

            # 依次下载当前页每个条目：下载按钮与解析结果按 DOM 顺序一一对应
            download_buttons = page.locator("table.result-table-list tbody tr a.downloadlink")
            for i, paper in enumerate(papers):
                target_file = year_output_dir / paper["filename"]
                if target_file.exists():
                    continue

                try:
                    download_report(page, download_buttons.nth(i), paper, year_output_dir)
                except PlaywrightTimeoutError as e:
                    logger.error(f"❌ 下载失败 [{paper['title']}]：{e}")
                    continue
                page.wait_for_timeout(uniform(500, 1000))

            # 末页判定：页码已达总数，或下一页按钮消失
            next_btn = page.locator("#PageNext")
            cur_page = _current_page_number(page)
            if (
                (cur_page is not None and cur_page >= total_pages)
                or next_btn.count() == 0
                or not next_btn.is_visible()
            ):
                break

            # 翻到下一页（带重试与页码确认）；失败则放弃该年，下次续爬
            if not goto_next_page(page, page_num):
                logger.error(
                    f"❌ {year} 年翻页失败，停在 第 {page_num}/{total_pages} 页，"
                    f"本次跳过该年（不写 parquet，下次续爬）。"
                )
                return False
            page_num += 1
            page.wait_for_timeout(uniform(500, 1000))

        # 将当年所有条目保存为 parquet
        parquet_file = year_output_dir / f"{year}.parquet"
        pl.DataFrame(
            all_papers,
            schema={
                "seq": pl.Int64,
                "year": pl.String,
                "yearbook_name": pl.String,
                "column": pl.String,
                "title": pl.String,
                "downloads": pl.Int64,
                "filename": pl.String,
            },
        ).write_parquet(parquet_file)
        logger.info(f"✅ {year} 年共保存 {len(all_papers)} 条记录至：{parquet_file}")
        return True
    finally:
        context.close()


if __name__ == "__main__":
    for year in sorted(YEAR_LIST):
        year_output_dir = OUTPUT_DIR / str(year)
        year_output_dir.mkdir(exist_ok=True, parents=True)

        parquet_file = year_output_dir / f"{year}.parquet"
        if parquet_file.exists():
            row_count = pl.read_parquet(parquet_file).height
            caj_count = len(list(year_output_dir.glob("*.caj")))
            if row_count == caj_count:
                logger.info(f"{year} 年已完成下载（parquet 与 caj 数量一致），跳过。")
                continue

        logger.info(f"正在处理年份：{year}")
        try:
            done = process_year(year, year_output_dir)
            if done:
                logger.info(f"✅ {year} 年处理完成，已保存至：{year_output_dir.resolve()}")
            else:
                logger.warning(f"⚠️ {year} 年未完成（翻页失败），下次续爬。")
        except Exception:
            logger.exception(f"❌ {year} 年处理异常，跳过该年（下次续爬）")
            continue
