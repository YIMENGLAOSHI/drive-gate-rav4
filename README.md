# drive-gate（RAV4 实测档案 · 影子模式 · LLM 只建议）

一句话：**把有出处的物理量送进车里跑判定，把大模型留在只能说话的位置。**

## 为什么是 RAV4，不是别的车

不留实验通道——只用**已经有真实物理数据**的车型。三个条件同时满足的只有它：

| 条件 | RAV4 | Ram 1500 / TRX | Ford F-150 |
|---|---|---|---|
| ACC + 车道居中是否标配 | **标配（TSS）** | **选装**（随 Advanced Safety Group / M1 包） | 选装 |
| 公开行驶数据段数（MIT 数据集） | **11,387** | 4,086 | 1,354 |
| 公开仪器实测（制动/横摆/整备） | **有，且两条独立互证** | 需另行取证 | 需另行取证 |

Ram 那条要特别说明：TRX 的 ACC 是配置包依赖项，不能假设存在。

## 数据来路（每条都能自己复算）

- 70–0 mph = 179 ft、100–0 mph = 367 ft、滑移圆 0.80 g、整备 3875 lb、盘径、轮胎、拖挂 3500 lb：Car and Driver 仪器测试表（2026 RAV4 Limited AWD / Woodland PHEV）
- 由制现实算：`a = v²/(2d)` → **8.973 m/s²**（μ=0.9146）；100–0 那条独立给 **8.933 m/s²**，差 **0.45%**。两条互证才敢用
- 行驶段数：`commaai/commaCarSegments`（MIT）`database.json`

未测的一律写 `null`，不填经验值：湿滑/砂石/积雪 μ、满载质量、制动热衰减、实车反应时间。`null` 会让内核标 `absent`，而不是假装考虑过。

## 三道硬门（都有反向对照测试）

1. **来路门** `drive_gate/profile.py`：`measured.*` 没有 `source` 或 `derivation` → 拒绝装载；裸数字、`kind=from_experience`、像占位整数的 0.80/1.00 一律挡下。建仓第一天它就把我自己漏写出处的一条拦住了。
2. **来源头门** `drive_gate/shadow.py`：输入记录第一行必须带 `{"header":true,"source":"can|device",...}`，否则拒跑。`source` 非车端时回执自动标 `data_class":"fixture"`，演示件不可能冒充车端数据。回执逐帧哈希链接，篡改一帧指纹即变（`tests/test_shadow_receipt.py` 含正向对照：未篡改时逐帧可复算）。
3. **非执行门** `drive_gate/advisor.py`：模型输出只保留 `advisory_text` 与 `requested_action`；出现 `payload`/`brake_pct`/`steer_deg`/`a_target_frac` 等执行字段 → 丢弃并记账；`requested_action` **只允许更保守**，反向放松直接拒绝。再用 `verify_non_executive()` 跑带/不带建议两次内核，断言执行语义（payload、a_target_frac、lane、动作级）完全相同——这是机器证明，不是口头承诺。建议车道 `lane="slow_advice"` 由内核结构保证 `payload={}`。

## 自动适配任意车（不假设任何人有车）

前面那套是"某台车的实测档案"。真正能用的是这条通路：**给一个平台代码或一个 VIN，生成档案**，参数全部来自一手机器可读数据，不针对某台车猜配置。

```bash
git clone --depth 1 https://github.com/commaai/opendbc.git   # MIT
python tools/auto_profile.py --list                    # 解析到 206 个平台，其中 81 个标明需选装包
python tools/auto_profile.py HYUNDAI_IONIQ_5           # → vehicles/hyundai_ioniq_5.json
python tools/auto_profile.py --vin <17位VIN>            # 先 vPIC 解码，再对到 opendbc 平台
```

三个来源，各自能查：

