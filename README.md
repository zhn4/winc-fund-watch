# winc-fund-watch（自选行情）

仿 LeekFund 思路实现的 Winc 代码插件：**在编辑器右侧独立面板展示自选基金、股票与指数行情**，并在状态栏显示简要涨跌。插件 ID 与 GitHub 仓库名均为 `winc-fund-watch`。

## 功能

- 右侧独立面板（`where: "panel"`），状态栏按钮或 `Ctrl+Alt+L` 打开/关闭。
- 自选代码设置项使用多行文本框，适合批量粘贴几十上百个代码。
- 仿照自选列表的紧凑版式：按市场分组（`A Stock` / `Index` / `Fund` / `Other`，附数量），每行「涨跌箭头 + 涨跌幅 + 左对齐价格/净值 + `[名称]`」，箭头与涨跌幅间隔约 10px；箭头用标准 `▲`/`▼`，上涨达到 2% 叠加为两个、下跌固定单个 `▼`，箭头、涨跌幅与价格按涨跌着色（涨红跌绿，平盘或无效数据不着色）。
- 分类「+ 添加」与「搜索添加」：点击后直接弹出 Winc 快速选择列表，无需额外输入弹窗，在列表中直接输入名称、代码或拼音过滤并选中即加入；候选目录（A 股、指数、基金）在后台预加载并缓存到 `%APPDATA%/winc/plugins/winc-fund-watch/catalog.json`，加入后自动持久化并立即刷新行情。
- 排序：每行末尾提供字符大小的 `↑` / `↓` 链接（无按钮边框与内边距），在同一市场分组内上移或下移（组内首项只显示 `↓`、末项只显示 `↑`）；点击后立即调整显示顺序，并把完整顺序写入 `watchlist.json` 的 `order` 字段，重启后仍保持。
- 删除：每行末尾的 `×` 链接可移除该标的（含插件设置里的默认标的），写入 `watchlist.json` 的 `removed` 字段，重启后不复现；通过「搜索添加」重新选中同一标的即可恢复。
- 导入 LeekFund：底部「导入 LeekFund」按钮通过系统文件选择器读取 `leek-fund.settings.json`，只导入本插件的 3 大分类——指数（`sh000xxx`/`sz399xxx`）、A 股（`sh`/`sz` 6 位）与基金（`leek-fund.funds` 6 位代码，转为 `fund:xxxxxx`），兼容 `leek-fund.stocks` 与 `leek-fund.stockPortfolio` 的分组顺序；港股、美股、期货、北交所、虚拟货币等不支持的代码自动跳过。导入为追加合并、去重并持久化。
- 状态栏摘要（最多展示 2 个标的），点击状态栏按钮可切换面板。
- 交易时段（北京时间周一至周五 09:30–11:30、13:00–15:00）按设置间隔轮询；休市不轮询，保留最近一次真实数据及其时间戳。
- 可选 HTTP 代理中继地址，适配公司网络拦截行情域名的情况。

## 依赖与权限

- **Windows 无需安装 Python**：主进程已用 PyInstaller 打包为插件自带的 `fund-watch.exe`（由 `main.py` + `provider.py` 编译，仅用 Python 标准库），不依赖系统 PATH，也不会命中 Microsoft Store 的 `python` 应用执行别名。
- macOS / Linux 开发时仍可直接运行 `main.py`，需要 Python 3.10+。
- 权限：`process` 仅声明 `${plugin:dir}/fund-watch.exe`（Windows）与 `python3`（其他平台），用于启动主进程；不申请 `file` 权限、不修改工作区文档。导入文件通过 `winc/chooseFile` + `winc/readFile` 由用户选择并单次授权读取，不开放全局文件访问。通过「搜索添加」新增的标的及排序结果由主进程保存在插件自有配置 `%APPDATA%/winc/plugins/winc-fund-watch/watchlist.json`（macOS/Linux 为 `~/.config/winc/plugins/winc-fund-watch/watchlist.json`），其中 `watchlist` 为新增标的、`order` 为完整显示顺序、`removed` 为已删除标的，与设置里的 `watchlist` 合并去重。
- 重新构建 Windows 主进程：`python -m PyInstaller --onefile --console --clean --name fund-watch --distpath . main.py`

