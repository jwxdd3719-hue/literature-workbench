# 文献工作台 · Literature Workbench

在 Windows 上管理本地 PDF、整理研究主题、对照阅读中英文论文，并把读书笔记导出为 Markdown。

**2.2.3** · Windows 11 x64 · [下载安装包](https://github.com/jwxdd3719-hue/literature-workbench/releases/download/v2.2.3/LiteratureWorkbench-2.2.3-Windows-x64-Setup.exe) · [版本与校验文件](https://github.com/jwxdd3719-hue/literature-workbench/releases/tag/v2.2.3) · [从源码运行](#从源码运行)

![左右对照阅读，左侧为英文原文，右侧为中文译文](docs/images/reader.png)

> 三张截图均来自桌面应用。题录、作者和双语 PDF 为演示数据，译文为预先编写的示例。

## 第一次使用

1. 下载并运行 `LiteratureWorkbench-2.2.3-Windows-x64-Setup.exe`。安装程序未进行数字签名，下载后请核对发行页的 SHA-256。需要 Windows 11 x64（构建 22000 或更高）和 Microsoft Edge WebView2 Runtime。
2. 打开工作台，选择一个可写目录，点击「创建新文献库」。已有文献库可直接打开。**升级前请先备份**，本版会将旧库迁移至数据库版本 31，旧版可能无法再打开。请勿同时用两个版本打开同一库。
3. 点击「导入 PDF」，先选几篇论文。可以先跳过 AI 阅读笔记，直接搜索题名、打开原文、整理收藏夹。
4. 如需翻译，先安装包含 XeLaTeX 的 TeX 发行版，确认 PowerShell 能运行 `xelatex --version`。在「设置 → 模型连接」保存服务地址、模型和密钥，检查翻译模型与全文终审的绑定，再打开论文点击「生成译文」。

## 从一批 PDF 到一篇综述

以“供应网络中断后，哪些措施能缩短恢复时间”为例。先把相关论文放入同一收藏夹，再按风险传播、库存共享等主题筛选。精读时对照原文核实研究假设和结果，把可引用的结论及其适用条件记入笔记。

```mermaid
flowchart LR
    A[批量导入 PDF] --> B[核对题名与作者]
    B --> C[收藏夹和主题筛选]
    C --> D{是否精读}
    D -->|暂缓| E[归档或留待复查]
    D -->|是| F[阅读原文或左右对照]
    F --> G[核对参考文献]
    G --> H[编辑阅读笔记]
    H --> I[导出 Markdown]
```

### 文献库

用收藏夹组织项目，用研究主题跨项目检索。列表中可以查看中英文题名、作者、年份、分类和译文状态。组合筛选后，可针对命中的论文发起分析。

![文献库的主题树、组合筛选和论文列表](docs/images/library.png)

### 研究管理

在「领域与主题」中定义学科、方法、时间范围和排除方向。可以导入已有体系，也可以先分析未分类论文，在「分类审核」中检查建议。变更主题前可预览影响，通过「概览与历史」回看版本。分类体系支持 JSON、CSV、Excel 和 Markdown 等格式导出。

![研究管理中的领域树、主题详情与体系导入](docs/images/research.png)

### 翻译、校对和笔记

生成译文时，工作台按页面内容选择文本或图文模式，复用术语并在本机排版。可在「后台任务」查看进度。翻译中断和排版失败的处理方式不同。

```mermaid
flowchart TD
    A[生成译文] --> B[逐页翻译与保存]
    B --> C{页面是否译完}
    C -->|否| D[检查失败原因并继续翻译]
    D --> B
    C -->|是| E[本地 XeLaTeX 编译]
    E -->|成功| F[左右对照并核查图表和公式]
    E -->|失败| G[检查编译日志与 TeX 环境]
    G --> H[修复后重新编译]
    H --> E
    F --> I[人工校订并核对终审建议]
```

- **重新编译**适用于已译完的论文，无需重新翻译各页。扫描件没有文字层时，本地摘要提取可能失败。
- **阅读笔记**支持生成中文摘要，编辑标题、关键词和分析内容，按字段恢复初版。Markdown 导出使用编辑后的内容。引用前请回到原文核实数据及出处。

## 数据、费用与备份

原始 PDF 和数据库保存在所选文献库。使用外部模型生成笔记、分类、翻译或终审时，相关文本或页面图像可能发往所配置的服务商。请先确认论文允许外发，并在「额度与核账」检查费率及费用上限。

一键生成中若出现 TeX 语法错误，工作台可能向全文终审模型发送完整 TeX、报错摘要和相关片段，最多自动修复三轮，可能额外计费。手动本地重编接口不联网。

在「设置 → 备份与恢复」创建备份。将 ZIP 和同名 `.sha256` 文件一起保存到另一块磁盘。恢复时选择备份及目标目录，程序会创建新文件夹。备份含论文原件、数据库、导出文件和 TeX 素材，请妥善保管。

## 从源码运行

在 Windows PowerShell 中使用 Python 3.14 x64 和 WebView2。以下命令在仓库根目录运行，使用单独的开发配置目录。

```powershell
python -m venv .venv
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt -r requirements-dev.txt
.\.venv\Scripts\python.exe -m app.desktop_entry --profile .\tmp\dev-profile
```

运行离线测试和核对源码指纹。部分测试需要另备 PDF 样本，仓库不附带论文原件。

```powershell
.\.venv\Scripts\python.exe scripts/test_offline.py tests -q -rs --basetemp=tmp/pytest-run
.\.venv\Scripts\python.exe scripts/verify_preview.py --metadata
```

安装 Inno Setup 6 后构建并校验 Windows 安装包。如编译器未安装在默认位置，可向构建脚本传入 `-InnoCompiler` 指定 ISCC.exe 路径。

```powershell
.\scripts\build-desktop.ps1 -ReleaseDirectory tmp/release
.\.venv\Scripts\python.exe scripts/verify_preview.py tmp/release
```

桌面入口在 [app/desktop_entry.py](app/desktop_entry.py)，界面由 [模板](app/templates) 和 [JavaScript、CSS](app/static) 组成。[数据库迁移](migrations) 与 [测试](tests) 分开维护。部分模块的早期设计见 [架构说明](ARCHITECTURE.md)。

## 许可证

本项目采用 [GNU AGPL v3.0](LICENSE)。第三方依赖保留各自的许可证，详见 [第三方声明](THIRD_PARTY_NOTICES.txt)。
