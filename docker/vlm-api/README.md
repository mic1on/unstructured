# 在现有 Unstructured API 中启用 VLM

从 fork 根目录构建。此派生镜像安装本地 fork 的 wheel，保留官方 `prepline_general` 路由、鉴权、默认策略和启动命令，不需要另写 HTTP 服务。基镜像固定为 API `0.1.16` 的 manifest digest；升级基镜像时要重新验证 `api.patch` 和依赖差异。

```sh
docker build -f docker/vlm-api/Dockerfile -t unstructured-vlm-api:local .
docker run --rm --network none --entrypoint python \
  -v "$PWD/docker/vlm-api/smoke.py:/tmp/vlm-smoke.py:ro" \
  unstructured-vlm-api:local /tmp/vlm-smoke.py
```

离线冒烟在一个临时容器里启动现有 HTTP 应用和合成 Jobs 服务；不接触真实业务文件或第三方额度。它检查策略枚举、默认不调用、三页 PDF 的数据与回填、PDF/PPTX 同图缓存、整份字节、失败不重提和原 API 的多文件 CSV 输出。

### Fork 的发布流程

功能分支的 PR 目标是 `mic1on/unstructured:main`。`VLM API` 工作流只在这个 fork 运行：用合成样本测试 SDK，在原生 Linux amd64、arm64 上各自构建并断网验证镜像。PR 和普通 main 推送不会发包。合并后，在已验证的 main 提交上创建并推送 `vlm-vX.Y.Z` 标签（如 `vlm-v0.1.0`）。标签工作流重新验证，将同一批测试通过的镜像发布为 `ghcr.io/mic1on/unstructured-vlm-api:X.Y.Z`；其 `publish` 作业摘要给出多架构 manifest digest。不要移动已发布标签。部署时固定 `ghcr.io/mic1on/unstructured-vlm-api@sha256:…`，回滚时恢复上一组 SDK 版本和镜像 digest。

引擎镜像版本独立于 `unstructured.__version__`：保留上游 Python 包名用于兼容，不发布到官方 PyPI 或 Quay，不使用 `latest`。首次使用 GHCR 时核对包的可见性和部署端拉取权限；容器内的飞桨 Token 和识别缓存都不属于构建产物。

### 部署与调用

先在部署环境中设置 `UNSTRUCTURED_VLM_ENDPOINT`（完整的 Jobs URL）、`UNSTRUCTURED_VLM_MODEL` 和所需的 `UNSTRUCTURED_VLM_TOKEN`。这些是**部署端**参数，不是可由请求方覆盖的表单字段。独立运行试用可绑定一个不同的本机端口，无需停止原容器：

```sh
docker run --rm -p 127.0.0.1:18080:8000 \
  -e UNSTRUCTURED_VLM_ENDPOINT -e UNSTRUCTURED_VLM_MODEL -e UNSTRUCTURED_VLM_TOKEN \
  -e UNSTRUCTURED_VLM_RESULT_HOSTS -e UNSTRUCTURED_API_KEY \
  unstructured-vlm-api:local

curl --fail-with-body http://127.0.0.1:18080/general/v0/general \
  -H "unstructured-api-key: $UNSTRUCTURED_API_KEY" \
  -F files=@mixed.pdf -F strategy=vlm_enrich -F coordinates=true
```

- `vlm_enrich`：仅识别 PDF/DOCX/PPTX 中安全可见的图片或独立 PNG/JPEG 的可见像素。Word 的复杂图片由当前容器的 `soffice` 离线排版，需安装与源文档匹配的字体；隔离/渲染不可用会保留 `unsafe`，不要求给容器添加特权。`vlm`：整份 PDF/PNG/JPEG 提交到配置的服务。省略策略或使用 `auto` 不启用新识别。
- 小图过滤只在 `vlm_enrich` 生效：`UNSTRUCTURED_VLM_MIN_IMAGE_WIDTH`、`UNSTRUCTURED_VLM_MIN_IMAGE_HEIGHT` 和 `UNSTRUCTURED_VLM_MIN_IMAGE_PIXELS` 默认都是 `0`。任意一边或像素面积低于阈值时保留原位并记录 `below_image_size_threshold`，不请求 provider、不写缓存。PDF 会在按嵌入图分辨率裁剪渲染前先检查可见尺寸；`vlm` 整份模式不应用这些阈值。
- `UNSTRUCTURED_VLM_ALLOW_UNVERIFIED` 默认关闭。开启后，混合模式下安全隔离失败的 PDF 图片区域不再保留 `visible_region_unverified`，而是把该区域的**页面可见像素**裁剪后送模型；裁剪可能包含覆盖在图片上的文字、线条、水印或有外观的批注。仅限无旋转、标准裁剪框页面，小图过滤仍然优先；识别结果会带 `verified_region=false` 便于审计。
- 缓存默认只在一次调用内去重。若要跨文档或重启后命中，在上述 `docker run` 里额外传入 `-e UNSTRUCTURED_VLM_CACHE_DIR=/home/notebook-user/.cache/vlm -v vlm-cache:/home/notebook-user/.cache`。缓存可能包含文档内容，不要在不互信的租户之间共享。
- 在容器外提供服务时启用 `UNSTRUCTURED_API_KEY`，仅允许可信用户使用付费识别。结果下载跨主机时需部署方显式允许 HTTPS 结果主机；不要盲目信任第三方返回的任意地址。
- 两种策略不走 API 端的 PDF 并行拆分。fork 的 `partition_via_api` 也禁用客户端拆分及请求重试；直接使用官方生成的 `unstructured-client` 时要显式传 `split_pdf_page=False` 和 `retries=None`，否则在到达本服务之前就可能发生拆分。请勿让外部代理重试识别 POST。
- 不支持的格式返回 400；VLM 配置错误返回 503；整份识别的服务失败返回 502。局部识别失败由分区器在原位保留 `Image`。有页码和区域坐标时，可以用既有的 `coordinates=true` 请求保留坐标；这不影响识别策略。
- provider 在 INFO 级别记录每次 VLM 调用的范围、媒体类型、字节数、模型和端点，以及提交、轮询、完成和结果下载耗时。日志不包含 Token、Authorization、图片内容或带凭据的结果 URL；读取缓存成功时不会产生 provider 请求日志。

### 镜像依赖

保留官方镜像的 LibreOffice、spaCy 模型、视觉模型与自编译 OpenCV；仅替换 fork 的 wheel 及与它不兼容或缺失的依赖（Python 3.12、Linux arm64/amd64 wheel 哈希锁定）。官方 API 代码的 pandas 要求为 3.x，而 fork 的 CSV/XLSX 要求 `<3`，因此派生镜像使用 `pandas==2.3.3` 并验证原有 CSV 接口。`docker/vlm-api/runtime-requirements.txt` 的发布版本及哈希来自 fork 的 `uv.lock`。
