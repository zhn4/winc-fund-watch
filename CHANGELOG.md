# Changelog

## 0.1.6

- 设置项「自选代码（`watchlist`）」启用 `multiline`，在 Winc 设置页显示为多行大文本框，便于批量粘贴；解析兼容换行、逗号（中英文）、分号与空白分隔。

## 0.1.5

- 插件 ID 与配置目录统一为 `winc-fund-watch`（对应 GitHub 仓库名）；首次启动自动从旧目录 `acme.fund-watch` 迁移 `watchlist.json` 和 `catalog.json`，已有自选、排序与删除记录不丢失。
- README 补充 GitHub 仓库、Git URL / ZIP 安装与升级说明。

## 0.1.4

- 新增「导入 LeekFund」：通过系统文件选择器读取 `leek-fund.settings.json`（单次授权，无需 file 权限），只导入指数 / A股 / 基金 3 大分类，按源顺序合并去重并持久化。

## 0.1.3

- 新增行尾 `×` 删除入口：可移除任意标的（含设置里的默认自选），顺序与删除状态持久化到 `watchlist.json` 的 `order` / `removed` 字段，重新搜索添加可恢复。

## 0.1.2

- 排序入口由方形 `button` 改为字符大小的 `link`（保留相同的点击 id 与排序逻辑），减小行尾占用、不影响列对齐。

## 0.1.1

- 新增行内排序：同一分组内可用 `↑` / `↓` 按钮上移或下移，顺序持久化到 `watchlist.json` 的 `order` 字段并在重启后恢复。
- 点击排序后立即调整显示顺序，再按需刷新行情。

## 0.1.0

- Initial MVP: native Winc side panel (`where: "panel"`), status bar summary, watchlist settings, trading-hours polling.
- Data providers: Sina quotes for A-share stocks and indices, Eastmoney latest unit NAV for open-end funds.
