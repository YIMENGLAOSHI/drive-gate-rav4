# drive-gate

一句话：**给任意车型生成"有出处"的车辆参数档案，在车上只做影子判定并留下可复算记录；大模型只提建议，拿不到执行权。**

## 三个拿取入口（都已发布并回验）

| 入口 | 地址 | 说明 |
|---|---|---|
| PyPI | `pip install drive-gate` | https://pypi.org/project/drive-gate/0.1.0/ ｜ 已在干净 venv 里装好并在仓库外跑通 |
| GitHub Release | https://github.com/YIMENGLAOSHI/drive-gate-rav4/releases/tag/v0.1.0 | 含 **`drive-gate-0.1.0-offline-bundle.zip`**（3,572,468 B，内含全部依赖 wheel，断网可装）+ wheel + sdist；上传后逐个回下载比哈希，一致 |
| Zenodo（可引用，有 DOI） | https://doi.org/10.5281/zenodo.25658621 | 同一批文件的存档版；concept DOI `10.5281/zenodo.25658620` |

断网内网装法（实测过，不靠 `--no-index` 之外任何东西）：

```bash
unzip drive-gate-0.1.0-offline-bundle.zip && cd drive-gate-0.1.0-offline-bundle
pip install --no-index --find-links . drive-gate
drive-gate check
```

不需要有车，也不需要你相信任何"经验值"。

## 30 秒跑起来

```bash
pip install drive-gate          # PyPI 已发布：https://pypi.org/project/drive-gate/
# 内网/断网：取 GitHub Release 里的 drive-gate-0.1.0-offline-bundle.zip（含全部依赖 wheel），解压后
#   pip install --no-index --find-links . drive-gate

drive-gate check                # 三道门是不是真的在拦东西（含反向对照）
drive-gate profiles             # 已带档案的车：参数从哪来、可信到什么程度
drive-gate auto TOYOTA_RAV4_TSS2    # 给任意平台自动生成档案
drive-gate auto --vin 1HGCM82633A004352    # 给一辆具体的车（VIN 解码）生成档案
# 上例是 NHTSA 文档用的示例 VIN（实测可解码）。若年款超出 opendbc 覆盖范围，
# 程序会报错退出而不是硬塞一个“最像的平台”。
```

`drive-gate check` 的输出长这样（每道门都必须"拦下一次"才算数）：

```
1) 来路门：无出处的数字必须被拒        [OK] 无 source 被拒 …
2) 来源头门：不带来源头的记录跑不起来   [OK] 缺少来源头 …
3) 非执行门：LLM 不得携带执行字段      [OK] 执行字段被丢弃并记账 ['payload']
```

## 常用命令

| 命令 | 干什么 |
|---|---|
| `drive-gate check` | 自检三道门，任何一道变成假门就返回非零 |
| `drive-gate profiles` | 列出全部档案：制动来源（实测反算 / 法规下界）、是否需要选装包、质量 |
| `drive-gate auto <平台代码>` | 从 opendbc 源码生成该平台档案（`--list` 看全部 206 个平台） |
| `drive-gate auto --vin <VIN>` | 先 NHTSA vPIC 解码，再对到平台；对不上就报错，不硬塞 |
| `drive-gate segments` | 哪些车型有公开真实行驶数据（RAV4 11,387 段，全场最多） |
| `drive-gate rlog <平台或段号>` | 下载一段真实行驶记录：校验 sha256 → 解压 → 读出事件与 CAN 报文 |
| `drive-gate record --channel COM7 …` | 上车只读采集 CAN（需 `pip install -e ".[can]"`） |
| `drive-gate shadow runs/day1.jsonl --out runs/day1.receipt.json` | 逐帧裁决，输出带哈希链的回执 |

## 参数为什么可信（也说不可信的部分）

| 参数 | 来源 | 可信度 |
|---|---|---|
| 轴距、转向比、最低转向车速、胎刚系数 | **opendbc 源码** `CarSpecs`（MIT），档案里记 `文件:行号` | 一手工程数据，可复查 |
| 这车有没有 ACC / 要不要选装包 | **opendbc `CarDocs.package`**：206 个平台里 **81 个标明需要包** | 明确到包名，例如 F-150 要 Co-Pilot360 Assist 2.0 |
| 制动减速度（默认） | **49 CFR 571.135 S7.7.4(a)**：100 km/h 至停 ≤70 m（熄火、≤500 N、GVWR）→ 反算 **5.511 m/s²** | 法规强制的最差性能下界，对任何美国合法轻车成立；**保守，不是真车能力** |
| 制动减速度（有实测时） | 第三方仪器实测反算，例：RAV4 70–0=179 ft → 8.973 m/s²，另一条 100–0=367 ft → 8.933 m/s² | 两条独立实测差 **0.45%** 才敢用 |
| CAN 报文定义（DBC 名） | `opendbc` 的 `dbc_dict`：调用处显式写法与 `*PlatformConfig` 基类默认值**两种都解析**，206 个平台里 **163 个取到**；取到的还分 `explicit` / `class-default` 两种来源标注 |
| 整备质量 | **NHTSA vPIC VIN 解码**（`CurbWeightLB`；缺则用 GVWR 等级上界并注明） | 具体到一辆车；拿不到就写 `null` |

