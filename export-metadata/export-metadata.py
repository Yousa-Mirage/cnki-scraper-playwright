# 当时用来逐期刊导出元数据，根据实际需求进行调整

import sys
import time
from itertools import batched
from pathlib import Path
from random import uniform
from typing import TypedDict

import polars as pl
from bs4 import BeautifulSoup
from captcha import CaptchaRetryError, download_export_with_captcha
from cloakbrowser import launch_persistent_context
from loguru import logger
from playwright.sync_api import BrowserContext, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

BASE_URL = "https://kns.cnki.net/kns8s/AdvSearch"
HEADLESS = False

PAGES_DIR = Path("data") / "cnki_pages"
EXPORTS_DIR = Path("data") / "cnki_exports"
BROWSER_PROFILE_DIR = Path("data") / "browser_profile"
COMPLETED_JOURNALS_FILE = Path("data") / "cnki-completed.txt"
PAGES_DIR.mkdir(exist_ok=True, parents=True)
EXPORTS_DIR.mkdir(exist_ok=True, parents=True)
BROWSER_PROFILE_DIR.mkdir(exist_ok=True, parents=True)

logger.remove()
clean_format = (
    "<green>{time:MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <level>{message}</level>"
)
logger.add(sys.stderr, format=clean_format)


class ArticleData(TypedDict):
    """CNKI 搜索列表中每篇文章的数据结构"""

    title: str | None
    authors: str | None
    source: str
    date: str | None
    year: int
    citations: int | None
    downloads: int | None


def parse_output_years(journal: str, path: Path) -> tuple[int, int] | None:
    """从旧的逐年文件名或新的年份区间文件名中解析年份范围。"""

    prefix = f"{journal}_"
    if not path.stem.startswith(prefix):
        return None

    parts = path.stem[len(prefix) :].split("_")
    if len(parts) == 1 and parts[0].isdigit():
        year = int(parts[0])
        return year, year
    if len(parts) == 2 and all(part.isdigit() for part in parts):
        return int(parts[0]), int(parts[1])
    return None


def get_completed_years(journal: str, available_years: set[int]) -> set[int]:
    """Return years whose page and export files already exist locally."""
    completed_years: set[int] = set()

    for page_file in PAGES_DIR.glob(f"{journal}_*.parquet"):
        years = parse_output_years(journal, page_file)
        if years is None:
            continue

        start_year, end_year = years
        if list(EXPORTS_DIR.glob(f"{journal}_{start_year}_{end_year}_*.txt")) or (
            start_year == end_year and list(EXPORTS_DIR.glob(f"{journal}_{start_year}_*.txt"))
        ):
            completed_years.update(
                year for year in range(start_year, end_year + 1) if year in available_years
            )

    return completed_years


def build_output_stem(journal: str, years: tuple[int, ...]) -> str:
    """Build the shared filename stem for one journal-year batch."""
    return f"{journal}_{years[0]}_{years[-1]}"


def cleanup_pending_year_outputs(journal: str, years: tuple[int, ...]) -> None:
    """Delete stale page and export files for the pending year batch."""
    group_stem = build_output_stem(journal, years)
    files = [
        PAGES_DIR / f"{group_stem}.parquet",
        *EXPORTS_DIR.glob(f"{group_stem}_*.txt"),
    ]

    for year in years:
        files.append(PAGES_DIR / f"{journal}_{year}.parquet")
        files.extend(EXPORTS_DIR.glob(f"{journal}_{year}_*.txt"))

    for file in files:
        if file.exists():
            file.unlink()


def get_available_years(year_dl: Locator) -> list[int]:
    """Collect all available years from the CNKI year filter panel."""
    values = year_dl.locator('input[type="checkbox"][title$="年"]').evaluate_all(
        "nodes => nodes.map(node => node.value)"
    )
    years = {int(value) for value in values if value.isdigit()}
    return sorted(years)


def clear_year_filters(page: Page, year_dl: Locator) -> None:
    """Uncheck every selected year filter before switching to a new batch."""
    checked_years = year_dl.locator('input[type="checkbox"][title$="年"]:checked')
    for checked_year in checked_years.evaluate_all("nodes => nodes.map(node => node.value)"):
        checkbox = year_dl.locator(f'input[type="checkbox"][value="{checked_year}"]')
        toggle_year_checkbox(page, checkbox, checked=False)


def read_completed_journals() -> set[str]:
    """Read the set of journals that have already finished successfully."""
    existing_journals = set()
    if COMPLETED_JOURNALS_FILE.exists():
        existing_journals = {
            line.strip() for line in COMPLETED_JOURNALS_FILE.read_text(encoding="utf-8").splitlines()
        }

    return existing_journals


