# 两种 VLM 解析模式

已知是扫描件，选 `vlm`；来源不确定或有图有文，选 `vlm_enrich`。结果仍然是按阅读顺序排列的 `list[Element]`，不会改写原文件。这里只扩展 Unstructured，Dify 兼容包 `document-extractor.parse()` 的路由与返回值不变。

| 意图 | Python | HTTP multipart 的 `strategy` | 发给模型的内容 |
|---|---|---|---|
| 原有本地解析 | `partition(path)` | 不传或 `auto` | 不启用本功能，不请求 VLM |
| 按需：PDF、DOCX、PPTX、PNG、JPEG | `partition(path, vlm=vision)` | `vlm_enrich` | 每个能够安全隔离的可见图片；扫描页作为图片，独立图片也按可见像素查缓存 |
| 整份识别：PDF、PNG、JPEG | `partition(path, strategy="vlm", vlm=vision)` | `vlm` | 原始完整文件，包括本地阅读时可能看不见的内容 |

## Python SDK

从本 fork 安装 `pip install '.[vlm]'`，不必创建应用、注册全局图片插件或加载本地视觉模型。系统文件类型检测仍沿用 Unstructured 的依赖，例如 libmagic。

```python
from unstructured.partition.auto import partition
from unstructured.vlm import FileCache, PaddleJobs, VLM

vision = VLM(provider=PaddleJobs.from_env(), cache=FileCache(".cache/vlm"))
mixed = partition("说明书.pdf", vlm=vision)
slides = partition("培训材料.pptx", vlm=vision)
scan = partition("扫描合同.pdf", strategy="vlm", vlm=vision)
```

也可以只传 `strategy="vlm_enrich"` 或 `strategy="vlm"`，由部署配置创建 provider 和可选缓存。不配置持久缓存仍会在单次解析内去重。只设置环境变量、不传策略或 `vision`，不会开始调用 VLM。没有单独的表格或 OCR 开关。

## 模型与缓存

- `PaddleJobs` 是一个同步适配器：提交原文件或 PNG → 查询同一个任务直到完成或超时 → 下载 JSONL。在提交状态不明时不自动重提。`UNSTRUCTURED_VLM_ENDPOINT` 指向完整 Jobs 端点（可用同协议内网服务），`UNSTRUCTURED_VLM_MODEL` 选择模型，`UNSTRUCTURED_VLM_TOKEN` 仅用于提交和查询。默认 AI Studio 端点需要显式提供 Token。
- 默认只下载与 Jobs 端点同源的结果。官方 AI Studio Jobs 允许其受控的 `paddleocr-store*.bj.bcebos.com` 结果桶；其他端点若返回不同主机，部署方在 `UNSTRUCTURED_VLM_RESULT_HOSTS` 指定逗号分隔的精确 HTTPS 主机（含必要端口）。下载不携带 Token，不跟随重定向。不要把凭据或敏感选项放进 provider 的 `identity`。
- 自定义 provider 实现 `identity` 和 `recognize(request) -> list[VLMBlock]`。`request.scope` 是 `image` 或 `document`，另有 `media_type` 和 `content`。返回按阅读顺序排列的块；`page` 从输入的第 1 页起算；`[]` 表示**明确识别成功、无可读内容**，遇到错误请抛异常。原位回填和缓存由公共层完成。
- 图片键基于最终发送的 RGB 像素与尺寸；整份键基于原始文件字节。键还区分模式、媒体类型、provider、模型、识别配置与结果映射版本。同图在 PDF 和 PPTX 中最终像素一致才会命中，变裁剪或模型会重新识别。缓存不含原图、来源文件名或这次出现的页码；每次回填时重新赋予位置。
- `FileCache` 或环境配置 `UNSTRUCTURED_VLM_CACHE_DIR` 才启用跨文件复用。其他后端只需实现 `get(key)`、`set(key, blocks)`。失败不写入缓存；本次文档再次遇到失败的同一张图不会自动重新提交，下次显式解析可以再试。缓存含识别出的业务内容，应放在受限目录，按信任域隔离。无异步队列或跨请求锁；同时处理相同冷缓存输入时，不承诺合并收费请求。

## 混合模式的输出边界

- **PDF：** 保留原生正文和页码；只将可验证的可见图块送识别。页上有正文也照样处理图片。隐藏 OCR 层不与同区域成功的识别结果重复输出；无法识别时保留已有文字。矢量绘图、原生表格并不会仅因为复杂而被截屏外发。
- **DOCX：** 在段内、单元格中追踪图片；原生表格不重复输出，格内图片结果带行列与段内位置。不能从 XML 安全判断时，仅在本地用隔离的 `soffice` 对原版式排版一次，按临时的不可见标识对应到带标签 PDF 的具体图像对象。不按图片顺序猜位置，不改表格宽度或删遮挡。在最终页面图、关闭目标图的页面图、只绘目标图的页面图之间比较；只保留既由该图贡献又不含其他对象颜色的像素，其余填白。`vlm_source.rendered_page` 是 LibreOffice 的实际渲染页，不替代 Word 的原始逻辑位置。没有离线渲染环境（macOS 的 `sandbox-exec` 或 Linux 的 libseccomp / Bubblewrap）、未嵌入的图、没有可验证像素等情况会保留 `unsafe` 和 `vlm_source.skip_reason`。临时排版文件不联网、不进缓存，版式取决于本机字体。
- **PPTX：** 每次按幻灯片、形状位置回填，能安全确认的组合和裁剪图也参与识别。**PNG/JPEG：** 独立单帧图按显示方向、最终可见像素走 `image` 缓存，与整份原字节走 `document` 缓存隔离。
- 不拉取外链，不直接发送 Office 媒体包的未裁原图。旋转、遮挡、特殊布局或文件结构使可见区域无法确认时，宁可跳过；不悄悄升级为整页或整文件上传。图片结果保留 `metadata.vlm_source`（适用时）、已有页码/区域位置及 `metadata.vlm_status`：`recognized`、`no_content`、`failed` 或 `unsafe`。
- 文字、标题、公式与结构化表格保留为对应的原生元素；表格结构放在 `metadata.text_as_html`。只有 Markdown 就作为可读文本保留，不虚构模型未提供的子块坐标。无字图不生成图说，单图失败不拖垮整份解析；整份模式失败则明确报错。元素回填之后才执行 `chunking_strategy`。

## 本地验证与 HTTP

参见 [派生镜像与离线 HTTP 冒烟](../../docker/vlm-api/README.md)。原版 `unstructured-api:latest` 不认识这两个策略；需要派生镜像，但不用新建服务或改变 `POST /general/v0/general` 路径。默认镜像和真实采购文件不用于外部付费测试。

在测试环境中运行 `python -m pytest -q test_unstructured/partition/test_vlm_*.py`。三页合成 PDF 的验收是：纯文字页零调用、混排页只送一张图、扫描页只送本页；同像素放入第二份 PPTX 后仍原位回填，启用共享缓存后不新增调用。显式整份模式则只提交一次完整 PDF。
