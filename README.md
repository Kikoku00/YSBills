# YSBills

面向 **iOS a-Shell** 的个人收支记账工具：本地 SQLite + 内置 HTTP 服务 + `internalbrowser` 图形界面，无需越狱、无需外网账号。

架构参考 [BariStore](https://github.com/barismd/BariStore)（本地服务 + 浏览器界面）。

**当前版本：1.6.0**

---

## 功能概览

| 模块 | 能力 |
|------|------|
| **账本** | 收入 / 支出、分类、备注、按日分组列表 |
| **界面** | iOS 风格液态玻璃 UI、深浅色主题、浮动 Dock + 右下角记一笔 |
| **筛选** | 今天 / 本周 / 本月 / 本年 · 类型 · 分类 · 搜索 |
| **统计** | 结余、本月/本周支出、今日支出、日均、分类占比、月度预算进度 |
| **多货币** | 本位币 + 交易币种、实时汇率换算并锁定入账汇率 |
| **识图记账** | 配合 iOS 快捷指令 OCR，解析金额/分类并确认入账 |
| **命令行** | `ysbills add / list / stats / ocr / export / rates` |
| **数据** | CSV 导入导出、删除可撤销、与原版 `bills.py` 共用 `account.db` |

---

## 环境要求

- [a-Shell](https://apps.apple.com/app/a-shell/id1473805438) 或 a-Shell mini（iOS）
- 系统自带 Python 3（a-Shell 已内置）
- 图形界面依赖 a-Shell 的 `internalbrowser`
- 汇率刷新需要网络；离线时使用本地缓存

也可在桌面端用普通浏览器打开本地地址（调试用）。

---

## 快速开始

### 1. 放入文件

将以下文件放到同一目录（例如 iCloud/`Documents` 或 a-Shell 可访问目录）：

```text
bills_gui.py    # 主程序
bills           # 命令行启动 / 安装脚本
README.md
```

### 2. 运行图形界面

```bash
python bills_gui.py
# 或
python bills_gui.py gui
```

程序会启动本地服务并尝试打开 `internalbrowser`。在 a-Shell 中按 **Ctrl+C** 结束。

### 3. 安装为 `ysbills` 命令（推荐）

```bash
cd ~/Documents          # 改成你的实际目录
sh bills --install
export PATH="$HOME/Documents/bin:$PATH"
```

之后可直接：

```bash
ysbills              # 打开图形界面
ysbills help         # 命令帮助
```

安装脚本会同时创建兼容命令 `bills`。若重启终端后找不到命令，重新执行一次 `export PATH=...`，或写入 a-Shell 启动配置。

---

## 图形界面说明

- **右下角 ＋**：记一笔（类型、金额、币种、分类、备注）
- **左下 Dock**：账目 ↔ 设置
- **左上「识图」**：OCR 文本解析记账
- **点按列表条目**：编辑；右侧 **×**：删除（可短暂撤销）
- **设置**：主题、本位币、显示符号、预算、排序、导入导出、使用教程

设置页内置折叠教程，覆盖安装、界面、汇率、快捷指令、CLI 与数据文件说明。

---

## 命令行

```bash
ysbills                         # 图形界面
ysbills add 28.5 -c 餐饮 -n 美团
ysbills add 12 -u USD -c 购物   # 外币
ysbills add 100 -t 收入 -c 工资
ysbills list 20                 # 最近 20 条
ysbills stats                   # 汇总
ysbills ocr                     # 解析 ocr_inbox.txt（仅预览）
ysbills ocr-save                # 解析并入账
ysbills export                  # 导出 CSV
ysbills rates                   # 刷新并显示汇率
ysbills help
```

`add` 选项：

| 选项 | 含义 | 默认 |
|------|------|------|
| `-t` | `支出` / `收入` | `支出` |
| `-c` | 分类 | `其他` |
| `-n` | 备注 | 空 |
| `-u` | 币种 ISO（如 `USD`） | 本位币 |

未安装命令时：

```bash
python bills_gui.py <子命令>
```

---

## 多货币与汇率

1. 在 **设置 → 本位币** 选择统计用币种（如 `CNY`）。
2. 记一笔时选择 **交易币种**，输入金额后会显示换算预览。
3. 入账时写入 `currency` + `rate`，**历史记录按入账汇率锁定**，不随后续行情变化。
4. **刷新汇率**：设置中手动刷新；默认约 1 小时缓存（`rates_cache.json`）。
5. 汇率源：优先 Frankfurter（ECB），失败则尝试备用接口。

「显示符号」（¥ / $ 等）仅影响界面展示，可与本位币分开设置。

---

## 快捷指令截图记账

a-Shell 内不做重型本地 OCR，推荐用 **系统快捷指令识字**，YSBills 负责解析与入账。

### 推荐流程

1. 快捷指令：截屏或选择照片  
2. 动作：**从输入提取文字**  
3. 动作：**存储文件** → 与本程序同目录，文件名：

   ```text
   ocr_inbox.txt
   ```

4. 运行 YSBills → **识图** → **读取收件箱** → 检查并确认记账  

也可将文字拷贝到剪贴板，在识图页粘贴。

```bash
ysbills ocr          # 预览解析结果
ysbills ocr-save     # 解析并直接入账
```

解析会尝试识别：实付/合计等金额、收支类型、分类关键词（美团、滴滴等）、币种与备注。

---

## 数据文件

均位于与 `bills_gui.py` 相同的目录：

| 文件 | 说明 |
|------|------|
| `account.db` | SQLite 账本（可与原版 `bills.py` 共用） |
| `settings.json` | 主题、本位币、预算、排序等 |
| `rates_cache.json` | 汇率缓存 |
| `export_bill.csv` | 导出 / 导入用 CSV |
| `ocr_inbox.txt` | 快捷指令 OCR 收件箱 |

备份：复制整个目录即可。

### CSV

导出列包含：收支类型、分类、金额、币种、汇率、本位金额、备注、时间。  
设置中可 **导入 CSV**（追加，不清空已有数据）。

---

## 项目结构

```text
.
├── bills_gui.py      # 主程序（服务 + 界面 + CLI）
├── bills             # a-Shell 启动 / 安装脚本 → ysbills
├── README.md
├── account.db        # 运行后生成
├── settings.json
├── rates_cache.json
├── export_bill.csv
└── ocr_inbox.txt
```

单文件 Python，无第三方依赖（标准库即可）。

---

## 安全说明

- 服务仅监听 `127.0.0.1`，每次启动使用随机路径密钥。
- 数据全部保存在本机，不上传云端。
- 请勿把 `account.db` 提交到公开仓库。

---

## 常见问题

**Q: 打开后是空白页？**  
确认 a-Shell 中 `internalbrowser` 可用；看终端打印的本地 URL 是否被拦截。可尝试手动在浏览器打开该地址（仅本机）。

**Q: 删除只有取消？**  
已改用应用内确认框，请使用最新 `bills_gui.py`。

**Q: 汇率一直失败？**  
需网络；失败时会尽量用缓存。可在设置中点「刷新汇率」查看来源与时间。

**Q: 和原版 `bills.py` 冲突吗？**  
共用 `account.db` 表结构；本程序会自动迁移增加 `currency`、`rate` 等列，一般可共存。重要数据请先备份。

---

## 致谢

- 架构思路：[BariStore](https://github.com/barismd/BariStore)
- 汇率：Frankfurter（ECB）等公开接口

---

## License

按个人使用需要自行约束。若公开分发，请自行补充许可证声明。