def record_completed_journal(journal: str) -> None:
    """Append a fully completed journal name to the completion record file once."""
    existing_journals = read_completed_journals()

    if journal not in existing_journals:
        with COMPLETED_JOURNALS_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{journal}\n")


def search_journal(page: Page, journal: str) -> None:
    """Search a journal and choose the recommended item whose text matches exactly."""
    search_input = page.locator("input[data-tipid='gradetxt-3']")
    popup = page.locator("#gradetxt-3")
    recommend_list = popup.locator(
        'ul.recommend-info-list.js-recommend-journallist.recommendList[data-field="LYC"]'
    )
    pager = popup.locator("div.search-page")
    next_page_button = pager.locator("a.but-r")
    search_input.fill(journal)
    page.wait_for_timeout(700)

    recommend_items = recommend_list.locator("li")
    while recommend_items.count() > 0:
        for i in range(recommend_items.count()):
            recommend_item = recommend_items.nth(i)
            span = recommend_item.locator("span")
            recommend_text = (span.get_attribute("title") or span.inner_text()).strip()
            if recommend_text == journal:
                recommend_item.locator("label").click()
                page.wait_for_timeout(300)
                search_input.press("Enter")
                return

        if next_page_button.count() == 0 or next_page_button.get_attribute("disable") == "true":
            break

        current_page = pager.locator("b").inner_text().strip()
        next_page_button.click()
        page.wait_for_function(
            """([page_selector, previous_page]) => {
                const page_number = document.querySelector(page_selector);
                return page_number && page_number.textContent?.trim() !== previous_page;
            }""",
            arg=["#gradetxt-3 .search-page b", current_page],
        )
        page.wait_for_timeout(300)

    search_input.press("Enter")