**没测的就留空**：湿滑 / 砂石 / 积雪的附着系数、满载质量、制动热衰减、实车反应时间——一律 `null`，由内核标 `absent`，不填"典型值"。

## 三道门（大白话版）

1. **来路门**——数字没有出处就不让进。裸数字、"经验值"、看着像占位的整数（0.80、1.00）全部拒收。建仓第一天它拦下了我自己漏写出处的三条参数。
2. **来源头门**——行驶记录必须声明来源（`{"header":true,"source":"can"}`）。没来源的跑不起来；来源不是车端的，回执自动打上 `data_class=fixture`，演示数据不可能冒充真车数据。回执本身逐帧哈希链接，改一个数字，链就断。
3. **非执行门**——大模型的回答只保留"给人看的文字"和"更保守的动作请求"。它想指定刹车百分比、转角、目标减速度 → 丢弃并记账；它想放松（"踩油门通过"）→ 拒绝。然后带建议、不带建议各跑一次内核，证明**下发的指令逐字没变**。这是机器证明，不是口头承诺。

## 装到车上

本仓**只读总线，不写总线**。`sim_only` 仍然是 `true`：

- 没有环闭环记录之前，这个标记不该摘，也摘不掉（内核侧会强制钉回 `true`）；
- 想要它变成 `false`，档案里必须给出在环记录链和帧数，否则校验直接拒装。

```bash
pip install -e ".[can]"
# 1) 只读采集（DBC 用 opendbc 的文件，信号名从该文件里查，本仓不硬编码报文 ID）
drive-gate record --interface slcan --channel COM7 --dbc /path/to/xxx_generated.dbc \
                  --map map.example.json --out runs/day1.jsonl --seconds 300
# 2) 影子裁决 → 可复算回执
drive-gate shadow runs/day1.jsonl --out runs/day1.receipt.json
```

## 现在还做不到什么（不藏着）

- **没上过真车**：`sim_only=true`，所有结论都只是"读得懂总线数据之后的判定纪律"。
- **本机读不了 capnp，Linux 能读——两个不同原因**，别混着说：
  - 本机：`pycapnp` 连**不含任何外部导入**的极简 schema 都会让进程 abort（0xC0000409），换 2.3.0/2.2.1 一样 → 属 wheel 与这台 Python 的兼容问题，与数据、与 schema 内容都无关。
  - CI（Linux）：真实失败原因是 `car.capnp` 里 `import "/include/c++.capnp"` 需要 `-I` 搜索根，而我第一版探测没传 `imports`（报 `Import failed: /include/c++.capnp`）。opendbc 自带 `opendbc/car/include/c++.capnp`，`import_roots()` 把它和 pycapnp 目录一起给出即可。已实测通过的是取址与完整性：LFS 指针换真地址、下载 1,208,791 B、**sha256 与指针逐字节一致**、zstd 解出 5,841,024 B。报文读取按官方 `opendbc/car/logreader.py` 的写法交给 `Event.read_multiple_bytes`（我一开始自己加了“4 字节长度前缀”的分帧假设，实测走不通，已删除）；解析本身在 Linux runner 上由 CI 的 `real-data` job 真跑。
- **法规下界只覆盖美国轻型车**：欧洲市场等价条款（ECE R13-H）我还没核对原文，所以没写进档案。
- **DBC 有两个缺口，都写进档案而不是糊过去**：① `*_generated.dbc` 不在 clone 里（opendbc 的 `opendbc/dbc/README.md` 说明：生成态输出放在仓库根，需先跑 `opendbc/dbc/generator/generator.py`），所以像 `hyundai_canfd_generated`、`toyota_nodsu_pt_generated` 这类现在匹配不到文件；② 继承自基类默认值的 DBC 名**不等于该平台自己的声明**——例如 `RAM_1500_5TH_GEN` 会拿到 Chrysler 基类里 Pacifica 的报文名，档案里 `dbc_source=class-default` 并带警示，上车前必须逐平台核对。
- **前车间距在哪：分两种情况，别一概而论**（原先我写"不在 CAN 上"，被 CI 实测证伪）。
  雷达总线的 DBC 里它是**真实报文信号**：`toyota_tss2_adas.dbc` 解出的信号名包括
  `LONG_DIST`、`LAT_DIST`、`REL_SPEED`、`REL_ACCEL`、`SCORE`、`VALID`
  （CI 的 `real-data` job 打印出来的真实清单）。接入该总线就能直接读距离；
  没接入或未解码到该信号时，才按"无目标"处理——不编一个距离出来。
- **不做的声称**：不说"已认证"、不说"符合 ISO 26262"、不给"安全提升 X%"。这里只有可复算的判定、可追溯的出处，和会拦人的门。

## 依赖与许可

- 判定内核：`vehicle-ir`（同作者，MIT，已发 PyPI）——本仓是它第一个"带真实参数"的消费方
- 数据来源：`opendbc`（MIT）、`commaCarSegments`（MIT）、NHTSA vPIC（美国政府公开接口）、49 CFR 571.135（eCFR）
- 本仓：**MIT**
