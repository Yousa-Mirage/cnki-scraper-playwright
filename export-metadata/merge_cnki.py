import re
from pathlib import Path

import polars as pl
from rich import print
from rich.progress import track

DATA_DIR = Path("data")

# 定义页面数据框的列类型
PAGE_SCHEMA = {
    "title": pl.String,
    "authors": pl.String,
    "source": pl.String,
    "date": pl.String,
    "year": pl.Int64,
    "citations": pl.Int64,
    "downloads": pl.Int64,
}

# 导出数据的原始字段名到数据框列名和类型的映射
FIELD_MAPPING = {
    "Title-题名": ("title", pl.String),
    "Source-文献来源": ("source", pl.String),
    "Year-年": ("year", pl.Int64),
    "PubTime-发表时间": ("date", pl.String),
    "Author-作者": ("authors", pl.String),
    "Summary-摘要": ("abstract", pl.String),
    "Keyword-关键词": ("keywords", pl.String),
    "Fund-基金": ("funds", pl.String),
    "PageCount-页码": ("page", pl.String),
    "FirstDuty-第一责任人": ("first_author", pl.String),
    "Organ-单位": ("orgs", pl.String),
    "ISSN-国际标准刊号": ("ISSN", pl.String),
    "CLC-中图分类号": ("CLC", pl.String),
    "DOI-DOI": ("DOI", pl.String),
    "URL-网址": ("URL", pl.String),
}
EXPORT_SCHEMA = dict(FIELD_MAPPING.values()) | {"current_source": pl.String}
RECORD_START_PATTERN = re.compile(r"\n(?=SrcDatabase-来源库:)")


def parse_one_paper(paper: str) -> dict:
    """Parse one exported CNKI record block into normalized field values."""
    keys = [key[0] for key in FIELD_MAPPING.values()]
    paper_data: dict = {key: None for key in keys}

    current_mapped_key = None
    for line in paper.splitlines():
        line = line.strip()
        if not line:
            continue

        parts = line.split(":", 1)
        raw_key = parts[0].strip()

        if raw_key in ("SrcDatabase-来源库", "Period-期", "Volume-卷"):
            current_mapped_key = None
            continue

        if len(parts) == 2 and raw_key in FIELD_MAPPING:
            current_mapped_key = FIELD_MAPPING[raw_key][0]
            value = parts[1].strip()
            if value:
                paper_data[current_mapped_key] = value
        else:
            # 处理“Author-作者”“FirstDuty-第一责任人”“Fund-基金”字段的意外断行
            if current_mapped_key:
                existing_value = paper_data[current_mapped_key]
                if not existing_value:
                    paper_data[current_mapped_key] = line
                else:
                    paper_data[current_mapped_key] = existing_value + line

    paper_data["year"] = int(paper_data["year"]) if paper_data["year"] else None
    return paper_data


def extract_current_source(file_name: str) -> str:
    """Extract the current journal name from a CNKI page/export file name."""
    match = file_name.split("_")[0]
    if not match:
        raise ValueError(f"无法从文件名解析当前期刊名: {file_name}")
    return match


def parse_export_files(export_files: list[Path]) -> list[dict]:
    """Parse all export files into a single LazyFrame."""
    all_paper_results: list[dict] = []

    for file in track(export_files, description="Processing export files..."):
        current_source = extract_current_source(file.name)
        content = file.read_text(encoding="utf-8").strip()
        raw_papers = [record.strip() for record in RECORD_START_PATTERN.split(content) if record.strip()]

        for paper in raw_papers:
            paper_data = parse_one_paper(paper)
            paper_data["current_source"] = current_source
            all_paper_results.append(paper_data)

    return all_paper_results


