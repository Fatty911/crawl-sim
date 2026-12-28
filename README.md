# crawl-sim — 四大运营商手机套餐资费爬虫

抓取中国联通 / 中国电信 / 中国广电 / 中国移动的北京及全国资费，经 Mihomo 轮换机场节点代理运行，
自动合并、过滤并发布到 GitHub Pages。

**在线站点：https://sim.jiucai.eu.org**

## 数据源

| 运营商 | 入口 | 抓取方式 |
|---|---|---|
| 中国联通 | `imgxx.client.10010.com/zifeizhuanquwt/` | 直接调用 `/queryTariffNew/*` API（POST form，无需登录） |
| 中国移动 | `h.app.coc.10086.cn/.../tariffZonePers.html` | 页面为 AES 加密 API，改用 Playwright 渲染 DOM |
| 中国电信 | `www.189.cn/tariffZone/` | 瑞数(Riversafe)反爬，需 `playwright==1.61.0` + 对应 chromium |
| 中国广电 | `m.10099.com.cn/costNotice/` | 直接调用 `/contact-web/api/goods/*` API（POST JSON） |

## 资费筛选

- 默认推荐要求在售、没有已知办理门槛、费用和月通用流量可比。套餐初始条件为每月不超过 69 元、至少 20 GB。流量包为每月不超过 30 元、至少 10 GB、每 GB 不超过 1 元。修改上限可以放宽结果。重置常用条件保留运营商、地区等核心选择。
- 全部资费可查询受限、预存、普通合约、待核、已下线等记录。明确购机绑定、校园专属宽带、可确认月租高于 200 元的产品不进入公开数据。按北京时间核对上下线日期，下线当天可见，页面跨日重新判断。
- 宽带的接入方式与上下行速度按同一网络匹配。手机通用流量和定向、地区、夜间、副卡、赠送、固定无线宽带分别标记。年包按总费用和同期流量计算单价，缺少计费或额度周期时保留原始数据供核对。预存返还金额单列。
- 三种视图各有独立筛选和最多五级排序。筛选历史仅保存在当前浏览器。详情显示资费依据、备案号、同系列档位、最近核验时间及运营商公示入口。
- 默认阈值和筛选控件见 [筛选配置](config/filter_conditions.json)。业务规则见 [计费与流量](scripts/tariff.py)、[分类](scripts/merge_data.py) 和 [发布与身份核对](scripts/catalog.py)。

## 采集、恢复和发布

生产采集由 AWS 的 [systemd 定时器](deploy/crawl-sim-aws.timer) 在每月 7 日、22 日北京时间 **09:30–10:30** 之间随机启动一次，时间以 10:00 为中心，每次重新抽取。若关机错过当次采集，开机时不自动补跑，避免夜间启动。手动采集使用 `systemctl start --no-block crawl-sim-aws.service`。通过 `journalctl -u crawl-sim-aws.service` 和 `/var/lib/crawl-sim/latest.json` 核对本批状态。旧 VPS cron 与 CNB 定时爬取已经退出。

- [AWS 协调程序](scripts/aws_sim.py) 检查部署提交与 GitHub、CNB 的 main 一致，读取已验证的全量基线及补采队列。部署目录为 `/opt/crawl-sim-releases/<提交号>`，由 `/opt/crawl-sim-current` 指向当前版本。升级时先验证代码与依赖，再切换软链接。
- 采集使用独立的非特权账户，系统只允许回环网络。唯一出口是汽车采集专用的 Mihomo（127.0.0.1:17890），沿用机场订阅与轮换策略。启动前校验运行配置、至少两个健康节点与空组拒绝策略。移动和电信交替使用 Chromium，联通、广电并行。采集进程不持有发布凭据。
- 每批原始数据保存在未公开的 GitHub Release 草稿。AWS 完成上传核对后，将草稿 ID、摘要和生产提交交给 CNB 的 `api_trigger`。CNB 仅负责离线合并、验收和发布。缺失批次或摘要、不同提交、超过四小时、基线已变化、四源全空时拒绝处理。显式设置 `REPLAY_VERIFIED=true` 可重发历史快照，保留原采集时间和 `replay` 标记。
- `dispatching` 或 `upload` 表示交接未确认，先按草稿 ID、摘要与 CNB 任务核对，禁止盲目重复提交。若已进入 `processing`，再次启动同一服务只会接续核验。主站与 Cloudflare 上的 `manifest.aws` 均记录生产提交与批次摘要。

1. 从完整的不可变 Release 读取上次公开全量。按运营商、地区、产品标识、适用人群、周期和渠道保留不同档位。不同证据发生冲突时保留各条记录，暂停推荐。
2. 单源中断、缺失地区、原来至少 10 条的地区剩余不足 65% 时，保留该运营商缺失的历史记录，最长距上次核验 35 天。保留记录标为历史并退出推荐。完整采集后允许移除下架产品。四源均无有效数据时停止发布。
3. 统一构建公开全量 `filtered.json`、推荐子集 `latest.json`、每个运营商最多 100 条的补采队列 `gaps.json`，以及记录各源数量、采集状态和文件摘要的 `manifest.json`。重发使用原始采集时间。CNB 处理与 GitHub 的重算入口共用该构建程序。
4. 在本地预览站逐页核对全部资费、推荐和宽带视图，以及详情中的备案号和公示链接。部署后对照清单核对数据、页面、脚本、样式和配置。GitHub Pages 使用对应版本的站点压缩包，CNB 另外核验 Cloudflare 和镜像站点。

## 本地调试（已配置 Mihomo 代理的环境）

```bash
pip install -r requirements.txt playwright==1.61.0
python -m playwright install chromium-headless-shell
python scripts/crawl_unicom.py --output data/unicom.json
python scripts/crawl_broadnet.py --output data/broadnet.json
# 电信/移动需 playwright==1.61.0 及对应 chromium
python scripts/crawl_mobile.py --output data/mobile.json
python scripts/crawl_telecom.py --output data/telecom.json
python scripts/merge_data.py --data-dir data --output data/merged.json
# 从已验证的全量快照生成本地预览，输出目录须为空
python scripts/prepare_pages_payload.py --input data/merged.json --site dist/preview
python scripts/verify_pages_ui.py --site dist/preview --output dist/check.json
node --test tests/pages_ui.test.js
```

## 运行凭据

- AWS 采集复用受管的 Mihomo 机场节点，不把订阅复制到项目。协调程序只从 systemd 凭据中读取 GitHub 与 CNB 的发布令牌。CNB 的 Codeberg 镜像发布仍使用原 `PROXY_SUBSCRIPTIONS`。
- `ACTION_PAT`：推送/触发工作流用 PAT（默认分支直接推送）
- AI 修复：`ZENMUX_API_KEY`（生成）、`NVIDIA_NIM_API_KEY`（评审）、`DMIT_PROXY_URL`（可选代理）