def fetch_article_page(journal: str) -> bool:
    """爬取指定期刊在知网可见年份范围内的文章列表数据并导出元数据

    Args:
        journal (str): 期刊名称

    Returns:
        bool: 若该期刊所有可见年份均已完成记录和导出，则返回 True。
    """
    # 启动带持久化 profile 的 Cloak Browser，复用机构登录状态。
    context: BrowserContext = launch_persistent_context(
        BROWSER_PROFILE_DIR,
        headless=HEADLESS,
        humanize=True,
        viewport={"width": 1920, "height": 1080},
    )
    try:
        page = context.pages[0] if context.pages else context.new_page()

        # 打开知网高级检索页
        page.goto(BASE_URL)
        if page.locator("text=请完成安全验证").is_visible(timeout=3000):
            logger.warning("检测到验证码，请手动完成验证后继续...")
            page.wait_for_selector("input[data-tipid='gradetxt-3']", timeout=0)

        page.wait_for_selector("input[data-tipid='gradetxt-3']")
        page.wait_for_timeout(uniform(1000, 1500))

        # 确认机构登录完成
        ensure_institution_login(page)

        # 查询期刊
        search_journal(page, journal)
        page.wait_for_timeout(uniform(1000, 2000))

        if page.locator("p.no-content").is_visible(timeout=1000):
            logger.warning(f"《{journal}》搜索无结果，跳过该期刊。")
            return False

        # 设置每页 50 条
        page.locator("#perPageDiv").click()
        page.locator("li[data-val='50']").click()
        page.wait_for_timeout(1000)

        # 设置发表时间排序
        if not page.query_selector('li#PT[class="DESC cur"]'):
            page.locator("#PT").first.click()
            page.wait_for_timeout(1000)

        # 加载年份筛选
        year_dl = page.locator('dl[groupid="YE"]')
        year_dt = year_dl.locator('dt[groupitem="年度"]')

        target_year_probe = year_dl.locator("div.resultlist ul li").first
        for _ in range(3):
            year_dt.evaluate("node => node.click()")
            page.wait_for_timeout(500)
            if target_year_probe.is_visible():
                break
        else:
            logger.error("年份筛选加载失败，请检查！")
            target_year_probe.wait_for(state="visible", timeout=0)

        # 点击“展开”按钮以加载所有年份选项
        expand_btn = year_dl.locator("a.btn:not(.close)")
        close_btn = year_dl.locator("a.btn.close")
        if expand_btn.is_visible():
            expand_btn.click()
            close_btn.wait_for(state="visible", timeout=3000)

        available_years = get_available_years(year_dl)
        completed_years = get_completed_years(journal, set(available_years))
        pending_years = [year for year in available_years if year not in completed_years]

        if completed_years:
            logger.info(f"《{journal}》已完成年份：{sorted(completed_years)}")
        if not pending_years:
            logger.info(f"《{journal}》没有需要继续爬取的年份。")

        clear_btn = page.locator('a[href="javascript:$(this).filenameClear();"]')

        # 每批最多同时选择 5 个年份，减少自定义导出次数。
        for years in batched(pending_years, 5):
            cleanup_pending_year_outputs(journal, years)

            output_stem = build_output_stem(journal, years)
            page_file = PAGES_DIR / f"{output_stem}.parquet"
            year_data = []
            total_count = 0

            for year in years:
                year_item = year_dl.locator(f'li:has(input[value="{year}"])').first
                count_span = year_item.locator("span").inner_text().strip("()").replace(",", "")
                total_count += int(count_span)

            logger.info(
                f"准备爬取《{journal}》{years[0]}-{years[-1]} 年的数据，共有 {total_count} 篇文章..."
            )
            page.wait_for_timeout(300)

            # 切换年份组前先取消所有年份筛选，再选择本组年份。
            clear_year_filters(page, year_dl)
            clear_btn.click()
            page.wait_for_timeout(300)

            raw_html = ""
            for year in years:
                target_checkbox = year_dl.locator(f'input[type="checkbox"][value="{year}"]')
                raw_html = toggle_year_checkbox(page, target_checkbox, checked=True)
                page.wait_for_timeout(300)

            page.wait_for_timeout(500)

            # 初始化当前年份组的页码和批次
            page_num = 1
            batch_num = 1

            # 开始翻页
            while True:
                # 解析并保存当前页的表格数据
                year_data.extend(parse_cnki_grid(raw_html, journal, years[0]))

                # 点击全选按钮
                select_all_on_page(page)
                page.wait_for_timeout(750)

                # 判断下一页状态
                next_btn = page.locator("#PageNext")
                is_last_page = not next_btn.is_visible()

                # 导出判断：满 10 页 或 最后一页
                if page_num % 10 == 0 or is_last_page:
                    export_selected_articles(page, journal, years, batch_num)
                    batch_num += 1

                    if not is_last_page:
                        clear_btn.click()
                        page.wait_for_timeout(300)

                # 翻页逻辑
                if is_last_page:
                    break

                # 点击下一页并等待数据
                with page.expect_response(
                    lambda r: "grid" in r.url and r.status == 200, timeout=10000
                ) as next_res_info:
                    next_btn.click(force=True)

                # 解析新一页的数据
                raw_html = next_res_info.value.text()
                page_num += 1
                page.wait_for_timeout(uniform(500, 1000))

            # 当前年份组所有页面处理完成，保存数据
            pl.DataFrame(
                year_data,
                schema={
                    "title": pl.String,
                    "authors": pl.String,
                    "source": pl.String,
                    "date": pl.String,
                    "year": pl.Int64,
                    "citations": pl.Int64,
                    "downloads": pl.Int64,
                },
            ).write_parquet(page_file)

            logger.info(
                f"✅ 《{journal}》{years[0]}-{years[-1]} 年的文章页面列表数据已保存至：{page_file}"
            )
            print()

            page.wait_for_timeout(2500)
        return True
    finally:
        context.close()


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


def select_all_on_page(page: Page) -> int:
    """在本页执行全选操作，确保已选计数器增加。

    Args:
        page (Page): Playwright 页面对象

    Returns:
        int: 全选后已选文章的数量
    """

    initial_count = int(page.locator("#selectCount").inner_text())

    page.locator("#selectCheckAll1").evaluate("node => node.click()")
    page.wait_for_function(
        f"parseInt(document.querySelector('#selectCount').innerText) > {initial_count}",
        timeout=5000,
    )
    page.wait_for_timeout(500)

    return int(page.locator("#selectCount").inner_text())


def toggle_year_checkbox(page: Page, checkbox: Locator, checked: bool) -> str:
    """切换年度筛选并尽量等待列表刷新。

    Args:
        page (Page): Playwright 页面对象
        checkbox (Locator): 年度复选框
        checked (bool): 目标勾选状态

    Returns:
        str: 若捕获到 grid 响应，则返回响应文本；否则返回当前页面 HTML
    """

    response_text: str | None = None
    action = checkbox.check if checked else checkbox.uncheck

    try:
        with page.expect_response(
            lambda r: "grid" in r.url and r.status in {200, 304}, timeout=5000
        ) as response_info:
            action(force=True)
        response_text = response_info.value.text()
    except PlaywrightTimeoutError:
        action(force=True)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if checkbox.is_checked() == checked:
            page.wait_for_timeout(300)
            return response_text or page.content()
        page.wait_for_timeout(200)

    state = "选中" if checked else "取消选中"
    raise RuntimeError(f"年度筛选未能成功{state}：{checkbox.get_attribute('value')}")