if __name__ == "__main__":
    page_files = list((DATA_DIR / "cnki_pages").glob("*.parquet"))
    export_files = list((DATA_DIR / "cnki_exports").glob("*.txt"))

    # 合并所有的页面数据
    page_lf = (
        pl.scan_parquet(page_files, schema=PAGE_SCHEMA)
        .with_columns(
            pl.col("title")
            .str.to_lowercase()
            .str.replace_all(r"[\W_]", "")
            .str.strip_chars()
            .alias("clean_title"),
            pl.when(pl.col("date").str.slice(0, 4).str.contains(r"^\d{4}$"))
            .then(pl.col("date").str.slice(0, 4).cast(pl.Int64, strict=False))
            .otherwise(pl.col("year"))
            .alias("join_year"),
            pl.col("citations").fill_null(0),
            pl.col("downloads").fill_null(0),
        )
        .filter(pl.len().over(["source", "clean_title"]) == 1)
        .sort("source", "date")
        .with_row_index("id")
    )
    page_lf.drop("clean_title", "join_year").sink_parquet(DATA_DIR / "cnki_pages.parquet")

    total_papers = pl.DataFrame(page_lf.select(pl.len()).collect())
    print(f"成功合并来自 {len(page_files)} 个文件的 {total_papers.item()} 条文献页面数据。")
    print(f"已保存至: {DATA_DIR / 'cnki_pages.parquet'}\n")

    # 合并所有的导出数据
    all_paper_results = parse_export_files(export_files)

    export_lf = (
        pl.LazyFrame(all_paper_results, schema=EXPORT_SCHEMA)
        .with_columns(
            pl.col("abstract").str.strip_prefix("<正>"),
            pl.col("keywords").str.split(";"),
            pl.when(pl.col("date").str.slice(0, 4).str.contains(r"^\d{4}$"))
            .then(pl.col("date").str.slice(0, 4).cast(pl.Int64, strict=False))
            .otherwise(pl.col("year"))
            .alias("join_year"),
            pl.col("title")
            .str.to_lowercase()
            .str.replace_all(r"[\W_]", "")
            .str.strip_chars()
            .alias("clean_title"),
        )
        .filter(pl.len().over(["current_source", "clean_title"]) == 1)
        .filter(pl.col("title").is_not_null())
        .sort(["current_source", "date"])
        .with_row_index("id")
    )
    export_lf.drop("clean_title", "join_year").sink_parquet(DATA_DIR / "cnki_exports.parquet")

    total_papers = pl.DataFrame(export_lf.select(pl.len()).collect())
    print(f"成功解析来自 {len(export_files)} 个文件的 {total_papers.item()} 条文献导出数据。")
    print(f"已保存至: {DATA_DIR / 'cnki_exports.parquet'}\n")

    # 将页面数据、导出数据合并，方便后续分析
    journal_infos_lf = pl.scan_csv(DATA_DIR / "CSSCI_index_2025.csv").select(
        pl.col("期刊名称").alias("current_source"),
        pl.col("学科名称").alias("discipline"),
    )

    merged_data = (
        export_lf.join(
            page_lf.select(
                "join_year",
                "clean_title",
                "citations",
                "downloads",
                current_source=pl.col("source"),
            ),
            on=["current_source", "join_year", "clean_title"],
        )
        .join(journal_infos_lf, on="current_source", how="left")
        .drop("clean_title", "join_year")
    )
    merged_data.sink_parquet(DATA_DIR / "cnki_data.parquet")

    total_papers = pl.DataFrame(merged_data.select(pl.len()).collect())
    print(f"成功合并页面数据和导出数据，共 {total_papers.item()} 条匹配记录")
    print(f"已保存至: {DATA_DIR / 'cnki_data.parquet'}\n")

    with pl.Config(tbl_rows=50):
        print("学科文章分布:")
        print(
            merged_data.select(pl.col("discipline").value_counts(sort=True))
            .unnest("discipline")
            .collect()
        )

    journals_count = pl.DataFrame(
        merged_data.unique("current_source").select(pl.len()).collect()
    )
    print(f"包含期刊数量: {journals_count.item()}")

    with_abstract = pl.DataFrame(
        merged_data.filter(pl.col("abstract").is_not_null()).select(pl.len()).collect()
    )
    print(f"包含摘要的文章数量: {with_abstract.item()}")

    with_keywords = pl.DataFrame(
        merged_data.filter(pl.col("keywords").is_not_null()).select(pl.len()).collect()
    )
    print(f"包含关键词的文章数量: {with_keywords.item()}")

    with_abstract_and_keywords = pl.DataFrame(
        merged_data.filter(pl.col("abstract").is_not_null() & pl.col("keywords").is_not_null())
        .select(pl.len())
        .collect()
    )
    print(f"同时包含摘要和关键词的文章数量: {with_abstract_and_keywords.item()}")