## 自选代码格式

既可以在插件设置 `watchlist`（多行文本框）中每行填一个代码，或用逗号、空格、分号分隔，也可以直接点面板里的分类「+ 添加」或底部「搜索添加」搜索后加入。代码格式：

| 写法 | 含义 | 数据源 |
|---|---|---|
| `sh600519` | 沪市股票（示例：贵州茅台） | 新浪财经 `hq.sinajs.cn`，实时/延时行情 |
| `sz000001` | 深市股票（示例：平安银行） | 新浪财经 |
| `sh000001` / `sz399001` | 指数（示例：上证指数 / 深证成指） | 新浪财经 |
| `fund:000001` | 场外基金（示例：华夏成长混合） | 天天基金 `api.fund.eastmoney.com/f10/lsjz`，最新披露单位净值（通常为 T-1） |

数据源均为公开 HTTP 接口，可能带防盗链或频率限制，也可能随时变更；请求超时 6 秒，失败时该行显示错误原因，**不会填入虚构数值**。

## GitHub 仓库与安装

仓库名：`winc-fund-watch`（`https://github.com/<owner>/winc-fund-watch`）。

- **从 Git URL 安装**：Winc「设置 → 插件 → 添加插件」中粘贴仓库地址，选择仓库根目录即可（插件清单位于 `plugin.json`）；从 Git 地址安装的插件会跟随默认分支检查更新。
- **从 ZIP 安装**：在仓库 Releases 下载 `winc-fund-watch-<version>.zip`，通过「添加插件」选择该压缩包。
- **仓库维护提示**：`fund-watch.exe` 约 7.8 MB，建议加入 `.gitignore`，随 Releases 分发 Windows 预编译程序；源码中保留 `main.py` 与 `provider.py` 以便审计和跨平台运行。重新构建命令见上文。
- **从旧 ID 升级**：插件 ID 由 `acme.fund-watch` 改为 `winc-fund-watch` 后，配置目录同步变更；首次启动会自动把旧目录中的 `watchlist.json`（自选、排序、删除记录）与 `catalog.json` 迁移到新目录，不会丢失数据。升级后请在 Winc 插件列表中移除旧的 `acme.fund-watch`，避免两个同名面板并存。

## 本地调试

```bash
# 在仓库根目录下检查清单并打包
winc plugin check winc-fund-watch
winc plugin pack winc-fund-watch -o winc-fund-watch.zip
```

在 Winc 中打开「设置 → 插件 → 添加插件 → 加载开发插件」，选择本目录，批准 `${plugin:dir}/fund-watch.exe` 进程权限并启用；点击状态栏「行情」按钮或按 `Ctrl+Alt+L` 打开面板。开发插件优先于同 ID 的已安装插件。

## 已知限制（MVP）

- 使用原生节点树渲染，没有 Webview/HTML/CSS，K 线、大盘云图等需自行生成 SVG；Winc 原生 `table` 单元格不支持颜色，因此行情表用等宽 `text` 的 `spans` 实现，分组为静态展示（暂不支持折叠），请求失败原因显示在列表底部提示行。Winc 原生节点不支持列表行之间的鼠标拖放（`box.drop` 仅接收从系统拖入的文件路径），也没有页面节点的右键事件或自定义右键菜单，因此排序与删除采用每行 `↑` / `↓` / `×` 行内链接；真拖拽或右键菜单需要用 `canvas` 自绘并接管指针事件。
- Winc 快速选择列表单次最多 1000 项，因此候选目录取 A 股成交额前 900（新浪财经活跃榜）、37 个常用指数（内置清单）与基金代码前 900（天天基金，含拼音缩写）；未在列表中的标的仍可在插件设置 `watchlist` 中手动添加代码。
- 不包含 LeekFund Pro 的登录、分组同步、资产管理、快讯与 AI 能力。
- 发布到 Winc Registry 的社区代码插件需按规范提供 `main.binaries` 分平台预编译包及 SHA-256；本地开发插件可直接以 Python 脚本运行。

## 免责声明

本插件仅作公开行情数据辅助展示工具，不提供任何投资建议。市场有风险，投资需谨慎；因网络延迟或第三方数据源引起的误差，插件不承担法律责任。

## License

MIT
