# 知网爬虫 / CNKI Scraper

本项目存档了个人学习过程中写的两个脚本，使用 [CloakBrowser](https://github.com/CloakHQ/cloakbrowser) 作为浏览器，使用 [Playwright](https://playwright.dev/) 作为浏览器自动化工具，接入了[云码平台](https://www.jfbym.com)作为验证码处理平台，可无头运行。

需自行准备具有下载权限的账号或网络环境、云码平台账户或其他验证码处理方案。

仅供个人代码存档和科研参考，运行速度较慢。

## export-metadata

当时用来逐期刊导出元数据，搜索每个期刊，然后逐年导出该期刊的所有文献元数据。通过选中文献后的“导出-自定义”功能导出想要的摘要。这一步会触发点选文字验证码。导出后的文献信息需要清洗处理。

## download-caj

当时用来下载“年鉴”版块中的“政府工作报告”。逐年检索，保存页面元数据的同时依次点击下载按钮下载 caj 文件。下载会触发滑块验证码。

下载完成后使用知网官方的“全球学术快报”软件将 caj 转为 PDF，然后使用 [MinerU](https://mineru.net/) 将 PDF 提取为 Markdown 文本格式。
