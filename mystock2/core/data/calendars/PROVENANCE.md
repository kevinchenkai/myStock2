# 交易日历数据来源

`HK.csv`、`US.csv` **逐字节拷贝**自 V1 仓库 `kevinchenkai/myStock`（提交 `ca16e31ad8f78b23e2ceabbd58dba0a01b55e35e`）的 `mystock/ml/calendars/`，版本标识 `pmc-5.1.3-xhkg-4.11.1-2020-2027-cas-weather-v3`，覆盖 2020-01-01 至 2027-12-31。

- 生成方式（V1 记录）：pandas-market-calendars 5.1.3 / exchange-calendars 4.11.1；并按 HKEX 公告剔除 2023-09-01、2023-09-08 两个全日休市日；2027 年的休市与半日市按 NYSE 与 HKEX CT/077/26 核对。
- 列：`date,open,close,deadline,final_at,break_start,break_end`，时间均为 UTC。**`deadline` 与 `final_at` 是 V1 自己的协议字段（HK 09:00、US 09:30 ET 决策截止；收盘后 5/15 分钟终值缓冲），V2 不使用**：V2 的项目截止由协议配置给出（实施方案 §6.5：HK 08:30 HKT、US 09:00 ET），见 `mystock2/core/calendars.py`。
- **不是对所有历史恶劣天气休市的完整认证**；缺行情不得用来推断休市（V1 README 同此约定）。日历到期前须按交易所公告核验并更新，到期后查询失败关闭。
- 本目录文件保持与 V1 一致，更新时新增版本并同步 `CALENDAR_VERSION`、测试与本文件，不原地改写。M0a 预审将复核其来源与恶劣天气处理。