def export_selected_articles(page: Page, journal: str, years: tuple[int, ...], batch_num: int) -> None:
    """导出所选的文献。点击“自定义”导出，将导出文件至 EXPORTS_DIR 目录。

    Args:
        page (Page): Playwright 页面对象
        journal (str): 当前期刊
        years (tuple[int, ...]): 当前选中的年份组
        batch_num (int): 当前批次（每 10 页一个批次）
    """

    context = page.context
    export_page = None
    output_stem = build_output_stem(journal, years)

    try:
        # 点击“自定义”导出按钮并等待新页面打开
        with context.expect_page() as new_page_info:
            page.locator('a[exporttype="selfDefine"]').evaluate("node => node.click()")

        export_page = new_page_info.value
        export_page.wait_for_load_state()

        export_page.wait_for_timeout(1000)

        # 点击“全选”按钮选择所有字段
        export_page.locator('a[onclick="checkAllFields(true)"]').evaluate("node => node.click()")
        export_page.wait_for_timeout(500)

        export_btn = export_page.locator('a[title="导出题录文件"]')
        download = download_export_with_captcha(export_page, export_btn)

        # 保存下载的文件
        target_file = EXPORTS_DIR / f"{output_stem}_{batch_num}.txt"
        download.save_as(target_file)

        logger.info(
            f"✅ 《{journal}》{years[0]}-{years[-1]} 年 {batch_num} 批次的文章元数据已导出至：{target_file}"
        )

    except Exception as e:
        logger.error(f"❌ 导出《{journal}》{years[0]}-{years[-1]} 年批次 {batch_num} 时发生错误：{e}")
        raise
    finally:
        if export_page and not export_page.is_closed():
            export_page.close()


def parse_cnki_grid(raw_html: str, journal: str, fallback_year: int) -> list[ArticleData]:
    """解析 CNKI 每页搜索结果

    Args:
        raw_html (str): 捕获的原始 HTML 内容
        journal (str): 当前期刊
        fallback_year (int): 无法从发表日期中读取年份时使用的兜底年份

    Returns:
        list[ArticleData]: 每个文章数据的列表，格式为 `ArticleData`
    """

    soup = BeautifulSoup(raw_html, "html.parser")
    rows = soup.select("table.result-table-list tbody tr")
    results: list[ArticleData] = []

    for row in rows:
        # 1. 标题
        title_tag = row.select_one("td.name a")
        title = title_tag.text.strip() if title_tag else None

        # 2. 作者
        author_tags = row.select("td.author a")
        authors = ";".join(a.text.strip() for a in author_tags) if author_tags else None

        # 3. 日期
        date_tag = row.select_one("td.date")
        publish_date = date_tag.text.strip() if date_tag else None
        year = parse_year_from_date(publish_date, fallback_year)

        # 4. 引用次数
        citation_tag = row.select_one("td.quote")
        if citation_tag and (citations := citation_tag.text.strip()):
            citations = int(citations)
        else:
            citations = None

        # 5. 下载次数
        download_tag = row.select_one("td.download a.downloadCnt")
        if download_tag and (downloads := download_tag.text.strip()):
            downloads = int(downloads)
        else:
            downloads = None

        results.append(
            {
                "title": title,
                "authors": authors,
                "source": journal,
                "date": publish_date,
                "year": year,
                "citations": citations,
                "downloads": downloads,
            }
        )

    return results


def parse_year_from_date(publish_date: str | None, fallback_year: int) -> int:
    """Parse the year from a publish-date string, with a fallback value."""
    if publish_date and publish_date[:4].isdigit():
        return int(publish_date[:4])
    return fallback_year


if __name__ == "__main__":
    completed_journals = read_completed_journals()
    journals: list[str] = [
        journal
        for journal in Path("期刊列表").read_text().splitlines()
        if journal not in completed_journals
    ]

    for journal in journals:
        try:
            logger.info(f"开始爬取期刊《{journal}》的文章列表...")
            completed = fetch_article_page(journal)
            if completed:
                record_completed_journal(journal)
        except CaptchaRetryError as e:
            logger.warning(f"期刊《{journal}》连续验证码错误，跳过该期刊：{e}")
        except Exception as e:
            logger.exception(f"处理期刊《{journal}》时发生错误: {e}")
        time.sleep(uniform(1, 2))
        print()

    logger.info("所有期刊爬取完成！")