| 拿什么 | 来源 | 说明 |
|---|---|---|
| 轴距 / 转向比 / 质心前移 / **最低转向车速** / 最低激活车速 / 胎刚系数 / DBC 名 | `opendbc/car/*/values.py` 的 `CarSpecs`（AST 解析，档案里记 `文件:行号`） | MIT，一手工程数据 |
| **ACC/车道居中要不要选装包** | `CarDocs` 的 `package` 字段 | 206 个平台里 **81 个标明需要包**，例如 IONIQ 5 要 Highway Driving Assist I/II、F-150 要 Co-Pilot360 Assist 2.0、Bolt EUV 要带 ACC 的 2LT、Prius 要 Toyota Safety Sense P。`package="All"` 才算无需包 |
| 制动能力下界 | **49 CFR 571.135 S7.7.4(a)**（eCFR 原文核过） | 100 km/h 至停 ≤70 m（230 ft），发动机熄火、踏板力 ≤500 N、GVWR 载荷、PFC 1.02 → 反算 **a ≥ 5.511 m/s²**。这是美国境内任何合法轻车都被强制保证的值，所以能对任意车给出保守默认而不做假设 |
| 整备质量 | NHTSA vPIC `DecodeVinValues`（`CurbWeightLB`，缺失则用 `GVWR` 等级 kg 上界） | 该条是踩出来的：`getmodelsformakeyear` 只返回 `Make_ID/Make_Name/Model_ID/Model_Name`，**不含任何重量字段**——我第一版拿错了接口，实查后换成 VIN 解码 |

自动生成档案 9 份的实测对照（都过来路门）：

```
平台                  包门控  轴距m    转向比  最低转向车速  质量
TOYOTA_RAV4_TSS2      无      2.68986  14.3   0.0          null
TOYOTA_PRIUS          需包    2.7      15.74  0.0          null
HONDA_ACCORD          无      2.83     16.33  0.0          null
HYUNDAI_IONIQ_5       需包    2.97     14.26  0.0          null
FORD_F_150_MK14       需包    3.69     17.0   0.0          null
RAM_1500_5TH_GEN      无      3.88     16.3   **14.5**     null
TESLA_MODEL_3         无      2.875    12.0   0.0          null
SUBARU_OUTBACK        无      2.67     17.0   0.0          null
CHEVROLET_BOLT_EUV    需包    2.63779  16.8   0.0          null
```

`RAM_1500_5TH_GEN` 的 **14.5 m/s（≈32 mph）最低转向车速**来自 opendbc 源码，不是我引用的社群说法——这正好把 Ram 低速转向锁从"传闻"升级成"有出处的参数"，并且直接喂给能力门：低于该速度时 `stop→evade` 会被 CAP2 挡回 `stop`。其余平台为 0.0，即无此限制。

质量列全是 `null`：示例档案都没带 VIN。没带 VIN 就走 `mass_model=absent_no_ref_mass`（内核显式标缺失），而不是填一个"典型值"。



## sim_only 仍是 true（故意不摘）

`vehicleir` 对 `profile_override` 一律把 `sim_only` 钉回 `true`——"不许用覆盖来假装上过真车"。实测参数只是必要条件；要摘标记，须在档案里给出 `on_vehicle_record`（在环记录链 + 帧数），本仓的校验会替你把关（零帧、缺链、两处不一致都会被拒）。

## 上车路径

```bash
pip install vehicle-ir>=0.3.0 python-can cantools
# 1. 只读总线，先拿真实记录（DBC 用 opendbc，MIT；信号名以该文件为准，本仓不硬编码报文 ID）
python tools/recorder.py --interface slcan --channel COM7 --dbc toyota_rav4_2020.dbc \
    --map map.example.json --out runs/day1.jsonl --seconds 300
# 2. 影子裁决，产出可复算回执链
python -c "from drive_gate import shadow; shadow.run('vehicles/rav4_2026.json','runs/day1.jsonl','runs/day1.receipt.json')"
# 3. 看哪些车型有真实数据可复算
python tools/segments.py --top 12
```

`recorder` 没硬件就报错退出，**不会**退化成假数据。没接 LLM 时内核判定照常产出（安全路径不等模型）。

## 实时上下文

- 天气：Open-Meteo，免密钥，降水概率直接给（湿滑是附着系数的真实前兆）
- 事件/新闻：`config/feeds.json` 里填你自己信任的 RSS（封路、事故、大型活动、召回）。本仓不预置第三方地址，避免写进未核实的 URL
- 路况：TomTom/HERE/Google 需密钥；没密钥就返回 `no_key`，不造数

上下文只能让建议更保守，且任何一路断供都不影响安全路径。

## 不声称的东西

不说"已认证"、不说"符合 ISO 26262"、不给"安全提升 X%"。这里只有可复算的裁决、可追溯的来路，和会拦人的门。
